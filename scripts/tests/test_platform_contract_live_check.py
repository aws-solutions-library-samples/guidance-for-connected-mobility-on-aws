#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for ``scripts/platform_contract_live_check.py`` (spec 2026-12-17-platform-core-modules, Group 3).

Every AWS client is a real botocore client wrapped in ``Stubber``; no request leaves the process. The stubs
stand in for staging, so the group still needs the script's live run (``LIVE_TESTS=1``) before it closes.

Mutations (caught here): ``check_values`` comparing ``p["Value"] != p["Value"]`` (value check disabled) fails
``test_value_differing_from_export_fails``; dropping the ``m.group(3) != account`` clause fails
``test_foreign_account_pool_arn_fails``.

Run from repo root::

    deployment/.venv/bin/python -m pytest scripts/tests/test_platform_contract_live_check.py -q -p no:cacheprovider
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import sys
from pathlib import Path

import boto3
import pytest
from botocore.stub import ANY, Stubber

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("platform_contract_live_check",
                                               ROOT / "scripts/platform_contract_live_check.py")
lc = importlib.util.module_from_spec(_spec)
sys.modules["platform_contract_live_check"] = lc
_spec.loader.exec_module(lc)

STAGE, REGION, ACCOUNT = "staging", "us-west-2", "123456789012"  # AWS documentation placeholder
# Synthetic, assembled so no literal is shaped like a real pool id.
POOL_ID = REGION + "_" + "Syn" + "Pool" + "1"
CONTRACT = json.loads((ROOT / "shared/contract/platform-contract.json").read_text())
NOW = dt.datetime(2026, 12, 22, 12, 0, tzinfo=dt.timezone.utc)


@pytest.fixture(autouse=True)
def _no_creds(monkeypatch):
    for v in ("AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:9")


def _value(name: str) -> str:
    return {
        "auth/user-pool-id": POOL_ID,
        "auth/user-pool-arn": f"arn:aws:cognito-idp:{REGION}:{ACCOUNT}:userpool/{POOL_ID}",
        "auth/clients/fleet-console": "fleetclient123",
        "auth/clients/cs-portal": "csclient456",
        "ws/url": "wss://ws.example.invalid/staging",
        "streams/vehicles": f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/cms-staging-storage-vehicles/stream/x",
        "tables/vehicles": "cms-staging-storage-vehicles",
    }.get(name, f"v-{name}")


def _world():
    """A fully healthy stage: every reached key at its type, exports equal, every writer stack deployed."""
    keys = lc.expected_keys(CONTRACT, "M1")
    params = {k["name"]: {"Type": k["type"], "Value": _value(k["name"])} for k in keys}
    stacks = {f"cms-{STAGE}-{k['writer']}" for k in keys}
    exports = {t.format(stage=STAGE): _value(k) for k, t in lc.EXPORT_PAIRS}
    return params, stacks, exports


def _clients(params, stacks, exports, *, imports=None, coverage=True, vehicles=3, put_failed=0.0):
    c = {n: boto3.client(n, region_name=REGION) for n in ("ssm", "cloudformation", "sts", "dynamodb", "cloudwatch")}
    st = {n: Stubber(cl) for n, cl in c.items()}
    root = f"/platform/{STAGE}/"
    plist = [{"Name": root + n, "Type": p["Type"], "Value": p["Value"]} for n, p in params.items()]
    # Two pages, to exercise NextToken.
    st["ssm"].add_response("get_parameters_by_path", {"Parameters": plist[:5], "NextToken": "t1"},
                           {"Path": root, "Recursive": True, "MaxResults": 10})
    st["ssm"].add_response("get_parameters_by_path", {"Parameters": plist[5:]},
                           {"Path": root, "Recursive": True, "MaxResults": 10, "NextToken": "t1"})
    st["cloudformation"].add_response("list_stacks", {"StackSummaries": [
        {"StackName": s, "StackStatus": "UPDATE_COMPLETE", "CreationTime": NOW} for s in sorted(stacks)]},
        {"StackStatusFilter": ANY})
    st["cloudformation"].add_response("list_exports", {"Exports": [
        {"ExportingStackId": "x", "Name": n, "Value": v} for n, v in exports.items()]}, {})
    st["sts"].add_response("get_caller_identity", {"Account": ACCOUNT, "Arn": "arn:aws:iam::x:role/r", "UserId": "u"})
    for _k, t in lc.EXPORT_PAIRS:
        name = t.format(stage=STAGE)
        if name not in exports:
            continue
        importers = (imports or {}).get(name, [])
        if importers:
            st["cloudformation"].add_response("list_imports", {"Imports": importers}, {"ExportName": name})
        else:
            st["cloudformation"].add_client_error(
                "list_imports", service_error_code="ValidationError",
                service_message=f"Export '{name}' is not imported by any stack.", expected_params={"ExportName": name})
    cache = f"cms-{STAGE}-storage-dashboard-metrics-cache"
    item = {"metricKey": {"S": lc.COVERAGE_KEY}, "computedAt": {"S": "2026-12-22T11:00:00Z"},
            "totalCars": {"N": "2"}} if coverage is True else None
    if coverage in ("no-table", "denied"):  # no cache table in --region (us-east-1), or any other error
        st["dynamodb"].add_client_error("get_item",
                                        service_error_code=("ResourceNotFoundException" if coverage == "no-table"
                                                            else "AccessDeniedException"),
                                        service_message="stubbed",
                                        expected_params={"TableName": cache,
                                                         "Key": {"metricKey": {"S": lc.COVERAGE_KEY}}})
    else:
        st["dynamodb"].add_response("get_item", {"Item": item} if item else {},
                                    {"TableName": cache, "Key": {"metricKey": {"S": lc.COVERAGE_KEY}}})
    if item:
        st["dynamodb"].add_response("scan", {"Items": [{"vin": {"S": f"V{i}"}} for i in range(vehicles)]},
                                    {"TableName": "cms-staging-storage-vehicles", "ProjectionExpression": "vin"})
    st["cloudwatch"].add_response("get_metric_statistics", {"Datapoints": [
        {"Sum": put_failed, "Timestamp": NOW}]}, {
        "Namespace": lc.METRIC_NAMESPACE, "MetricName": lc.METRIC_NAME,
        "Dimensions": [{"Name": "stage", "Value": STAGE}], "StartTime": NOW - dt.timedelta(minutes=60),
        "EndTime": NOW, "Period": 3600, "Statistics": ["Sum"]})
    for s in st.values():
        s.activate()
    return c, st


def _run(params, stacks, exports, argv=(), **kw):
    clients, st = _clients(params, stacks, exports, **kw)
    args = lc.parse_args(["--stage", STAGE, "--region", REGION, *argv])
    res = lc.run(args, clients, lc.Results(quiet=True), now=lambda: NOW)
    for s in st.values():
        s.assert_no_pending_responses()
    return res


def _statuses(res, check):
    return {r["item"]: r["status"] for r in res.rows if r["check"] == check}


def test_refuses_without_live_tests(monkeypatch, capsys):
    monkeypatch.delenv("LIVE_TESTS", raising=False)
    called = []
    assert lc.main(["--stage", STAGE], clients={"ssm": called}) == 2
    assert "LIVE_TESTS=1" in capsys.readouterr().err
    assert called == []


def test_healthy_stage_passes(monkeypatch):
    monkeypatch.setenv("LIVE_TESTS", "1")
    params, stacks, exports = _world()
    res = _run(params, stacks, exports)
    assert not res.failed, [r for r in res.rows if r["status"] == "FAIL"]
    keys = _statuses(res, "keys")
    assert keys["mqtt/topic-schemes"] == "PASS" and keys["signal-extension-branch"] == "PASS"
    assert "api/url" not in keys  # M3 key not reached at M1
    assert set(_statuses(res, "values").values()) == {"PASS"}
    assert set(_statuses(res, "imports").values()) == {"PASS"}
    cov = [r for r in res.rows if r["check"] == "coverage"][0]
    assert cov["status"] == "PASS" and "difference 1" in cov["reason"]
    assert _statuses(res, "events") == {lc.METRIC_NAME: "PASS"}


def test_missing_key_fails():
    params, stacks, exports = _world()
    del params["tables/fleets"]
    res = _run(params, stacks, exports)
    assert _statuses(res, "keys")["tables/fleets"] == "FAIL" and res.failed


def test_type_mismatch_fails():
    params, stacks, exports = _world()
    params["msk/subnet-ids"]["Type"] = "String"
    res = _run(params, stacks, exports)
    assert _statuses(res, "keys")["msk/subnet-ids"] == "FAIL"


def test_unexpected_core_name_fails_but_modules_names_allowed():
    params, stacks, exports = _world()
    params["auth/rogue"] = {"Type": "String", "Value": "x"}
    params["modules/sdv/version"] = {"Type": "String", "Value": "1"}
    res = _run(params, stacks, exports)
    keys = _statuses(res, "keys")
    assert keys["auth/rogue"] == "FAIL" and "modules/sdv/version" not in keys


def test_undeployed_writer_is_skip():
    params, stacks, exports = _world()
    stacks.discard(f"cms-{STAGE}-msk")
    for n in [n for n in params if n.startswith("msk/") and n != "msk/scram-bootstrap"]:
        del params[n]
    res = _run(params, stacks, exports)
    keys = _statuses(res, "keys")
    assert keys["msk/cluster-arn"] == "SKIP" and keys["msk/scram-bootstrap"] == "PASS"
    reason = [r for r in res.rows if r["item"] == "msk/cluster-arn"][0]["reason"]
    assert f"cms-{STAGE}-msk" in reason
    assert not res.failed


def test_value_differing_from_export_fails():
    params, stacks, exports = _world()
    params["auth/clients/cs-portal"]["Value"] = "fleetclient123"  # same-account client swap
    res = _run(params, stacks, exports)
    assert _statuses(res, "values")["auth/clients/cs-portal"] == "FAIL" and res.failed


def test_foreign_account_pool_arn_fails():
    params, stacks, exports = _world()
    foreign_account = "9" * 6 + "8" * 6  # synthetic, built from short literals
    foreign = f"arn:aws:cognito-idp:{REGION}:{foreign_account}:userpool/{POOL_ID}"
    params["auth/user-pool-arn"]["Value"] = foreign
    exports[f"cms-{STAGE}-ui-user-pool-arn"] = foreign  # export edited too: only the owner check can catch it
    res = _run(params, stacks, exports)
    assert _statuses(res, "values")["auth/user-pool-arn#owner"] == "FAIL"
    assert _statuses(res, "values")["auth/user-pool-arn"] == "PASS"


def test_wrong_region_pool_arn_fails():
    params, stacks, exports = _world()
    arn = f"arn:aws:cognito-idp:us-east-1:{ACCOUNT}:userpool/{POOL_ID}"
    params["auth/user-pool-arn"]["Value"] = arn
    exports[f"cms-{STAGE}-ui-user-pool-arn"] = arn
    res = _run(params, stacks, exports)
    assert _statuses(res, "values")["auth/user-pool-arn#owner"] == "FAIL"


def test_nonempty_import_fails_and_reports_with_expect_imports():
    params, stacks, exports = _world()
    name = f"cms-{STAGE}-ui-user-pool-arn"
    res = _run(params, stacks, exports, imports={name: ["cms-staging-commands"]})
    assert _statuses(res, "imports")[name] == "FAIL"
    res = _run(params, stacks, exports, argv=["--expect-imports"], imports={name: ["cms-staging-commands"]})
    row = [r for r in res.rows if r["item"] == name][0]
    assert row["status"] == "NOTE" and "cms-staging-commands" in row["reason"] and not res.failed


def test_missing_coverage_fails_only_with_require():
    params, stacks, exports = _world()
    assert _statuses(_run(params, stacks, exports, coverage=False), "coverage")[lc.COVERAGE_KEY] == "SKIP"
    res = _run(params, stacks, exports, argv=["--require-coverage"], coverage=False)
    assert _statuses(res, "coverage")[lc.COVERAGE_KEY] == "FAIL"


def test_coverage_table_absent_in_region_skips_unless_required():
    """--region us-east-1 (the ui-analytics keys) has no cache table: SKIP, not a crash; FAIL with --require-coverage.
    Other DynamoDB errors still raise."""
    params, stacks, exports = _world()
    res = _run(params, stacks, exports, coverage="no-table")
    row = [r for r in res.rows if r["check"] == "coverage"][0]
    assert row["status"] == "SKIP" and "does not exist in this Region" in row["reason"] and not res.failed
    res = _run(params, stacks, exports, argv=["--require-coverage"], coverage="no-table")
    assert _statuses(res, "coverage")[lc.COVERAGE_KEY] == "FAIL"


def test_coverage_read_error_other_than_missing_table_raises():
    """AccessDenied or a throttle on the cache read is not a SKIP. Mutation: drop the re-raise -> fails."""
    import botocore.exceptions

    params, stacks, exports = _world()
    clients, _st = _clients(params, stacks, exports, coverage="denied")
    args = lc.parse_args(["--stage", STAGE, "--region", REGION])
    with pytest.raises(botocore.exceptions.ClientError, match="AccessDenied"):
        lc.run(args, clients, lc.Results(quiet=True), now=lambda: NOW)


def test_put_failed_metric_nonzero_fails():
    params, stacks, exports = _world()
    res = _run(params, stacks, exports, put_failed=2.0)
    assert _statuses(res, "events")[lc.METRIC_NAME] == "FAIL"


def test_main_json_exit_code(monkeypatch, capsys):
    monkeypatch.setenv("LIVE_TESTS", "1")
    params, stacks, exports = _world()
    del params["tables/fleets"]
    clients, _st = _clients(params, stacks, exports)
    monkeypatch.setattr(lc.dt, "datetime", type("D", (dt.datetime,), {"now": staticmethod(lambda tz=None: NOW)}))
    assert lc.main(["--stage", STAGE, "--region", REGION, "--json"], clients=clients) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["failed"] is True and any(r["item"] == "tables/fleets" for r in out["rows"])
