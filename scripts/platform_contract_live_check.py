#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Live check of the platform contract's SSM keys on a deployed stage (spec 2026-12-17-platform-core-modules, M1).

Runs against REAL AWS. Read-only: ssm GetParametersByPath, cloudformation ListStacks / ListExports / ListImports,
sts GetCallerIdentity, dynamodb GetItem / Scan (projection ``vin`` only), cloudwatch GetMetricStatistics. It writes
nothing and prints parameter *names*, never their values.

Checks:
  1 keys      every contract key whose milestone is reached (``--milestone``, default M1) plus the synth-time core
              keys exists at ``/platform/<stage>/<name>`` with the contract type, when its writer stack
              (``cms-<stage>-<interimWriter or writer>``) is deployed; SKIP (named) when it isn't. No name under
              ``/platform/<stage>/`` outside ``modules/`` that the contract doesn't define.
  2 values    until M6 removes the exports, each auth/ws/streams key equals its CloudFormation export, and
              ``auth/user-pool-arn`` names a pool in the caller's account and ``--region`` whose id is
              ``auth/user-pool-id`` (security review p464-g3-a W remediation 2: catches an out-of-band SSM edit).
  3 imports   ListImports of each of those exports is empty (``--expect-imports``: report instead of fail, for a run
              before the importers deploy).
  4 coverage  the dashboard-metrics-cache item ``vehicle-attributes-coverage`` has computedAt and totalCars;
              its totalCars is compared with a projected Scan count of the vehicles table (difference reported).
              A missing item FAILs only with ``--require-coverage``.
  5 events    ``VehicleAttributesEventPutFailed`` (Platform/VehicleAttributes, dimension stage) sums to 0 over the
              last ``--since-minutes`` (security review p464-g3-b S4: a denied PutEvents is only counted there).

Usage:
  LIVE_TESTS=1 deployment/.venv/bin/python scripts/platform_contract_live_check.py --stage staging [--json]
Exit 0 pass (SKIP/NOTE allowed), 1 any FAIL, 2 refused (LIVE_TESTS unset).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable

CONTRACT = Path(__file__).resolve().parents[1] / "shared/contract/platform-contract.json"

# SSM key -> export name template (until M6 removes the exports).
EXPORT_PAIRS = (
    ("auth/user-pool-id", "cms-{stage}-ui-user-pool-id"),
    ("auth/user-pool-arn", "cms-{stage}-ui-user-pool-arn"),
    ("auth/clients/fleet-console", "cms-{stage}-ui-user-pool-client-id"),
    ("auth/clients/cs-portal", "cms-{stage}-ui-cs-portal-client-id"),
    ("ws/url", "cms-{stage}-ui-ws-endpoint"),
    ("streams/vehicles", "cms-{stage}-storage-vehicles-stream-arn"),
)
COVERAGE_KEY = "vehicle-attributes-coverage"
METRIC_NAMESPACE = "Platform/VehicleAttributes"
METRIC_NAME = "VehicleAttributesEventPutFailed"
# Every ListStacks status except DELETE_COMPLETE: a stack in any of these exists.
LIVE_STACK_STATUSES = [
    "CREATE_IN_PROGRESS", "CREATE_FAILED", "CREATE_COMPLETE", "ROLLBACK_IN_PROGRESS", "ROLLBACK_FAILED",
    "ROLLBACK_COMPLETE", "DELETE_IN_PROGRESS", "DELETE_FAILED", "UPDATE_IN_PROGRESS",
    "UPDATE_COMPLETE_CLEANUP_IN_PROGRESS", "UPDATE_COMPLETE", "UPDATE_FAILED", "UPDATE_ROLLBACK_IN_PROGRESS",
    "UPDATE_ROLLBACK_FAILED", "UPDATE_ROLLBACK_COMPLETE_CLEANUP_IN_PROGRESS", "UPDATE_ROLLBACK_COMPLETE",
    "REVIEW_IN_PROGRESS", "IMPORT_IN_PROGRESS", "IMPORT_COMPLETE", "IMPORT_ROLLBACK_IN_PROGRESS",
    "IMPORT_ROLLBACK_FAILED", "IMPORT_ROLLBACK_COMPLETE",
]
_POOL_ARN = re.compile(r"^arn:(aws[a-z-]*):cognito-idp:([a-z0-9-]+):(\d{12}):userpool/([\w-]+)$")


class Results:
    def __init__(self, quiet: bool = False) -> None:
        self.rows: list[dict[str, str]] = []
        self.quiet = quiet

    def add(self, check: str, status: str, item: str, reason: str) -> None:
        self.rows.append({"check": check, "status": status, "item": item, "reason": reason})
        if not self.quiet:
            print(f"  [{status}] {check} {item}: {reason}", flush=True)

    def status_of(self, check: str, item: str) -> list[str]:
        return [r["status"] for r in self.rows if r["check"] == check and r["item"] == item]

    @property
    def failed(self) -> bool:
        return any(r["status"] == "FAIL" for r in self.rows)


def _milestone(m: str) -> int:
    return int(m.lstrip("M"))


def expected_keys(contract: dict, milestone: str) -> list[dict]:
    """Contract keys reached by ``milestone`` plus the synth-time core keys, each with its writer stack suffix."""
    reached = _milestone(milestone)
    keys = [{"name": k["name"], "type": k["type"], "writer": k.get("interimWriter") or k["writer"]}
            for k in contract["keys"] if _milestone(k["milestone"]) <= reached]
    keys += [{"name": k["name"], "type": k["type"], "writer": k["writer"]} for k in contract["synthTimeCoreKeys"]]
    return keys


def list_parameters(ssm: Any, root: str) -> dict[str, dict]:
    """Every parameter under ``root`` (recursive), keyed by the name relative to ``root``."""
    out: dict[str, dict] = {}
    kwargs: dict[str, Any] = {"Path": root, "Recursive": True, "MaxResults": 10}
    while True:
        page = ssm.get_parameters_by_path(**kwargs)
        for p in page.get("Parameters", []):
            out[p["Name"][len(root):]] = p
        if not page.get("NextToken"):
            return out
        kwargs["NextToken"] = page["NextToken"]


def live_stacks(cfn: Any) -> set[str]:
    names: set[str] = set()
    kwargs: dict[str, Any] = {"StackStatusFilter": LIVE_STACK_STATUSES}
    while True:
        page = cfn.list_stacks(**kwargs)
        names.update(s["StackName"] for s in page.get("StackSummaries", []))
        if not page.get("NextToken"):
            return names
        kwargs["NextToken"] = page["NextToken"]


def list_exports(cfn: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    kwargs: dict[str, Any] = {}
    while True:
        page = cfn.list_exports(**kwargs)
        out.update({e["Name"]: e["Value"] for e in page.get("Exports", [])})
        if not page.get("NextToken"):
            return out
        kwargs["NextToken"] = page["NextToken"]


def check_keys(contract: dict, params: dict[str, dict], stacks: set[str], stage: str, milestone: str,
               res: Results) -> None:
    allowed = {k["name"] for k in contract["keys"]} | {k["name"] for k in contract["synthTimeCoreKeys"]}
    for key in expected_keys(contract, milestone):
        name, stack = key["name"], f"cms-{stage}-{key['writer']}"
        if stack not in stacks:
            res.add("keys", "SKIP", name, f"writer stack {stack} is not deployed")
            continue
        p = params.get(name)
        if p is None:
            res.add("keys", "FAIL", name, f"missing at /platform/{stage}/{name} (writer {stack} is deployed)")
        elif p.get("Type") != key["type"]:
            res.add("keys", "FAIL", name, f"type {p.get('Type')}, contract says {key['type']}")
        else:
            res.add("keys", "PASS", name, f"present, {key['type']}")
    for name in sorted(params):
        if not name.startswith("modules/") and name not in allowed:
            res.add("keys", "FAIL", name, "not a contract key (only modules/ may hold names the contract lacks)")


def check_values(params: dict[str, dict], exports: dict[str, str], stage: str, account: str, region: str,
                 res: Results) -> None:
    for key, export_t in EXPORT_PAIRS:
        export = export_t.format(stage=stage)
        p = params.get(key)
        if p is None:
            res.add("values", "SKIP", key, "key absent (reported by check 1)")
        elif export not in exports:
            res.add("values", "FAIL", key, f"export {export} not found")
        elif p["Value"] != exports[export]:
            res.add("values", "FAIL", key, f"value differs from export {export}")
        else:
            res.add("values", "PASS", key, f"equals export {export}")
    arn = params.get("auth/user-pool-arn")
    if arn is None:
        return
    m = _POOL_ARN.match(arn["Value"])
    pool_id = params.get("auth/user-pool-id", {}).get("Value")
    if not m:
        res.add("values", "FAIL", "auth/user-pool-arn#owner", "not a Cognito user pool ARN")
    elif m.group(3) != account or m.group(2) != region:
        res.add("values", "FAIL", "auth/user-pool-arn#owner",
                f"pool is in {m.group(3)}/{m.group(2)}, caller is {account}/{region}")
    elif pool_id is not None and m.group(4) != pool_id:
        res.add("values", "FAIL", "auth/user-pool-arn#owner", "pool id differs from auth/user-pool-id")
    else:
        res.add("values", "PASS", "auth/user-pool-arn#owner", "caller's account and Region")


def check_imports(cfn: Any, exports: dict[str, str], stage: str, expect_imports: bool, res: Results) -> None:
    from botocore.exceptions import ClientError  # noqa: PLC0415

    for _key, export_t in EXPORT_PAIRS:
        export = export_t.format(stage=stage)
        if export not in exports:
            res.add("imports", "SKIP", export, "export not present")
            continue
        importers: list[str] = []
        kwargs: dict[str, Any] = {"ExportName": export}
        try:
            while True:
                page = cfn.list_imports(**kwargs)
                importers += page.get("Imports", [])
                if not page.get("NextToken"):
                    break
                kwargs["NextToken"] = page["NextToken"]
        except ClientError as exc:
            # CloudFormation answers ValidationError "... is not imported by any stack" for an unimported export.
            if "not imported" not in str(exc):
                raise
        if not importers:
            res.add("imports", "PASS", export, "no importers")
        elif expect_imports:
            res.add("imports", "NOTE", export, f"still imported by {', '.join(sorted(importers))}")
        else:
            res.add("imports", "FAIL", export, f"still imported by {', '.join(sorted(importers))}")


def check_coverage(ddb: Any, params: dict[str, dict], stage: str, require: bool, res: Results) -> None:
    cache = f"cms-{stage}-storage-dashboard-metrics-cache"
    try:
        item = ddb.get_item(TableName=cache, Key={"metricKey": {"S": COVERAGE_KEY}}).get("Item")
    except Exception as exc:  # noqa: BLE001  botocore ClientError; only the missing-table code is expected
        code = getattr(exc, "response", {}).get("Error", {}).get("Code")
        if code != "ResourceNotFoundException":
            raise
        # The cache table lives in the stage Region; a run with --region us-east-1 (ui-analytics keys) has none.
        res.add("coverage", "FAIL" if require else "SKIP", COVERAGE_KEY, f"{cache} does not exist in this Region")
        return
    if item is None:
        res.add("coverage", "FAIL" if require else "SKIP", COVERAGE_KEY, f"no item in {cache}")
        return
    missing = [f for f in ("computedAt", "totalCars") if f not in item]
    if missing:
        res.add("coverage", "FAIL", COVERAGE_KEY, f"item lacks {', '.join(missing)}")
        return
    vehicles = params.get("tables/vehicles", {}).get("Value") or f"cms-{stage}-storage-vehicles"
    count = 0
    kwargs: dict[str, Any] = {"TableName": vehicles, "ProjectionExpression": "vin"}
    while True:
        page = ddb.scan(**kwargs)
        count += len(page.get("Items", []))
        if "LastEvaluatedKey" not in page:
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    total = int(item["totalCars"]["N"])
    res.add("coverage", "PASS", COVERAGE_KEY,
            f"computedAt {item['computedAt']['S']}, totalCars {total}, vehicles table {count} "
            f"(difference {count - total})")


def check_events(cw: Any, stage: str, since_minutes: int, now: dt.datetime, res: Results) -> None:
    period = max(60, since_minutes * 60)  # one datapoint over the whole window
    resp = cw.get_metric_statistics(
        Namespace=METRIC_NAMESPACE, MetricName=METRIC_NAME, Dimensions=[{"Name": "stage", "Value": stage}],
        StartTime=now - dt.timedelta(minutes=since_minutes), EndTime=now, Period=period, Statistics=["Sum"])
    total = sum(d.get("Sum", 0) for d in resp.get("Datapoints", []))
    res.add("events", "PASS" if total == 0 else "FAIL", METRIC_NAME,
            f"sum {total:g} over the last {since_minutes} min")


def make_clients(region: str) -> dict[str, Any]:
    import boto3  # noqa: PLC0415

    s = boto3.Session(region_name=region)
    return {n: s.client(n) for n in ("ssm", "cloudformation", "sts", "dynamodb", "cloudwatch")}


def run(args: argparse.Namespace, clients: dict[str, Any], res: Results,
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.timezone.utc)) -> Results:
    contract = json.loads(Path(args.contract).read_text())
    root = contract["ssmRoot"].format(stage=args.stage)
    ssm, cfn = clients["ssm"], clients["cloudformation"]
    params = list_parameters(ssm, root)
    stacks = live_stacks(cfn)
    check_keys(contract, params, stacks, args.stage, args.milestone, res)
    exports = list_exports(cfn)
    account = clients["sts"].get_caller_identity()["Account"]
    check_values(params, exports, args.stage, account, args.region, res)
    check_imports(cfn, exports, args.stage, args.expect_imports, res)
    check_coverage(clients["dynamodb"], params, args.stage, args.require_coverage, res)
    check_events(clients["cloudwatch"], args.stage, args.since_minutes, now(), res)
    return res


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--stage", required=True)
    ap.add_argument("--region", default="us-west-2")
    ap.add_argument("--milestone", default="M1")
    ap.add_argument("--contract", default=str(CONTRACT))
    ap.add_argument("--expect-imports", action="store_true",
                    help="report remaining importers instead of failing (run before the importers deploy)")
    ap.add_argument("--require-coverage", action="store_true", help="FAIL when the coverage item is missing")
    ap.add_argument("--since-minutes", type=int, default=60)
    ap.add_argument("--json", action="store_true", help="print the result rows as JSON at the end")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None, clients: dict[str, Any] | None = None) -> int:
    args = parse_args(argv)
    if os.environ.get("LIVE_TESTS") != "1":
        print("refused: set LIVE_TESTS=1 to run against real AWS", file=sys.stderr)
        return 2
    res = Results(quiet=args.json)
    run(args, clients or make_clients(args.region), res)
    if args.json:
        print(json.dumps({"stage": args.stage, "region": args.region, "failed": res.failed, "rows": res.rows},
                         indent=2))
    else:
        counts = {s: sum(r["status"] == s for r in res.rows) for s in ("PASS", "FAIL", "SKIP", "NOTE")}
        print(" ".join(f"{k}={v}" for k, v in counts.items()))
    return 1 if res.failed else 0


if __name__ == "__main__":
    sys.exit(main())
