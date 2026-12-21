# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""main_api's DynamoDB grant names its tables (issue 2026-10-05-main-api-table-grant).

The main_api role held Get/Put/Update/Delete/Query/Scan on `table/*`: every table in
the account and Region, including AVX's (vsa-*) and DMS's (dms-*). This guard derives
the tables main_api's code can name, from its source and the synthesized Lambda
environment, and requires the grant to be exactly that set:

- a table the code names but the grant lacks fails here, not as AccessDenied in staging;
- a granted table the code never names fails too (least privilege);
- AVX's tables are read-only (GetItem, Query) on the three indexes main_api queries;
- nothing on the role grants DynamoDB on `table/*` or a table outside the set.

A name is derived from main_api's non-test modules (not docstrings):
- an all-caps string containing TABLE is an environment variable: its value on the
  synthesized Lambda, or the handler's own default when the Lambda doesn't set it
  (`_UNSET_DEFAULTS`); an unknown unset one fails, so a new table variable needs a
  decision here;
- an f-string `cms-{...}-<name>` / `vsa-{...}-<name>` or a `cms-prod-<name>` default
  is a table name for this stage, unless listed in `_NOT_TABLES`.

Synthetic identifiers only: the AWS-documentation account placeholder.

Run (from deployment/):
    .venv/bin/python -m pytest stacks/tests/test_main_api_table_grant.py -v
"""
from __future__ import annotations

import ast
import importlib
import json
import os
import re
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parent.parent
_MAIN_API = _DEPLOYMENT.parent / "modules/cms_ui/source/handlers/main_api"
for _dir in (str(_DEPLOYMENT), str(_HERE.parent)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_UI_STACK = f"cms-{_STAGE}-ui"
_TABLE_ARN = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/"

if not (_DEPLOYMENT.parent / "modules/cms_ui/source/frontend/build").is_dir():
    pytest.skip("synth needs modules/cms_ui/source/frontend/build (yarn build)", allow_module_level=True)

# Strings that match a table-name shape but name something else.
_NOT_TABLES = {
    "cms-{}-demo-user-password",  # a Secrets Manager secret
    "cms-{}-ota-artifacts-reader",  # an IoT role alias (iot_device_policy.ota_role_alias_name, SDV OTA v1a)
}

# Tables that main_api names but whose DynamoDB grant lives outside MainApiTables
# (they have their own Sid'd statement with a narrower action set).  These are in
# `_referenced()` so `test_no_dynamodb_grant_outside_the_named_tables` still passes,
# but they must not appear in `MainApiTables` (which grants writes).
_BESPOKE_GRANTS = {
    # LivePlanRosterRead: GetItem-only on planDate='roster' partition (issue
    # 2026-10-21-vehicle-page-no-tire-pressure).  Adding it to MainApiTables
    # would grant PutItem/UpdateItem/DeleteItem/Query/Scan on a live-plan table.
    f"cms-{_STAGE}-storage-live-plan",
    # VehicleSnapshotRead: GetItem+BatchGetItem-only on the snapshot table (task
    # 5.1 Stage B, spec 2026-10-22-vehicle-data-consistency).  Adding it to
    # MainApiTables would grant write operations on the snapshot table.
    f"cms-{_STAGE}-storage-vehicle-snapshot",
    # LksVehicleStateQuery: Query-only on the LKS vehicle-state table (spec
    # 2026-12-01-fwe-last-known-state, task T4.1).  Adding it to MainApiTables
    # would grant write operations on the LKS table.
    f"cms-{_STAGE}-lks-vehicle-state",
    # LksStateTemplatesRead: GetItem-only on the state-templates table (C5,
    # issue 2026-12-05-lks-deleted-template-listed).  Adding it to MainApiTables
    # would grant write operations on the templates table.
    f"cms-{_STAGE}-state-templates",
    # VehicleCampaignStatusQuery: Query-only on status table + campaignId-index (W10,
    # review g3-cycle1). Adding it to MainApiTables would grant
    # PutItem/UpdateItem/DeleteItem/Scan. Source reference is pending (T3.4 handler
    # work); pinned by test_campaign_status_grants.py::TestMainApiGrant.
    f"cms-{_STAGE}-vehicle-campaign-status",
    # CriticalEventsRead: Query+GetItem+Scan only on the episodes table (spec T4.5).
    # Adding it to MainApiTables would grant writes; episodes are written only
    # by the engine role (S2).  Pinned by test_ui_stack_critical_events_grant.py.
    f"cms-{_STAGE}-critical-events",
    # CriticalEventRulesRead: Scan-only on the rules table (spec T4.5).
    # Adding it to MainApiTables would grant writes; rules are written only
    # by the seeder role (S1).  Pinned by test_ui_stack_critical_events_grant.py.
    f"cms-{_STAGE}-critical-event-rules",
    # Read-only (MainApiEventCatalogRead), test_event_catalog_write_grants.py.
    f"cms-{_STAGE}-event-catalog",
}


def _fi_queue():
    if str(_MAIN_API) not in sys.path:
        sys.path.insert(0, str(_MAIN_API))
    return importlib.import_module("fi_action_queue"), importlib.import_module("avx_findings")


def _unset_defaults(env: dict) -> dict:
    """What the handler reads when the Lambda doesn't set the variable."""
    fiq, _ = _fi_queue()
    latest = importlib.import_module("safety_alerts_scoped").latest_table_name
    alerts_summary = importlib.import_module("maintenance_alerts_read").summary_table_name
    avx = fiq.table_names({"DEPLOYMENT_STAGE": _STAGE})
    return {
        "COMMANDS_TABLE": f"cms-{_STAGE}-storage-commands",  # index.py's default
        # The handler's own derivation, with the variable unset.
        "SAFETY_EVENTS_LATEST_TABLE_NAME": latest(env["SAFETY_EVENTS_TABLE_NAME"], env={}),
        "MAINTENANCE_ALERTS_LATEST_TABLE_NAME": alerts_summary(env["MAINTENANCE_ALERTS_TABLE_NAME"], env={}),
        "AVX_FINDINGS_TABLE_NAME": avx["findings"],
        "AVX_ACTIONS_TABLE_NAME": avx["actions"],
        "AVX_AGENT_RUNS_TABLE_NAME": avx["runs"],
        "AVX_APPROVAL_RULES_TABLE_NAME": avx["rules"],
    }


def _source_strings():
    """(all-caps TABLE names, table-shaped literals) in main_api's non-test modules."""
    env_names, literals = set(), set()
    files = sorted(p for p in _MAIN_API.glob("*.py") if not p.name.startswith("test_"))
    assert len(files) > 10, files
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr)}
        for node in ast.walk(tree):
            if id(node) in docstrings:
                continue
            if isinstance(node, ast.JoinedStr):
                text = "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
                if re.match(r"^(cms|vsa|dms)-\{\}-", text):
                    literals.add(text)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if re.fullmatch(r"[A-Z][A-Z0-9_]*TABLE[A-Z0-9_]*", node.value):
                    env_names.add(node.value)
                elif re.fullmatch(r"(cms|vsa|dms)-prod-[a-z0-9-]+", node.value):
                    literals.add(node.value.replace("-prod-", "-{}-", 1))
    return env_names, literals


def _synth() -> dict:
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    overrides = {"DEPLOYMENT_STAGE": _STAGE, "DRIVER_SELF_GUARD_ENABLED": "true"}
    saved = {k: os.environ.get(k) for k in overrides}
    os.environ.update(overrides)
    try:
        app = App()
        UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        return json.loads(json.dumps(app.synth().get_stack_by_name(_UI_STACK).template))
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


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


# IAM limits: 6,144 characters per managed policy; 10,240 across a role's inline
# policies. Whitespace doesn't count. The live main_api role also carries
# `CmsDeviceFarmViewer`, an inline policy attached by hand outside CDK (1,238
# characters on 2026-10-05), which the inline budget must leave room for.
_MANAGED_LIMIT = 6144
_INLINE_LIMIT = 10240
_HAND_ATTACHED_INLINE = 1238
_MARGIN = 300


def _size(doc) -> int:
    return len(json.dumps(_resolve_tree(doc), separators=(",", ":")))


def _resolve_tree(node):
    if isinstance(node, dict) and ("Fn::Join" in node or node == {"Ref": "AWS::Partition"}):
        return _resolve(node)
    if isinstance(node, dict):
        return {k: _resolve_tree(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_resolve_tree(v) for v in node]
    return node


@pytest.fixture(scope="module")
def template():
    return _synth()


@pytest.fixture(scope="module")
def synth(template):
    fns = [r["Properties"] for r in template["Resources"].values()
           if r.get("Type") == "AWS::Lambda::Function"
           and r["Properties"].get("Handler") == "index.handler"
           and "FLEET_ENROLLMENT_TABLE_NAME" in ((r["Properties"].get("Environment") or {}).get("Variables") or {})]
    assert len(fns) == 1, f"expected one main_api Lambda, found {len(fns)}"
    fn = fns[0]
    role_id = fn["Role"]["Fn::GetAtt"][0]
    role = template["Resources"][role_id]["Properties"]
    statements = []
    for p in role.get("Policies") or []:
        statements += [dict(s, _policy=p["PolicyName"]) for s in p["PolicyDocument"]["Statement"]]
    managed_refs = {m["Ref"] for m in role.get("ManagedPolicyArns") or [] if isinstance(m, dict) and "Ref" in m}
    for rid, r in template["Resources"].items():
        props = r.get("Properties", {})
        if r.get("Type") == "AWS::IAM::Policy" and {"Ref": role_id} in props.get("Roles", []):
            statements += [dict(s, _policy="attached") for s in props["PolicyDocument"]["Statement"]]
        if r.get("Type") == "AWS::IAM::ManagedPolicy" and (
                rid in managed_refs or {"Ref": role_id} in props.get("Roles", [])):
            statements += [dict(s, _policy=f"managed:{rid}") for s in props["PolicyDocument"]["Statement"]]
    env = {k: v for k, v in fn["Environment"]["Variables"].items() if isinstance(v, str)}
    return env, statements


def _referenced(env: dict) -> set:
    env_names, literals = _source_strings()
    defaults = _unset_defaults(env)
    names = set()
    unknown = []
    for var in sorted(env_names):
        if var in env and env[var]:
            names.add(env[var])
        elif var in defaults:
            names.add(defaults[var])
        else:
            unknown.append(var)
    assert not unknown, (
        f"main_api names table variable(s) {unknown} that the Lambda doesn't set and this guard "
        "has no default for: set them on the Lambda or add the handler's default to _unset_defaults"
    )
    for text in literals - _NOT_TABLES:
        if text == "vsa-{}-{}":  # fi_action_queue.table_names(); covered by the AVX_* defaults
            continue
        assert text.count("{}") == 1, f"can't resolve table-name literal {text!r}"
        names.add(text.replace("{}", _STAGE))
    return names


def _dynamo_statements(statements):
    for s in statements:
        # A statement this guard can't read as an action list would hide a grant.
        assert "NotAction" not in s and "NotResource" not in s, s
        assert not any(a in ("*", "dynamodb:*") or a.endswith(":*") and a.startswith("dynamodb")
                       for a in _as_list(s["Action"])), s
    return [s for s in statements if any(a.startswith("dynamodb:") for a in _as_list(s["Action"]))]


def _by_sid(statements, sid):
    found = [s for s in statements if s.get("Sid") == sid]
    assert len(found) == 1, f"expected one {sid} statement, found {len(found)}"
    return found[0]


def test_derivation_is_not_vacuous(synth):
    env, _ = synth
    names = _referenced(env)
    for must in (f"cms-{_STAGE}-storage-vehicles", f"cms-{_STAGE}-storage-fleets",
                 f"cms-{_STAGE}-storage-safety-events-latest", f"cms-{_STAGE}-campaigns",
                 f"cms-{_STAGE}-storage-maintenance-alerts-latest",
                 f"vsa-{_STAGE}-avx-findings"):
        assert must in names, must
    assert len(names) >= 25, sorted(names)


def test_cms_tables_granted_are_exactly_those_main_api_names(synth):
    env, statements = synth
    # Exclude tables whose grant lives outside MainApiTables (they have their own
    # Sid'd statement; adding them here would also grant writes).
    want = {n for n in _referenced(env) if n.startswith("cms-")} - _BESPOKE_GRANTS
    stmt = _by_sid(statements, "MainApiTables")
    resources = {_resolve(r) for r in _as_list(stmt["Resource"])}
    tables = {r[len(_TABLE_ARN):] for r in resources if r.startswith(_TABLE_ARN) and "/index/" not in r}
    assert tables == want, (f"missing from the grant: {sorted(want - tables)}; "
                            f"granted but never named: {sorted(tables - want)}")
    # Each table and its own indexes, nothing else.
    assert resources == {f"{_TABLE_ARN}{t}" for t in want} | {f"{_TABLE_ARN}{t}/index/*" for t in want}
    assert set(_as_list(stmt["Action"])) == {
        "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem",
        "dynamodb:DeleteItem", "dynamodb:Query", "dynamodb:Scan"}


def test_avx_tables_are_read_only_on_the_indexes_main_api_queries(synth):
    env, statements = synth
    fiq, avxf = _fi_queue()
    want = {n for n in _referenced(env) if n.startswith("vsa-")}
    names = fiq.table_names({"DEPLOYMENT_STAGE": _STAGE})
    assert want == set(names.values()), sorted(want)
    stmt = _by_sid(statements, "MainApiAvxTablesRead")
    assert set(_as_list(stmt["Action"])) == {"dynamodb:GetItem", "dynamodb:Query"}
    assert {_resolve(r) for r in _as_list(stmt["Resource"])} == (
        {f"{_TABLE_ARN}{t}" for t in want}
        | {f"{_TABLE_ARN}{names['findings']}/index/{avxf.INDEX_NAME}",
           f"{_TABLE_ARN}{names['findings']}/index/{fiq.FINDINGS_BY_FLEET_INDEX}",
           f"{_TABLE_ARN}{names['actions']}/index/{fiq.ACTIONS_BY_FLEET_INDEX}"})


def test_no_dynamodb_grant_outside_the_named_tables(synth):
    env, statements = synth
    named = _referenced(env)
    _snapshot_table = env.get('VEHICLE_SNAPSHOT_TABLE_NAME', '')
    _snapshot_arn = f"{_TABLE_ARN}{_snapshot_table}" if _snapshot_table else None
    for s in _dynamo_statements(statements):
        assert s.get("Effect") == "Allow"
        for r in (_resolve(x) for x in _as_list(s["Resource"])):
            assert r.startswith(_TABLE_ARN), (s.get("Sid"), r)
            table = r[len(_TABLE_ARN):].split("/index/")[0]
            assert "*" not in table, f"{s.get('Sid')}: wildcard table {r}"
            if s.get("Sid") == "VehicleCampaignStatusQuery":
                # W10 fix: Query-only on status table + campaignId-index. Source
                # reference pending (T3.4 handler work); pinned in
                # test_campaign_status_grants.py::TestMainApiGrant.
                assert set(_as_list(s["Action"])) == {"dynamodb:Query"}, s
                assert not r.endswith("/index/*"), r
                continue
            assert table in named, f"{s.get('Sid')}: {r} names a table main_api never uses"
            if s.get("Sid") == "MainApiDriversBatchGet":
                # Checked exactly in test_batch_get_only_on_the_drivers_table.
                continue
            if s.get("Sid") == "VehicleSnapshotRead":
                # C1: exactly GetItem + BatchGetItem on the snapshot table ARN only.
                # Any widening (extra actions, wildcard resource, index ARN) is caught here.
                assert set(_as_list(s["Action"])) == {"dynamodb:GetItem", "dynamodb:BatchGetItem"}, (
                    f"VehicleSnapshotRead must have exactly GetItem+BatchGetItem, got {_as_list(s['Action'])}"
                )
                assert not r.endswith("/index/*"), (
                    f"VehicleSnapshotRead must not include an index ARN: {r}"
                )
                if _snapshot_arn:
                    assert r == _snapshot_arn, (
                        f"VehicleSnapshotRead resource must be exactly {_snapshot_arn!r}, got {r!r}"
                    )
                continue
            if s.get("Sid") == "MainApiEventCatalogRead":
                # Read-only on the event catalog: exactly Scan (what index.py and dtc_text.py
                # call), on exactly the table (it has no index). Writes are checked per role in
                # test_event_catalog_write_grants.py.
                assert set(_as_list(s["Action"])) == {"dynamodb:Scan"}, s
                assert r == f"{_TABLE_ARN}cms-{_STAGE}-event-catalog", r
                continue
            if s.get("Sid") not in ("MainApiTables", "CriticalEventsRead", "CriticalEventRulesRead"):
                # Outside MainApiTables and the two critical-events bespoke statements,
                # writes and scans stay off; index access is by name.
                # CriticalEventsRead (Query+GetItem) and CriticalEventRulesRead (Scan)
                # are checked exactly in test_ui_stack_critical_events_grant.py.
                assert not set(_as_list(s["Action"])) - {"dynamodb:GetItem", "dynamodb:Query"}, s
                assert not r.endswith("/index/*"), r


def test_batch_get_only_on_the_drivers_table(synth):
    """issue 2026-10-05-trip-driver-names-batchget-denied: vehicle trip lists read the
    page's driver names with BatchGetItem. Exactly that action, on exactly the drivers
    table (not its indexes, not another table), and nowhere else on the role.
    VehicleSnapshotRead is a named exception: it also has BatchGetItem, on the snapshot
    table only, checked exactly in test_no_dynamodb_grant_outside_the_named_tables.
    """
    env, statements = synth
    stmt = _by_sid(statements, "MainApiDriversBatchGet")
    assert stmt.get("Effect") == "Allow"
    assert set(_as_list(stmt["Action"])) == {"dynamodb:BatchGetItem"}
    assert [_resolve(r) for r in _as_list(stmt["Resource"])] == [f"{_TABLE_ARN}{env['DRIVERS_TABLE_NAME']}"]
    assert stmt["_policy"].startswith("managed:")
    others = [s.get("Sid") for s in _dynamo_statements(statements)
              if "dynamodb:BatchGetItem" in _as_list(s["Action"])
              and s.get("Sid") not in ("MainApiDriversBatchGet", "VehicleSnapshotRead")]
    assert others == [], others


def test_policies_fit_iams_size_limits(template, synth):
    """C1 (review cycle 2): the grant must not push the role past IAM's limits."""
    _, statements = synth
    fn = [r["Properties"] for r in template["Resources"].values()
          if r.get("Type") == "AWS::Lambda::Function"
          and "FLEET_ENROLLMENT_TABLE_NAME" in ((r["Properties"].get("Environment") or {}).get("Variables") or {})][0]
    role = template["Resources"][fn["Role"]["Fn::GetAtt"][0]]["Properties"]
    role_id = fn["Role"]["Fn::GetAtt"][0]
    inline = sum(_size(p["PolicyDocument"]) for p in role.get("Policies") or [])
    inline += sum(_size(r["Properties"]["PolicyDocument"]) for r in template["Resources"].values()
                  if r.get("Type") == "AWS::IAM::Policy" and {"Ref": role_id} in r["Properties"].get("Roles", []))
    assert inline + _HAND_ATTACHED_INLINE <= _INLINE_LIMIT - _MARGIN, inline
    managed = [r["Properties"]["PolicyDocument"] for rid, r in template["Resources"].items()
               if r.get("Type") == "AWS::IAM::ManagedPolicy"
               and {"Ref": rid} in (role.get("ManagedPolicyArns") or [])]
    assert managed, "MainApiTablePolicy is not attached to the main_api role"
    for doc in managed:
        assert _size(doc) <= _MANAGED_LIMIT - _MARGIN, _size(doc)
    # The table grant lives in the managed policy, not inline.
    assert {s["_policy"].split(":")[0] for s in statements
            if s.get("Sid") in ("MainApiTables", "MainApiAvxTablesRead")} == {"managed"}
