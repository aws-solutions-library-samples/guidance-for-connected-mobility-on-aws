"""Synth guards for the Command Center Lambdas, rule, roles, route and alarms.

Spec 2026-12-11-command-center (task C6). Pins:
1. Two functions from ``services/command_center`` (``refresh.handler``, ``api.handler``);
   the staged asset carries no ``tests``/``tools``.
2. The refresher fires on ``rate(5 minutes)``; ``GET /api/v1/command-center`` is an
   explicit resource behind the Cognito authorizer.
3. Refresher role statements exactly: Scan on four named tables, cache-table
   GetItem/PutItem/BatchGetItem with LeadingKeys, GetObject on three FI cache keys.
   OTA (T5.1): Query on two exact index ARNs and BatchGetItem on the campaigns table,
   each limited to the provider's projected attributes.
   API role: cache-table GetItem/BatchGetItem with LeadingKeys, nothing else.
4. Env keys exactly as the code reads them; the thresholds document ships in the asset,
   byte-equal to the config file, not in the environment (Lambda's 4 KB cap; issue
   2026-12-12-command-center-thresholds-env-over-4kb); an invalid document or a stale
   copy fails synth; every function in the stack keeps its environment under 4 KB.
5. Four alarms, each with the operator topic on AlarmActions and OKActions.
6. Neither role sets ``RoleName``.

All identifiers are synthetic; the account is the AWS-documentation placeholder.

Run from deployment/:
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_command_center.py -q
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_STACKS = _HERE.parent
_DEPLOYMENT = _STACKS.parent
_REPO = _DEPLOYMENT.parent
for _dir in (str(_DEPLOYMENT), str(_STACKS)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_UI_STACK = f"cms-{_STAGE}-ui"
_TOPIC_NAME = f"{_UI_STACK}-security-operators"
_TABLE_PFX = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/"
_REFRESH_HANDLER = "refresh.handler"
_API_HANDLER = "api.handler"
_CACHE_TABLE = f"cms-{_STAGE}-storage-dashboard-metrics-cache"
_LEADING_KEYS = ["command_center_manifest", "command_center#*"]
_RESULTS_BUCKET = f"cms-{_STAGE}-athena-results-{_ACCOUNT}-us-east-1"
_RESULTS_LOC = f"s3://{_RESULTS_BUCKET}/fleet-intelligence/"
_CACHE_OBJ_PFX = f"arn:aws:s3:::{_RESULTS_BUCKET}/fleet-intelligence/_cache/"

_EXPECTED_SCAN_TABLES = {
    f"cms-{_STAGE}-storage-vehicles",
    f"cms-{_STAGE}-critical-events",
    f"cms-{_STAGE}-vehicle-campaign-status",
    f"cms-{_STAGE}-campaigns",
}
_EXPECTED_S3_KEYS = {
    _CACHE_OBJ_PFX + "quality-signals-v1.json",
    _CACHE_OBJ_PFX + "fi-recall-views-v1/*",
    _CACHE_OBJ_PFX + "fi-warranty-views-v1/*",
}
_REFRESH_ENV = {
    "VEHICLES_TABLE_NAME": f"cms-{_STAGE}-storage-vehicles",
    "CRITICAL_EVENTS_TABLE_NAME": f"cms-{_STAGE}-critical-events",
    "VEHICLE_CAMPAIGN_STATUS_TABLE": f"cms-{_STAGE}-vehicle-campaign-status",
    "CAMPAIGNS_TABLE_NAME": f"cms-{_STAGE}-campaigns",
    "DASHBOARD_METRICS_CACHE_TABLE": _CACHE_TABLE,
    "ATHENA_OUTPUT_LOC": _RESULTS_LOC,
    "ADP_REGION": "us-east-1",
    "DEPLOYMENT_STAGE": _STAGE,
    # T5.1: the OTA tables (named, OtaStack deploys after this stack) and the status job's
    # own stall window and fallback thresholds (ota_stack.STATUS_TUNING).
    "OTA_CAMPAIGNS_TABLE": f"cms-{_STAGE}-ota-campaigns",
    "OTA_VEHICLE_STATUS_TABLE": f"cms-{_STAGE}-storage-ota-vehicle-status",
    "OTA_STALL_MS": "1800000",
    "OTA_DEFAULT_MAX_FAILURE_RATE": "0.2",
    "OTA_DEFAULT_MIN_TERMINAL": "1",
}
_OTA_CAMPAIGNS_ARN = f"{_TABLE_PFX}cms-{_STAGE}-ota-campaigns"
_OTA_STATUS_ARN = f"{_TABLE_PFX}cms-{_STAGE}-storage-ota-vehicle-status"
_OTA_INDEX_ARNS = {f"{_OTA_CAMPAIGNS_ARN}/index/status-index", f"{_OTA_STATUS_ARN}/index/campaignId-index"}
_API_ENV = {
    "DASHBOARD_METRICS_CACHE_TABLE": _CACHE_TABLE,
    "DEPLOYMENT_STAGE": _STAGE,
    # Prompt 302: the maker (population) scope needs the CS portal client's ID token. A Ref to the client;
    # test_cs_portal_client_uistack.py pins the value.
    "CS_PORTAL_CLIENT_ID": None,
}
_ALARM_SUFFIXES = (
    "command-center-snapshot-stale",
    "command-center-provider-failing",
    "command-center-refresh-slow",
    "command-center-api-latency",
)


def _resolve(node):
    if isinstance(node, str):
        return node
    if isinstance(node, dict) and "Fn::Join" in node:
        sep, parts = node["Fn::Join"]
        return sep.join(_resolve(p) for p in parts)
    if node == {"Ref": "AWS::Partition"}:
        return "aws"
    return json.dumps(node)


def _as_list(v):
    return v if isinstance(v, list) else [v]


@pytest.fixture(scope="module")
def synth() -> tuple[dict, str]:
    from aws_cdk import App, Environment

    from stacks.ui_stack import UIStack  # noqa: PLC0415

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ.setdefault("DRIVER_SELF_GUARD_ENABLED", "true")
    app = App(context={})
    UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
    assembly = app.synth()
    raw = assembly.get_stack_by_name(_UI_STACK).template
    return json.loads(json.dumps(raw)), assembly.directory


@pytest.fixture(scope="module")
def ui_template(synth) -> dict:
    return synth[0]


def _of_type(template: dict, cfn_type: str) -> dict:
    return {k: v for k, v in template["Resources"].items() if v["Type"] == cfn_type}


def _fn(template: dict, handler: str) -> tuple[str, dict]:
    fns = [
        (k, v) for k, v in _of_type(template, "AWS::Lambda::Function").items()
        if v["Properties"].get("Handler") == handler
    ]
    assert len(fns) == 1, f"expected one function with handler {handler!r}, got {len(fns)}"
    return fns[0]


def _role_id(template: dict, handler: str) -> str:
    _, fn = _fn(template, handler)
    return fn["Properties"]["Role"]["Fn::GetAtt"][0]


def _role_statements(template: dict, handler: str) -> list[dict]:
    role_id = _role_id(template, handler)
    stmts: list[dict] = []
    for p in _of_type(template, "AWS::IAM::Policy").values():
        if any(isinstance(r, dict) and r.get("Ref") == role_id
               for r in p["Properties"].get("Roles", [])):
            stmts.extend(p["Properties"]["PolicyDocument"]["Statement"])
    return stmts


def _statement(stmts: list[dict], actions: set[str]) -> dict:
    found = [s for s in stmts if set(_as_list(s.get("Action", ""))) == actions]
    assert len(found) == 1, f"expected one statement with actions {actions}, got {len(found)}"
    return found[0]


def _resources(stmt: dict) -> set[str]:
    return {_resolve(r) for r in _as_list(stmt["Resource"])}


def _cc_alarms(template: dict) -> dict[str, dict]:
    return {
        v["Properties"]["AlarmName"]: v["Properties"]
        for v in _of_type(template, "AWS::CloudWatch::Alarm").values()
        if isinstance(v["Properties"].get("AlarmName"), str)
        and "-command-center-" in v["Properties"]["AlarmName"]
    }


def _operator_topic_id(template: dict) -> str:
    topics = [k for k, v in _of_type(template, "AWS::SNS::Topic").items()
              if v["Properties"].get("TopicName") == _TOPIC_NAME]
    assert len(topics) == 1
    return topics[0]


def _config_doc() -> dict:
    with open(_DEPLOYMENT / "config" / "command_center_thresholds.json") as fh:
        return json.load(fh)


# ── 1. functions and asset ──────────────────────────────────────────────────

@pytest.mark.parametrize("handler", [_REFRESH_HANDLER, _API_HANDLER])
def test_function_exists_on_python312(ui_template: dict, handler: str) -> None:
    _, fn = _fn(ui_template, handler)
    assert fn["Properties"]["Runtime"] == "python3.12"


def test_both_functions_share_one_asset(ui_template: dict) -> None:
    _, r = _fn(ui_template, _REFRESH_HANDLER)
    _, a = _fn(ui_template, _API_HANDLER)
    assert r["Properties"]["Code"]["S3Key"] == a["Properties"]["Code"]["S3Key"]


def test_asset_is_the_module_without_tests_or_tools(synth) -> None:
    template, outdir = synth
    _, fn = _fn(template, _REFRESH_HANDLER)
    key = fn["Properties"]["Code"]["S3Key"]
    asset_dir = Path(outdir) / f"asset.{key.removesuffix('.zip')}"
    assert asset_dir.is_dir(), asset_dir
    names = {p.name for p in asset_dir.iterdir()}
    assert {"api.py", "refresh.py", "contract.py", "thresholds.py",
            "_shared", "providers"} <= names, names
    assert "tests" not in names and "tools" not in names, names
    assert not list(asset_dir.rglob("__pycache__")), "pycache bundled"


def test_timeouts_and_memory(ui_template: dict) -> None:
    _, r = _fn(ui_template, _REFRESH_HANDLER)
    _, a = _fn(ui_template, _API_HANDLER)
    assert (r["Properties"]["Timeout"], r["Properties"]["MemorySize"]) == (240, 1024)
    assert (a["Properties"]["Timeout"], a["Properties"]["MemorySize"]) == (10, 512)


def test_refresher_async_invoke_has_no_retries(ui_template: dict) -> None:
    fn_id, _ = _fn(ui_template, _REFRESH_HANDLER)
    cfgs = [v for v in _of_type(ui_template, "AWS::Lambda::EventInvokeConfig").values()
            if v["Properties"]["FunctionName"] == {"Ref": fn_id}]
    assert len(cfgs) == 1 and cfgs[0]["Properties"]["MaximumRetryAttempts"] == 0


# ── 2. schedule and route ───────────────────────────────────────────────────

def test_refresher_rule_every_5_minutes_no_retry(ui_template: dict) -> None:
    fn_id, _ = _fn(ui_template, _REFRESH_HANDLER)
    fn_arn = {"Fn::GetAtt": [fn_id, "Arn"]}
    rules = [r for r in _of_type(ui_template, "AWS::Events::Rule").values()
             if any(t.get("Arn") == fn_arn for t in r["Properties"].get("Targets", []))]
    assert len(rules) == 1
    assert rules[0]["Properties"]["ScheduleExpression"] == "rate(5 minutes)"
    target = next(t for t in rules[0]["Properties"]["Targets"] if t["Arn"] == fn_arn)
    assert target["RetryPolicy"]["MaximumRetryAttempts"] == 0


def test_get_command_center_route_is_cognito_authorized(ui_template: dict) -> None:
    resources = _of_type(ui_template, "AWS::ApiGateway::Resource")
    cc = [k for k, v in resources.items() if v["Properties"]["PathPart"] == "command-center"]
    assert len(cc) == 1, cc
    parent = resources[cc[0]]["Properties"]["ParentId"]
    parent_id = parent.get("Ref")
    assert parent_id in resources and resources[parent_id]["Properties"]["PathPart"] == "v1"
    api_fn_id, _ = _fn(ui_template, _API_HANDLER)
    methods = [v["Properties"] for v in _of_type(ui_template, "AWS::ApiGateway::Method").values()
               if v["Properties"].get("ResourceId") == {"Ref": cc[0]}
               and v["Properties"]["HttpMethod"] != "OPTIONS"]  # CORS preflight, API default
    assert [m["HttpMethod"] for m in methods] == ["GET"]
    m = methods[0]
    assert m["AuthorizationType"] == "COGNITO_USER_POOLS"
    assert "AuthorizerId" in m
    assert api_fn_id in json.dumps(m["Integration"]["Uri"])


# ── 3. IAM ──────────────────────────────────────────────────────────────────

def test_refresher_role_statements_exactly(ui_template: dict) -> None:
    stmts = _role_statements(ui_template, _REFRESH_HANDLER)
    assert len(stmts) == 6, [s.get("Action") for s in stmts]
    scan = _statement(stmts, {"dynamodb:Scan"})
    assert _resources(scan) == {_TABLE_PFX + t for t in _EXPECTED_SCAN_TABLES}
    assert "Condition" not in scan
    cache = _statement(stmts, {"dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:BatchGetItem"})
    assert _resources(cache) == {_TABLE_PFX + _CACHE_TABLE}
    assert cache["Condition"] == {
        "ForAllValues:StringLike": {"dynamodb:LeadingKeys": _LEADING_KEYS}}
    s3 = _statement(stmts, {"s3:GetObject"})
    assert _resources(s3) == _EXPECTED_S3_KEYS


def _projected(attrs: list[str]) -> dict:
    return {"ForAllValues:StringEquals": {"dynamodb:Attributes": attrs},
            "Null": {"dynamodb:Attributes": "false"},
            "StringEqualsIfExists": {"dynamodb:Select": "SPECIFIC_ATTRIBUTES"}}


def _by_sid(stmts: list[dict], sid: str) -> dict:
    found = [s for s in stmts if s.get("Sid") == sid]
    assert len(found) == 1, sid
    return found[0]


def test_refresher_ota_reads_exact_arns_and_projections(ui_template: dict) -> None:
    """T5.1: exact table and index ARNs; each read names only the provider's projection."""
    import sys as _sys  # noqa: PLC0415
    _sys.path.insert(0, str(_REPO / "services" / "command_center"))
    try:
        from providers import ota as ota_provider  # noqa: PLC0415
    finally:
        _sys.path.remove(str(_REPO / "services" / "command_center"))
    stmts = _role_statements(ui_template, _REFRESH_HANDLER)
    idx = _by_sid(stmts, "CommandCenterOtaCampaignIndex")
    assert _as_list(idx["Action"]) == ["dynamodb:Query"]
    assert _resources(idx) == {f"{_OTA_CAMPAIGNS_ARN}/index/status-index"}
    assert idx["Condition"] == _projected(list(ota_provider.CAMPAIGN_INDEX_ATTRIBUTES))
    rows = _by_sid(stmts, "CommandCenterOtaCampaignRows")
    assert _as_list(rows["Action"]) == ["dynamodb:BatchGetItem"]
    assert _resources(rows) == {_OTA_CAMPAIGNS_ARN}
    assert rows["Condition"] == _projected(list(ota_provider.CAMPAIGN_ROW_ATTRIBUTES))
    st = _by_sid(stmts, "CommandCenterOtaVehicleStatus")
    assert _as_list(st["Action"]) == ["dynamodb:Query"]
    assert _resources(st) == {f"{_OTA_STATUS_ARN}/index/campaignId-index"}
    assert st["Condition"] == _projected(list(ota_provider.STATUS_ROW_ATTRIBUTES))
    # Literal pins, so widening the provider constant and the grant together still fails.
    assert idx["Condition"] == _projected(["campaignId", "status"])
    assert rows["Condition"] == _projected(["campaignId", "status", "haltHistory", "thresholds", "silRun"])
    assert st["Condition"] == _projected(["vin", "campaignId", "state", "wave", "updatedAtMs"])
    # Nothing else in the role names an OTA table (no Scan, no GetItem, no write).
    for s in stmts:
        if s.get("Sid", "").startswith("CommandCenterOta"):
            continue
        assert "ota" not in json.dumps(s["Resource"]), s


def test_live_check_expected_ota_shape_matches_the_synthesized_role(ui_template: dict) -> None:
    """Prompt 255 item 4 (security t51 c3 S2): the live check reads the deployed refresher role's policy back and
    compares it with ``live_check.expected_ota_statements``. That shape must be what this stack deploys, or the check
    would FAIL on a correct deploy (and the attribute and resource pins above would stop meaning the same thing)."""
    import importlib.util  # noqa: PLC0415
    cc = str(_REPO / "services" / "command_center")
    added = [p for p in (cc, f"{cc}/_shared") if p not in sys.path]
    sys.path[:0] = added
    try:
        spec = importlib.util.spec_from_file_location("cc_live_check_p255", f"{cc}/tests/live_check.py")
        lc = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(lc)
        role_id = _role_id(ui_template, _REFRESH_HANDLER)
        role = ui_template["Resources"][role_id]["Properties"]
        stmts = [{k: (_resolve(v) if k == "Resource" and not isinstance(v, list)
                      else [_resolve(r) for r in v] if k == "Resource" else v) for k, v in st.items()}
                 for st in _role_statements(ui_template, _REFRESH_HANDLER)]
        attached = [_resolve(a) for a in role.get("ManagedPolicyArns", [])]
        out = lc.compare_ota_policy({"DefaultPolicy": {"Statement": stmts}}, attached, _OTA_CAMPAIGNS_ARN,
                                    _OTA_STATUS_ARN)
    finally:
        for p in added:
            sys.path.remove(p)
    assert out["status"] == lc.PASS, out


def test_ota_env_follows_the_status_job_tuning(ui_template: dict) -> None:
    from stacks import ota_stack  # noqa: PLC0415
    _, fn = _fn(ui_template, _REFRESH_HANDLER)
    env = fn["Properties"]["Environment"]["Variables"]
    assert env["OTA_STALL_MS"] == ota_stack.STATUS_TUNING["ota.status.stall.ms"]
    assert env["OTA_DEFAULT_MAX_FAILURE_RATE"] == ota_stack.STATUS_TUNING["ota.status.failure.rate"]
    assert env["OTA_DEFAULT_MIN_TERMINAL"] == ota_stack.STATUS_TUNING["ota.status.min.terminal"]
    assert env["OTA_CAMPAIGNS_TABLE"] == ota_stack.campaigns_table_name(_STAGE)
    assert env["OTA_VEHICLE_STATUS_TABLE"] == ota_stack.vehicle_status_table_name(_STAGE)
    assert ota_stack.CAMPAIGN_STATUS_INDEX == "status-index"


def test_api_role_statements_exactly(ui_template: dict) -> None:
    stmts = _role_statements(ui_template, _API_HANDLER)
    assert len(stmts) == 1, [s.get("Action") for s in stmts]
    cache = _statement(stmts, {"dynamodb:GetItem", "dynamodb:BatchGetItem"})
    assert _resources(cache) == {_TABLE_PFX + _CACHE_TABLE}
    assert cache["Condition"] == {
        "ForAllValues:StringLike": {"dynamodb:LeadingKeys": _LEADING_KEYS}}


@pytest.mark.parametrize("handler", [_REFRESH_HANDLER, _API_HANDLER])
def test_no_wildcard_or_index_resource(ui_template: dict, handler: str) -> None:
    for stmt in _role_statements(ui_template, handler):
        for r in _as_list(stmt["Resource"]):
            s = _resolve(r)
            assert s != "*", stmt
            assert not s.endswith("table/*"), s
            assert "*" not in s.split(":table/")[-1] if ":table/" in s else True, s
            # Only the two OTA indexes the OTA tile queries (T5.1), by exact ARN.
            assert "/index/" not in s or (handler == _REFRESH_HANDLER and s in _OTA_INDEX_ARNS), s
            assert not s.endswith(f"{_RESULTS_BUCKET}/*"), s


def test_api_role_has_no_write_or_scan(ui_template: dict) -> None:
    banned = ("Put", "Update", "Delete", "Write", "Scan", "Query")
    for stmt in _role_statements(ui_template, _API_HANDLER):
        for a in _as_list(stmt["Action"]):
            assert not any(b in a for b in banned), a


@pytest.mark.parametrize("handler", [_REFRESH_HANDLER, _API_HANDLER])
def test_role_has_basic_execution_and_no_role_name(ui_template: dict, handler: str) -> None:
    role = ui_template["Resources"][_role_id(ui_template, handler)]["Properties"]
    assert "RoleName" not in role
    managed = json.dumps(role.get("ManagedPolicyArns", []))
    assert "service-role/AWSLambdaBasicExecutionRole" in managed


# ── 4. env ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("handler,expected", [(_REFRESH_HANDLER, _REFRESH_ENV),
                                              (_API_HANDLER, _API_ENV)])
def test_env_keys_and_values_exactly(ui_template: dict, handler: str, expected: dict) -> None:
    _, fn = _fn(ui_template, handler)
    env = fn["Properties"]["Environment"]["Variables"]
    assert set(env) == set(expected)
    for k, v in expected.items():
        if v is not None:
            assert env[k] == v, k


def test_asset_carries_the_thresholds_byte_equal_to_config(synth) -> None:
    template, outdir = synth
    _, fn = _fn(template, _REFRESH_HANDLER)
    asset_dir = Path(outdir) / f"asset.{fn['Properties']['Code']['S3Key'].removesuffix('.zip')}"
    shipped = asset_dir / "command_center_thresholds.json"
    assert shipped.is_file(), sorted(p.name for p in asset_dir.iterdir())
    assert shipped.read_bytes() == (_DEPLOYMENT / "config" / "command_center_thresholds.json").read_bytes()


def _env_size(variables: dict) -> int:
    """Lambda's 4 KB limit counts the JSON of the variable map; a token is sized as a 256-char ARN."""
    sized = {k: (v if isinstance(v, str) else "x" * 256) for k, v in variables.items()}
    return len(json.dumps(sized, separators=(",", ":")))


def test_every_function_environment_fits_lambdas_4kb_limit(ui_template: dict) -> None:
    over = {}
    for rid, r in _of_type(ui_template, "AWS::Lambda::Function").items():
        variables = ((r["Properties"].get("Environment") or {}).get("Variables")) or {}
        if _env_size(variables) > 4096:
            over[rid] = _env_size(variables)
    assert not over, f"environment over Lambda's 4 KB limit: {over}"


def test_stale_bundled_thresholds_copy_fails_synth(tmp_path: Path) -> None:
    from stacks.ui_stack import check_command_center_bundled_thresholds  # noqa: PLC0415

    src = _DEPLOYMENT / "config" / "command_center_thresholds.json"
    same = tmp_path / "same.json"
    same.write_bytes(src.read_bytes())
    check_command_center_bundled_thresholds(str(src), str(same))
    stale = tmp_path / "stale.json"
    stale.write_bytes(src.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="differs"):
        check_command_center_bundled_thresholds(str(src), str(stale))


def test_invalid_threshold_document_fails_synth(tmp_path: Path) -> None:
    from stacks.ui_stack import command_center_thresholds_json  # noqa: PLC0415

    good = tmp_path / "good.json"
    good.write_text(json.dumps(_config_doc()))
    assert json.loads(command_center_thresholds_json(str(good))) == _config_doc()
    bad_doc = _config_doc()
    bad_doc["version"] = 99
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(bad_doc))
    with pytest.raises(ValueError):
        command_center_thresholds_json(str(bad))
    del bad_doc["version"]
    bad_doc["version"] = 1
    bad_doc["tiles"].pop(next(iter(bad_doc["tiles"])))
    bad.write_text(json.dumps(bad_doc))
    with pytest.raises(ValueError):
        command_center_thresholds_json(str(bad))


# ── 5. alarms ───────────────────────────────────────────────────────────────

def test_exactly_four_command_center_alarms(ui_template: dict) -> None:
    assert set(_cc_alarms(ui_template)) == {f"{_UI_STACK}-{s}" for s in _ALARM_SUFFIXES}


@pytest.mark.parametrize("suffix", _ALARM_SUFFIXES)
def test_alarm_actions_are_the_operator_topic(ui_template: dict, suffix: str) -> None:
    topic = {"Ref": _operator_topic_id(ui_template)}
    props = _cc_alarms(ui_template)[f"{_UI_STACK}-{suffix}"]
    assert props["AlarmActions"] == [topic], suffix
    assert props["OKActions"] == [topic], suffix


def test_snapshot_stale_alarm(ui_template: dict) -> None:
    p = _cc_alarms(ui_template)[f"{_UI_STACK}-command-center-snapshot-stale"]
    assert (p["Namespace"], p["MetricName"], p["Statistic"]) == (
        "CMS/CommandCenter", "ProviderSucceeded", "SampleCount")
    assert p["Dimensions"] == [{"Name": "Stage", "Value": _STAGE}]
    assert (p["Period"], p["Threshold"], p["ComparisonOperator"], p["TreatMissingData"]) == (
        1800, 1, "LessThanThreshold", "breaching")


def test_provider_failing_alarm(ui_template: dict) -> None:
    p = _cc_alarms(ui_template)[f"{_UI_STACK}-command-center-provider-failing"]
    assert (p["Namespace"], p["MetricName"], p["Statistic"]) == (
        "CMS/CommandCenter", "ProviderFailed", "Sum")
    assert p["Dimensions"] == [{"Name": "Stage", "Value": _STAGE}]
    assert (p["Period"], p["Threshold"], p["ComparisonOperator"]) == (
        300, 1, "GreaterThanOrEqualToThreshold")
    assert (p["EvaluationPeriods"], p["DatapointsToAlarm"]) == (3, 3)


def test_refresh_slow_alarm(ui_template: dict) -> None:
    fn_id, _ = _fn(ui_template, _REFRESH_HANDLER)
    p = _cc_alarms(ui_template)[f"{_UI_STACK}-command-center-refresh-slow"]
    assert (p["Namespace"], p["MetricName"], p["Statistic"]) == ("AWS/Lambda", "Duration", "Maximum")
    assert p["Dimensions"] == [{"Name": "FunctionName", "Value": {"Ref": fn_id}}]
    assert (p["Threshold"], p["ComparisonOperator"]) == (60000, "GreaterThanThreshold")


def test_api_latency_alarm(ui_template: dict) -> None:
    fn_id, _ = _fn(ui_template, _API_HANDLER)
    p = _cc_alarms(ui_template)[f"{_UI_STACK}-command-center-api-latency"]
    assert (p["Namespace"], p["MetricName"], p["ExtendedStatistic"]) == (
        "AWS/Lambda", "Duration", "p95")
    assert p["Dimensions"] == [{"Name": "FunctionName", "Value": {"Ref": fn_id}}]
    assert (p["Period"], p["Threshold"], p["ComparisonOperator"]) == (
        900, 600, "GreaterThanThreshold")


def test_emf_names_match_refresher_constants(ui_template: dict) -> None:
    refresh_src = (_REPO / "services/command_center/refresh.py").read_text()
    assert 'EMF_NAMESPACE = "CMS/CommandCenter"' in refresh_src
    for name in ("ProviderSucceeded", "ProviderFailed"):
        assert f'"{name}"' in refresh_src
    assert '"Dimensions": [["Stage"]]' in refresh_src
