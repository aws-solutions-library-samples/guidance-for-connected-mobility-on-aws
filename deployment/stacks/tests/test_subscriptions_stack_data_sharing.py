# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Data-sharing additions: four new tables + admin_grants Lambda + IAM.

Spec `2026-11-09-cs-data-products`, D13, D14.

## What this file asserts

### Tables (four new tables — D13)
For each table: partition key, sort key (where applicable), GSI (where
applicable), TTL attribute (delivery-stats only), DeletionPolicy=Retain,
PointInTimeRecoveryEnabled=True.

### Routes
GET /admin/grants, POST /admin/grants, POST /admin/grants/revoke — all
behind the Cognito authorizer, all served by the admin_grants Lambda.

### IAM — exact-set assertions per the testing rule
Every DynamoDB statement is pinned to its exact action set AND its exact
resource set: no `*`, no wildcard table names.  This mirrors the discipline
in `test_subscriptions_stack_admin_list_grant.py` and
`test_subscriptions_stack_readiness_scan_grants.py`.

admin_grants role:
  - grants table: Query (base + product-index GSI), BatchGetItem,
    TransactWriteItems, PutItem (UpdateItem + ConditionCheckItem removed:
    revoke uses conditional Put, no code calls ConditionCheck)
  - vehicles table: Scan + BatchGetItem; Query (base + vin-index)
  - consent table: BatchGetItem
  - fleets table: Scan
  - subscription plane table: Scan
  - subscriber-profiles table: BatchGetItem

records role additions:
  - grants table: BatchGetItem (NO PutItem/UpdateItem/DeleteItem)
  - consent table: BatchGetItem (NO PutItem/UpdateItem/DeleteItem)
  - vehicles table: BatchGetItem added
  - delivery-stats table: UpdateItem
  - safety-events table + GSI: Query
  - NO write on grants, consent, or profiles

crud role addition:
  - subscriber-profiles table: GetItem

admin_provision_subscriber role addition:
  - subscriber-profiles table: PutItem

## Mutation testing (testing.md § "at the green boundary")

After the tests passed, each mutation below was applied; the named assertion
failed, confirming the test guards the property and not just its presence:

1. Widen grants resources to "*" on admin_grants role
   → test_admin_grants_no_wildcard_resource FAIL

2. Add "dynamodb:PutItem" on grants table to records role
   → test_records_role_no_write_on_grants_consent_profiles FAIL

3. Remove RemovalPolicy.RETAIN from consent table (policy becomes DESTROY)
   → test_consent_table_deletion_policy_is_retain FAIL

4. Remove time_to_live_attribute from delivery-stats table
   → test_delivery_stats_table_has_ttl_attribute FAIL

C2 mutant (review cycle 1): add PutItem + DeleteItem on delivery-stats to
records role → test_records_role_new_tables_exact_actions FAIL (stats_actions
becomes {PutItem, DeleteItem, UpdateItem} ≠ {UpdateItem}).

Env back-into-_common_env mutant: restore any of the four new table names to
_common_env → test_other_subscription_lambdas_have_no_new_vars FAIL.

UpdateItem back on admin_grants: re-add dynamodb:UpdateItem to grants table
statement → test_admin_grants_dynamodb_action_set_is_exact FAIL.

Run with (from deployment/):
    .venv/bin/python -m pytest stacks/tests/test_subscriptions_stack_data_sharing.py -v
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

# ---------------------------------------------------------------------------
# sys.path — same pattern as other subscriptions stack tests
# ---------------------------------------------------------------------------
_HERE = Path(__file__).resolve().parent
_STACKS = _HERE.parent
_DEPLOYMENT = _STACKS.parent
for _dir in (str(_DEPLOYMENT), str(_STACKS)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"   # AWS-documentation placeholder — never a real account
_REGION = "us-west-2"
_STACK = f"cms-{_STAGE}-subscriptions"

# ---------------------------------------------------------------------------
# Lambda function names under test
# ---------------------------------------------------------------------------
_ADMIN_GRANTS_FN = f"cms-{_STAGE}-subscriptions-admin-grants"
_RECORDS_FN = f"cms-{_STAGE}-subscriptions-records"
_CRUD_CREATE_FN = f"cms-{_STAGE}-subscriptions-crud-create"
_ADMIN_PROVISION_FN = f"cms-{_STAGE}-subscriptions-admin-provision-subscriber"

# ---------------------------------------------------------------------------
# External table ARNs (restated independently of the implementation).
# These tables are owned by storage_stack and referenced here by plain string
# ARNs (CDK resolves account/region tokens to literals when env is concrete).
# ---------------------------------------------------------------------------
_VEHICLES_ARN = (
    f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table"
    f"/cms-{_STAGE}-storage-vehicles"
)
_VEHICLES_VIN_INDEX_ARN = _VEHICLES_ARN + "/index/vin-index"
_FLEETS_ARN = (
    f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table"
    f"/cms-{_STAGE}-storage-fleets"
)
_SAFETY_EVENTS_ARN = (
    f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table"
    f"/cms-{_STAGE}-storage-safety-events"
)
_SAFETY_EVENTS_GSI_ARN = _SAFETY_EVENTS_ARN + "/index/vehicleId-timestamp-index"


# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def template() -> dict:
    from aws_cdk import App, Environment
    from stacks.subscriptions_stack import SubscriptionsStack  # noqa: PLC0415

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    app = App(context={})
    SubscriptionsStack(
        app,
        _STACK,
        stage=_STAGE,
        env=Environment(account=_ACCOUNT, region=_REGION),
    )
    raw = app.synth().get_stack_by_name(_STACK).template
    return json.loads(json.dumps(raw))


# ---------------------------------------------------------------------------
# Template helpers
# ---------------------------------------------------------------------------

def _of_type(template: dict, cfn_type: str) -> dict:
    return {k: v for k, v in template["Resources"].items() if v["Type"] == cfn_type}


def _as_list(node: Any) -> list:
    return node if isinstance(node, list) else [node]


def _resolve(node: Any, template: dict) -> Any:
    """Recursively resolve CDK intrinsics to plain strings where possible.

    Handles Fn::Join, Ref (AWS::Partition / AWS::Region / AWS::AccountId),
    and Fn::GetAtt on DynamoDB tables within the same stack.  Unknown
    intrinsics are returned unchanged (the result is still a dict, which
    causes the caller to treat the resource as unresolvable rather than
    silently wrong).
    """
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return [_resolve(item, template) for item in node]
    if not isinstance(node, dict):
        return node

    # Ref
    if set(node) == {"Ref"}:
        ref = node["Ref"]
        if ref == "AWS::Partition":
            return "aws"
        if ref == "AWS::Region":
            return _REGION
        if ref == "AWS::AccountId":
            return _ACCOUNT
        # A platform contract key read through an AWS::SSM::Parameter::Value<String>
        # template parameter (spec 2026-12-17-platform-core-modules, Design § 1):
        # resolve to the "ssm:<key>" sentinel, same idea as "import:<export>" below.
        param = template.get("Parameters", {}).get(ref) if isinstance(ref, str) else None
        if (param and param.get("Type") == "AWS::SSM::Parameter::Value<String>"
                and isinstance(param.get("Default"), str)):
            return f"ssm:{param['Default']}"
        return node

    # Fn::GetAtt — resolve DynamoDB table ARNs from the same stack
    if "Fn::GetAtt" in node:
        logical_id, attr = node["Fn::GetAtt"]
        if attr == "Arn":
            resource = template["Resources"].get(logical_id, {})
            if resource.get("Type") == "AWS::DynamoDB::Table":
                table_name = resource["Properties"].get("TableName", "")
                if isinstance(table_name, str):
                    return (
                        f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}"
                        f":table/{table_name}"
                    )
        return node

    # Fn::ImportValue — cross-stack export reference; not resolvable from this
    # template alone.  Return a recognisable sentinel so that
    # (a) unexpected imports appear in the statement's resource set rather than
    #     being dropped silently (the previous behaviour that let C11 and C12
    #     survive), and
    # (b) expected imports can be listed in the expected set via their resolved
    #     form "import:<export-name>".
    if "Fn::ImportValue" in node:
        export_name = node["Fn::ImportValue"]
        if isinstance(export_name, str):
            return f"import:{export_name}"
        return node

    # Fn::Select over Fn::Split of a resolvable string: render as a sentinel
    # "select(<i>,split('<sep>',<value>))" so an expected set can name it exactly
    # (the pool ARN rebuilt by _platform_keys.user_pool_arn_for).
    if set(node) == {"Fn::Select"}:
        index, source = node["Fn::Select"]
        if isinstance(source, dict) and set(source) == {"Fn::Split"}:
            sep, value = source["Fn::Split"]
            inner = _resolve(value, template)
            if isinstance(inner, str):
                return f"select({index},split({sep!r},{inner}))"
        return node

    # Fn::Join
    if "Fn::Join" in node:
        sep, parts = node["Fn::Join"]
        resolved = [_resolve(p, template) for p in parts]
        if all(isinstance(p, str) for p in resolved):
            return sep.join(resolved)
        return node

    return node


def _resource_strings(stmt: dict, template: dict) -> list[str]:
    """Return all fully-resolved resource strings from a policy statement."""
    raw = stmt.get("Resource", [])
    items = raw if isinstance(raw, list) else [raw]
    result: list[str] = []
    for item in items:
        resolved = _resolve(item, template)
        if isinstance(resolved, str):
            result.append(resolved)
    return result


def _fn_id(template: dict, name: str) -> str:
    ids = [
        k for k, v in _of_type(template, "AWS::Lambda::Function").items()
        if v["Properties"].get("FunctionName") == name
    ]
    assert len(ids) == 1, f"expected one Lambda named {name!r}, found {ids}"
    return ids[0]


def _role_id(template: dict, fn_name: str) -> str:
    role = template["Resources"][_fn_id(template, fn_name)]["Properties"]["Role"]
    assert "Fn::GetAtt" in role, role
    return role["Fn::GetAtt"][0]


def _statements(template: dict, role_id: str) -> list[dict]:
    out: list[dict] = []
    for pol in _of_type(template, "AWS::IAM::Policy").values():
        if role_id in json.dumps(pol["Properties"].get("Roles", [])):
            out.extend(pol["Properties"]["PolicyDocument"]["Statement"])
    return out


def _all_statements(template: dict, role_id: str) -> list[dict]:
    """Every statement that grants the role anything, by any route (review c4 W2).

    Folds in the role's inline ``Policies`` and every ``AWS::IAM::Policy`` or
    ``AWS::IAM::ManagedPolicy`` that names the role, and fails if the role carries
    ``ManagedPolicyArns`` (their statements aren't in the template, so an exact set
    can't be checked).
    """
    props = template["Resources"][role_id].get("Properties", {})
    assert not props.get("ManagedPolicyArns"), (
        f"{role_id} has ManagedPolicyArns {props.get('ManagedPolicyArns')!r}; "
        "an exact-set test can't see their statements"
    )
    out: list[dict] = []
    for pol in props.get("Policies") or []:
        out.extend(pol["PolicyDocument"]["Statement"])
    for typ in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
        for pol in _of_type(template, typ).values():
            if role_id in json.dumps(pol["Properties"].get("Roles", [])):
                out.extend(pol["Properties"]["PolicyDocument"]["Statement"])
    return out


def _ddb_statements(template: dict, fn_name: str) -> list[dict]:
    """All DynamoDB-prefixed statements on the Lambda's role."""
    return [
        s for s in _statements(template, _role_id(template, fn_name))
        if any(
            str(a).startswith("dynamodb:")
            for a in _as_list(s.get("Action", []))
        )
    ]


def _actions_for_resource(
    stmts: list[dict], template: dict, resource_arn: str
) -> set[str]:
    """Collect DynamoDB actions from statements whose resolved resources include `resource_arn`."""
    actions: set[str] = set()
    for s in stmts:
        if resource_arn in _resource_strings(s, template):
            for a in _as_list(s.get("Action", [])):
                actions.add(str(a))
    return actions


def _table_resource(template: dict, name_fragment: str) -> dict:
    """Return the CloudFormation resource for the table whose name contains the fragment."""
    matches = {
        k: v for k, v in _of_type(template, "AWS::DynamoDB::Table").items()
        if name_fragment in json.dumps(v["Properties"].get("TableName", ""))
    }
    assert len(matches) == 1, (
        f"expected exactly one table matching {name_fragment!r}, found {sorted(matches)}"
    )
    return next(iter(matches.values()))


# ===========================================================================
# ── 1. Table: data-grants ──────────────────────────────────────────────────
# ===========================================================================

def test_data_grants_table_partition_key(template: dict) -> None:
    resource = _table_resource(template, "storage-data-grants")
    ks = resource["Properties"]["KeySchema"]
    pk = next((k for k in ks if k["KeyType"] == "HASH"), None)
    assert pk is not None and pk["AttributeName"] == "grant_key", (
        f"data-grants PK should be grant_key (HASH), got {ks}"
    )


def test_data_grants_table_sort_key(template: dict) -> None:
    resource = _table_resource(template, "storage-data-grants")
    ks = resource["Properties"]["KeySchema"]
    sk = next((k for k in ks if k["KeyType"] == "RANGE"), None)
    assert sk is not None and sk["AttributeName"] == "product_id", (
        f"data-grants SK should be product_id (RANGE), got {ks}"
    )


def test_data_grants_table_gsi_product_index(template: dict) -> None:
    resource = _table_resource(template, "storage-data-grants")
    gsis = resource["Properties"].get("GlobalSecondaryIndexes", [])
    names = [g["IndexName"] for g in gsis]
    assert "product-index" in names, (
        f"data-grants table is missing GSI product-index; found {names}"
    )
    gsi = next(g for g in gsis if g["IndexName"] == "product-index")
    hash_key = next(
        (k["AttributeName"] for k in gsi["KeySchema"] if k["KeyType"] == "HASH"), None
    )
    range_key = next(
        (k["AttributeName"] for k in gsi["KeySchema"] if k["KeyType"] == "RANGE"), None
    )
    assert hash_key == "product_id", (
        f"product-index HASH key should be product_id, got {hash_key}"
    )
    assert range_key == "grant_key", (
        f"product-index RANGE key should be grant_key, got {range_key}"
    )


def test_data_grants_table_deletion_policy_is_retain(template: dict) -> None:
    """Mutation guard: dropping RETAIN on a named table deletes all grant history."""
    resource = _table_resource(template, "storage-data-grants")
    assert resource.get("DeletionPolicy") == "Retain", (
        f"data-grants table DeletionPolicy should be Retain, got "
        f"{resource.get('DeletionPolicy')!r}"
    )


def test_data_grants_table_pitr_enabled(template: dict) -> None:
    resource = _table_resource(template, "storage-data-grants")
    pitr = resource["Properties"].get("PointInTimeRecoverySpecification", {})
    assert pitr.get("PointInTimeRecoveryEnabled") is True, (
        f"data-grants PITR not enabled: {pitr!r}"
    )


def test_data_grants_table_no_ttl(template: dict) -> None:
    """data-grants rows must not auto-expire; TTL would silently delete grants."""
    resource = _table_resource(template, "storage-data-grants")
    ttl = resource["Properties"].get("TimeToLiveSpecification")
    assert ttl is None or not ttl.get("Enabled"), (
        "data-grants table has TTL enabled — grants would expire unexpectedly"
    )


# ===========================================================================
# ── 2. Table: consent ──────────────────────────────────────────────────────
# ===========================================================================

def test_consent_table_partition_key(template: dict) -> None:
    resource = _table_resource(template, "storage-consent")
    ks = resource["Properties"]["KeySchema"]
    pk = next((k for k in ks if k["KeyType"] == "HASH"), None)
    assert pk is not None and pk["AttributeName"] == "pk", (
        f"consent PK should be pk (HASH), got {ks}"
    )


def test_consent_table_sort_key(template: dict) -> None:
    resource = _table_resource(template, "storage-consent")
    ks = resource["Properties"]["KeySchema"]
    sk = next((k for k in ks if k["KeyType"] == "RANGE"), None)
    assert sk is not None and sk["AttributeName"] == "sk", (
        f"consent SK should be sk (RANGE), got {ks}"
    )


def test_consent_table_no_gsi(template: dict) -> None:
    """Mutation guard: purpose-index GSI was dropped (review cycle 1 suggestion;
    no code queries it — decisions.md item 8).  Re-adding a GSI must fail here.
    """
    resource = _table_resource(template, "storage-consent")
    gsis = resource["Properties"].get("GlobalSecondaryIndexes", [])
    assert not gsis, (
        f"consent table should have no GSIs; found {[g['IndexName'] for g in gsis]}. "
        "purpose-index was dropped: no handler queries it."
    )


def test_consent_table_deletion_policy_is_retain(template: dict) -> None:
    """Mutation guard: dropping RETAIN means consent records are deleted on stack destroy.
    Consent is a legal record.
    """
    resource = _table_resource(template, "storage-consent")
    assert resource.get("DeletionPolicy") == "Retain", (
        f"consent table DeletionPolicy should be Retain, got "
        f"{resource.get('DeletionPolicy')!r}"
    )


def test_consent_table_pitr_enabled(template: dict) -> None:
    resource = _table_resource(template, "storage-consent")
    pitr = resource["Properties"].get("PointInTimeRecoverySpecification", {})
    assert pitr.get("PointInTimeRecoveryEnabled") is True, (
        f"consent PITR not enabled: {pitr!r}"
    )


# ===========================================================================
# ── 3. Table: delivery-stats ───────────────────────────────────────────────
# ===========================================================================

def test_delivery_stats_table_partition_key(template: dict) -> None:
    resource = _table_resource(template, "storage-delivery-stats")
    ks = resource["Properties"]["KeySchema"]
    pk = next((k for k in ks if k["KeyType"] == "HASH"), None)
    assert pk is not None and pk["AttributeName"] == "subscription_id", (
        f"delivery-stats PK should be subscription_id, got {ks}"
    )


def test_delivery_stats_table_sort_key(template: dict) -> None:
    resource = _table_resource(template, "storage-delivery-stats")
    ks = resource["Properties"]["KeySchema"]
    sk = next((k for k in ks if k["KeyType"] == "RANGE"), None)
    assert sk is not None and sk["AttributeName"] == "sk", (
        f"delivery-stats SK should be sk, got {ks}"
    )


def test_delivery_stats_table_has_ttl_attribute(template: dict) -> None:
    """Mutation guard: removing TTL means stats rows accumulate forever.
    STATS_TTL_DAYS=35 requires this attribute.
    """
    resource = _table_resource(template, "storage-delivery-stats")
    ttl = resource["Properties"].get("TimeToLiveSpecification")
    assert ttl is not None and ttl.get("Enabled") is True, (
        f"delivery-stats table TTL not enabled: {ttl!r}. "
        "Stats rows must expire after 35 days (STATS_TTL_DAYS)."
    )
    assert ttl.get("AttributeName") == "expires_at", (
        f"TTL attribute should be 'expires_at', got {ttl.get('AttributeName')!r}"
    )


def test_delivery_stats_table_deletion_policy_is_retain(template: dict) -> None:
    resource = _table_resource(template, "storage-delivery-stats")
    assert resource.get("DeletionPolicy") == "Retain", (
        f"delivery-stats DeletionPolicy should be Retain, got "
        f"{resource.get('DeletionPolicy')!r}"
    )


def test_delivery_stats_table_pitr_enabled(template: dict) -> None:
    resource = _table_resource(template, "storage-delivery-stats")
    pitr = resource["Properties"].get("PointInTimeRecoverySpecification", {})
    assert pitr.get("PointInTimeRecoveryEnabled") is True, (
        f"delivery-stats PITR not enabled: {pitr!r}"
    )


# ===========================================================================
# ── 4. Table: subscriber-profiles ─────────────────────────────────────────
# ===========================================================================

def test_subscriber_profiles_table_partition_key(template: dict) -> None:
    resource = _table_resource(template, "storage-subscriber-profiles")
    ks = resource["Properties"]["KeySchema"]
    pk = next((k for k in ks if k["KeyType"] == "HASH"), None)
    assert pk is not None and pk["AttributeName"] == "subscriber_id", (
        f"subscriber-profiles PK should be subscriber_id, got {ks}"
    )


def test_subscriber_profiles_table_no_sort_key(template: dict) -> None:
    resource = _table_resource(template, "storage-subscriber-profiles")
    ks = resource["Properties"]["KeySchema"]
    sk = next((k for k in ks if k["KeyType"] == "RANGE"), None)
    assert sk is None, (
        f"subscriber-profiles should have no sort key, found {sk!r}"
    )


def test_subscriber_profiles_table_deletion_policy_is_retain(template: dict) -> None:
    resource = _table_resource(template, "storage-subscriber-profiles")
    assert resource.get("DeletionPolicy") == "Retain", (
        f"subscriber-profiles DeletionPolicy should be Retain, got "
        f"{resource.get('DeletionPolicy')!r}"
    )


def test_subscriber_profiles_table_pitr_enabled(template: dict) -> None:
    resource = _table_resource(template, "storage-subscriber-profiles")
    pitr = resource["Properties"].get("PointInTimeRecoverySpecification", {})
    assert pitr.get("PointInTimeRecoveryEnabled") is True, (
        f"subscriber-profiles PITR not enabled: {pitr!r}"
    )


# ===========================================================================
# ── 5. Routes: GET/POST /admin/grants, POST /admin/grants/revoke ───────────
# ===========================================================================

def _grants_routes(template: dict) -> list[tuple[str, str, str]]:
    """Return (http_method, path, auth_type) for all admin_grants methods."""
    fn_id = _fn_id(template, _ADMIN_GRANTS_FN)
    res_props = {k: v["Properties"] for k, v in _of_type(
        template, "AWS::ApiGateway::Resource"
    ).items()}

    def _path_of(rid: str) -> str:
        parts: list[str] = []
        while rid in res_props:
            parts.append(res_props[rid]["PathPart"])
            parent = res_props[rid]["ParentId"]
            rid = parent.get("Ref") if isinstance(parent, dict) else parent
        return "/" + "/".join(reversed(parts))

    found: list[tuple[str, str, str]] = []
    for m in _of_type(template, "AWS::ApiGateway::Method").values():
        p = m["Properties"]
        if fn_id not in json.dumps(p.get("Integration", {})):
            continue
        rid_node = p["ResourceId"]
        rid = rid_node.get("Ref") if isinstance(rid_node, dict) else rid_node
        found.append((
            p["HttpMethod"],
            _path_of(rid),
            p.get("AuthorizationType", ""),
        ))
    return found


def test_route_get_admin_grants_exists(template: dict) -> None:
    routes = _grants_routes(template)
    assert ("GET", "/admin/grants", "COGNITO_USER_POOLS") in routes, (
        f"GET /admin/grants with COGNITO_USER_POOLS not found; routes={routes}"
    )


def test_route_post_admin_grants_exists(template: dict) -> None:
    routes = _grants_routes(template)
    assert ("POST", "/admin/grants", "COGNITO_USER_POOLS") in routes, (
        f"POST /admin/grants with COGNITO_USER_POOLS not found; routes={routes}"
    )


def test_route_post_admin_grants_revoke_exists(template: dict) -> None:
    routes = _grants_routes(template)
    assert ("POST", "/admin/grants/revoke", "COGNITO_USER_POOLS") in routes, (
        f"POST /admin/grants/revoke with COGNITO_USER_POOLS not found; routes={routes}"
    )


def test_admin_grants_routes_are_exactly_three(template: dict) -> None:
    routes = _grants_routes(template)
    assert len(routes) == 3, (
        f"expected exactly 3 routes for admin_grants Lambda, got {len(routes)}: {routes}"
    )


# ===========================================================================
# ── 6. IAM: admin_grants role ─────────────────────────────────────────────
# ===========================================================================

def _admin_grants_ddb_stmts(template: dict) -> list[dict]:
    return _ddb_statements(template, _ADMIN_GRANTS_FN)


def test_admin_grants_no_wildcard_resource(template: dict) -> None:
    """Mutation guard: widening any resource to * must fail this test."""
    stmts = _admin_grants_ddb_stmts(template)
    for s in stmts:
        for r in _resource_strings(s, template):
            assert r != "*", (
                f"admin_grants role has wildcard resource '*' — every table in the account"
            )
            assert "*" not in r, (
                f"admin_grants role has wildcard in resource {r!r}"
            )
    # Also check raw resource nodes for bare * that might not resolve
    for s in stmts:
        raw = s.get("Resource", [])
        raw_list = raw if isinstance(raw, list) else [raw]
        for r in raw_list:
            if isinstance(r, str):
                assert r != "*", "bare wildcard resource on admin_grants role"


def test_admin_grants_dynamodb_action_set_is_exact(template: dict) -> None:
    """Full DynamoDB action set: exact set, no extra, no missing.

    Mutation guard: adding or removing any action must fail this test.
    UpdateItem and ConditionCheckItem are excluded: revoke uses a conditional
    Put, and no code path calls ConditionCheck (review cycle 1 warning).
    """
    stmts = _admin_grants_ddb_stmts(template)
    all_actions: set[str] = set()
    for s in stmts:
        for a in _as_list(s.get("Action", [])):
            all_actions.add(str(a))
    _EXPECTED = {
        "dynamodb:Query",
        "dynamodb:BatchGetItem",
        "dynamodb:Scan",
        "dynamodb:TransactWriteItems",
        "dynamodb:PutItem",
    }
    assert all_actions == _EXPECTED, (
        f"admin_grants role DynamoDB action set is {sorted(all_actions)}; "
        f"expected {sorted(_EXPECTED)}.\n"
        f"  missing: {sorted(_EXPECTED - all_actions)}\n"
        f"  unexpected: {sorted(all_actions - _EXPECTED)}"
    )


def test_admin_grants_grants_table_write_and_read_actions(template: dict) -> None:
    """grants table (base ARN): BatchGetItem, TransactWriteItems, PutItem.
    Exact set for the base table ARN.  UpdateItem and ConditionCheckItem are
    absent: revoke uses conditional Put only, no ConditionCheck call exists
    (review cycle 1 warning; decisions.md item 8).
    """
    stmts = _admin_grants_ddb_stmts(template)
    # The grants table base ARN is resolved from Fn::GetAtt by _resource_strings.
    grants_fragment = "storage-data-grants"
    # Find the grants table logical ID and its resolved ARN
    grants_table_arn = None
    for v in _of_type(template, "AWS::DynamoDB::Table").values():
        if grants_fragment in json.dumps(v["Properties"].get("TableName", "")):
            table_name = v["Properties"]["TableName"]
            grants_table_arn = (
                f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{table_name}"
            )
            break
    assert grants_table_arn, f"Could not find grants table ARN"

    actions = _actions_for_resource(stmts, template, grants_table_arn)
    _EXPECTED_ON_BASE = {
        "dynamodb:Query",           # for list_grants GSI (base ARN required by DDB IAM)
        "dynamodb:BatchGetItem",
        "dynamodb:TransactWriteItems",
        "dynamodb:PutItem",
    }
    assert actions == _EXPECTED_ON_BASE, (
        f"admin_grants role on grants table base ARN: {sorted(actions)}; "
        f"expected {sorted(_EXPECTED_ON_BASE)}"
    )


def test_admin_grants_grants_gsi_in_query_resources(template: dict) -> None:
    """product-index GSI ARN must appear in a Query statement's resources."""
    stmts = _admin_grants_ddb_stmts(template)
    grants_fragment = "storage-data-grants"

    # Find grants table base ARN
    grants_table_arn = None
    for v in _of_type(template, "AWS::DynamoDB::Table").values():
        if grants_fragment in json.dumps(v["Properties"].get("TableName", "")):
            table_name = v["Properties"]["TableName"]
            grants_table_arn = (
                f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{table_name}"
            )
            break
    assert grants_table_arn
    grants_gsi_arn = grants_table_arn + "/index/product-index"

    found = any(
        "dynamodb:Query" in _as_list(s.get("Action", []))
        and grants_gsi_arn in _resource_strings(s, template)
        for s in stmts
    )
    assert found, (
        "admin_grants role missing Query on data-grants product-index GSI — "
        "list_grants will AccessDeny."
    )


def test_admin_grants_vehicles_scan_and_batchget(template: dict) -> None:
    """Vehicles table: Scan (fleet members) + BatchGetItem (vehicle facts)."""
    stmts = _admin_grants_ddb_stmts(template)
    actions = _actions_for_resource(stmts, template, _VEHICLES_ARN)
    assert "dynamodb:Scan" in actions, (
        "admin_grants role missing Scan on vehicles table — "
        "_scan_fleet_members will AccessDeny."
    )
    assert "dynamodb:BatchGetItem" in actions, (
        "admin_grants role missing BatchGetItem on vehicles table — "
        "gate._batch_get_vehicles will AccessDeny."
    )


def test_admin_grants_vehicles_vin_index_query(template: dict) -> None:
    """vin-index GSI ARN must appear in a Query statement."""
    stmts = _admin_grants_ddb_stmts(template)
    found = any(
        "dynamodb:Query" in _as_list(s.get("Action", []))
        and _VEHICLES_VIN_INDEX_ARN in _resource_strings(s, template)
        for s in stmts
    )
    assert found, (
        "admin_grants role missing Query on vehicles vin-index GSI — "
        "_resolve_vins_to_vehicle_ids will AccessDeny."
    )


def test_admin_grants_consent_table_batchgetitem(template: dict) -> None:
    """consent table: BatchGetItem for load_registry + load_consents."""
    stmts = _admin_grants_ddb_stmts(template)
    consent_fragment = "storage-consent"
    consent_table_arn = None
    for v in _of_type(template, "AWS::DynamoDB::Table").values():
        tn = json.dumps(v["Properties"].get("TableName", ""))
        if consent_fragment in tn and "delivery" not in tn:
            table_name = v["Properties"]["TableName"]
            consent_table_arn = (
                f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{table_name}"
            )
            break
    assert consent_table_arn, "Could not find consent table"

    actions = _actions_for_resource(stmts, template, consent_table_arn)
    assert "dynamodb:BatchGetItem" in actions, (
        "admin_grants role missing BatchGetItem on consent table"
    )
    _WRITE = {"dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem",
              "dynamodb:TransactWriteItems"}
    unexpected = actions & _WRITE
    assert not unexpected, (
        f"admin_grants role has write action(s) on consent table: {sorted(unexpected)}"
    )


def test_admin_grants_fleets_table_scan(template: dict) -> None:
    """fleets table (external): Scan only."""
    stmts = _admin_grants_ddb_stmts(template)
    actions = _actions_for_resource(stmts, template, _FLEETS_ARN)
    assert "dynamodb:Scan" in actions, (
        "admin_grants role missing Scan on fleets table — "
        "_load_all_fleets will AccessDeny."
    )
    _WRITE = {"dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"}
    unexpected = actions & _WRITE
    assert not unexpected, (
        f"admin_grants role has write action(s) on fleets table: {sorted(unexpected)}"
    )


def test_admin_grants_subscription_table_scan(template: dict) -> None:
    """Subscription plane table: Scan only for held_by computation."""
    stmts = _admin_grants_ddb_stmts(template)
    subs_fragment = "storage-subscriptions"
    subs_table_arn = None
    for v in _of_type(template, "AWS::DynamoDB::Table").values():
        if subs_fragment in json.dumps(v["Properties"].get("TableName", "")):
            table_name = v["Properties"]["TableName"]
            subs_table_arn = (
                f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{table_name}"
            )
            break
    assert subs_table_arn, "Could not find subscription table"

    actions = _actions_for_resource(stmts, template, subs_table_arn)
    assert "dynamodb:Scan" in actions, (
        "admin_grants role missing Scan on subscription table — "
        "_load_subscriptions_for_product will AccessDeny."
    )
    _WRITE = {"dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"}
    unexpected = actions & _WRITE
    assert not unexpected, (
        f"admin_grants role has write action(s) on subscription table: {sorted(unexpected)}"
    )


def test_admin_grants_profiles_table_batchgetitem(template: dict) -> None:
    """subscriber-profiles table: BatchGetItem only (subscriber_label in held_by)."""
    stmts = _admin_grants_ddb_stmts(template)
    profiles_fragment = "storage-subscriber-profiles"
    profiles_table_arn = None
    for v in _of_type(template, "AWS::DynamoDB::Table").values():
        if profiles_fragment in json.dumps(v["Properties"].get("TableName", "")):
            table_name = v["Properties"]["TableName"]
            profiles_table_arn = (
                f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{table_name}"
            )
            break
    assert profiles_table_arn, "Could not find subscriber-profiles table"

    actions = _actions_for_resource(stmts, template, profiles_table_arn)
    assert "dynamodb:BatchGetItem" in actions, (
        "admin_grants role missing BatchGetItem on subscriber-profiles table"
    )
    _WRITE = {"dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem",
              "dynamodb:TransactWriteItems"}
    unexpected = actions & _WRITE
    assert not unexpected, (
        f"admin_grants role has write action(s) on subscriber-profiles table: "
        f"{sorted(unexpected)}"
    )


# ===========================================================================
# ── 7. IAM: records role additions ────────────────────────────────────────
# ===========================================================================

def _records_ddb_stmts(template: dict) -> list[dict]:
    return _ddb_statements(template, _RECORDS_FN)


def _arn_for_table_fragment(template: dict, fragment: str) -> str:
    """Resolve the table ARN for a table whose name contains `fragment`."""
    for v in _of_type(template, "AWS::DynamoDB::Table").values():
        if fragment in json.dumps(v["Properties"].get("TableName", "")):
            name = v["Properties"]["TableName"]
            return f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{name}"
    raise ValueError(f"No table with fragment {fragment!r}")


def test_records_role_grants_table_batchgetitem(template: dict) -> None:
    """records role: BatchGetItem on grants table for load_grants (gate.py)."""
    stmts = _records_ddb_stmts(template)
    grants_arn = _arn_for_table_fragment(template, "storage-data-grants")
    actions = _actions_for_resource(stmts, template, grants_arn)
    assert "dynamodb:BatchGetItem" in actions, (
        "records role missing BatchGetItem on data-grants table — "
        "gate.entitlements_for cannot load grants at pull time."
    )


def test_records_role_consent_table_batchgetitem(template: dict) -> None:
    """records role: BatchGetItem on consent table."""
    stmts = _records_ddb_stmts(template)
    consent_arn = _arn_for_table_fragment(template, "storage-consent-")
    actions = _actions_for_resource(stmts, template, consent_arn)
    assert "dynamodb:BatchGetItem" in actions, (
        "records role missing BatchGetItem on consent table — "
        "gate load_registry / load_consents will AccessDeny."
    )


def test_records_role_vehicles_table_batchgetitem(template: dict) -> None:
    """records role: BatchGetItem on vehicles table (external) for gate."""
    stmts = _records_ddb_stmts(template)
    actions = _actions_for_resource(stmts, template, _VEHICLES_ARN)
    assert "dynamodb:BatchGetItem" in actions, (
        "records role missing BatchGetItem on vehicles table — "
        "gate.load_vehicle_facts will AccessDeny."
    )


def test_records_role_stats_table_updateitem(template: dict) -> None:
    """records role: UpdateItem on delivery-stats table for record_pull (D11)."""
    stmts = _records_ddb_stmts(template)
    stats_arn = _arn_for_table_fragment(template, "storage-delivery-stats")
    actions = _actions_for_resource(stmts, template, stats_arn)
    assert "dynamodb:UpdateItem" in actions, (
        "records role missing UpdateItem on delivery-stats table — "
        "delivery_stats.record_pull will AccessDeny."
    )


def test_records_role_safety_events_query_base_table(template: dict) -> None:
    """records role: Query on safety-events base table ARN (external)."""
    stmts = _records_ddb_stmts(template)
    actions = _actions_for_resource(stmts, template, _SAFETY_EVENTS_ARN)
    assert "dynamodb:Query" in actions, (
        "records role missing Query on safety-events base table ARN — "
        "the safety-events product will AccessDeny."
    )


def test_records_role_safety_events_query_gsi(template: dict) -> None:
    """records role: Query on vehicleId-timestamp-index GSI ARN."""
    stmts = _records_ddb_stmts(template)
    found = any(
        "dynamodb:Query" in _as_list(s.get("Action", []))
        and _SAFETY_EVENTS_GSI_ARN in _resource_strings(s, template)
        for s in stmts
    )
    assert found, (
        "records role missing Query on safety-events vehicleId-timestamp-index GSI — "
        "the safety-events product will AccessDeny."
    )


def test_records_role_no_write_on_grants_consent_profiles(template: dict) -> None:
    """Mutation guard: records Lambda must never write grants, consent or profiles.

    Adding PutItem on grants to records role must fail this test.
    """
    stmts = _records_ddb_stmts(template)
    _WRITE = {
        "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem",
        "dynamodb:TransactWriteItems", "dynamodb:BatchWriteItem",
    }
    _GUARDED_ARNS = {
        _arn_for_table_fragment(template, "storage-data-grants"),
        _arn_for_table_fragment(template, "storage-consent-"),
        _arn_for_table_fragment(template, "storage-subscriber-profiles"),
    }
    for s in stmts:
        actions = set(_as_list(s.get("Action", [])))
        write_hit = actions & _WRITE
        if not write_hit:
            continue
        for arn in _GUARDED_ARNS:
            if arn in _resource_strings(s, template):
                table = arn.split(":table/")[1]
                raise AssertionError(
                    f"records role holds write action(s) {sorted(write_hit)} on "
                    f"{table}. The records Lambda is a read-only delivery path; "
                    "write grants here let a subscriber-facing route mutate "
                    "entitlement data."
                )



# ===========================================================================
# ── 7b. IAM: records role — exact action sets per new table (kills C2) ────
# ===========================================================================

def test_records_role_new_tables_exact_actions(template: dict) -> None:
    """Exact-action-set guard for every data-sharing table in the records role.

    C2 mutant: add PutItem + DeleteItem on delivery-stats to records role.
    With presence-only tests C2 passes; with exact-set tests it fails.

    Mutation guard: changing any action set on any of these four tables must
    fail this assertion.
    """
    stmts = _records_ddb_stmts(template)
    grants_arn = _arn_for_table_fragment(template, "storage-data-grants")
    consent_arn = _arn_for_table_fragment(template, "storage-consent-")
    stats_arn = _arn_for_table_fragment(template, "storage-delivery-stats")

    # grants table: exactly BatchGetItem — no write, no Query
    grants_actions = _actions_for_resource(stmts, template, grants_arn)
    assert grants_actions == {"dynamodb:BatchGetItem"}, (
        f"records role on grants table: {sorted(grants_actions)}; "
        "expected exactly {{dynamodb:BatchGetItem}}. "
        "C2 adds PutItem/DeleteItem here — this test catches that."
    )

    # consent table: exactly BatchGetItem
    consent_actions = _actions_for_resource(stmts, template, consent_arn)
    assert consent_actions == {"dynamodb:BatchGetItem"}, (
        f"records role on consent table: {sorted(consent_actions)}; "
        "expected exactly {{dynamodb:BatchGetItem}}."
    )

    # vehicles table (external): exactly BatchGetItem (gate._batch_get_vehicles)
    vehicles_actions = _actions_for_resource(stmts, template, _VEHICLES_ARN)
    assert vehicles_actions == {"dynamodb:BatchGetItem"}, (
        f"records role on vehicles table: {sorted(vehicles_actions)}; "
        "expected exactly {{dynamodb:BatchGetItem}}."
    )

    # delivery-stats table: exactly UpdateItem (record_pull)
    stats_actions = _actions_for_resource(stmts, template, stats_arn)
    assert stats_actions == {"dynamodb:UpdateItem"}, (
        f"records role on delivery-stats table: {sorted(stats_actions)}; "
        "expected exactly {{dynamodb:UpdateItem}}. "
        "C2 adds PutItem/DeleteItem here — this test catches that."
    )

    # safety-events base table: exactly Query
    se_actions = _actions_for_resource(stmts, template, _SAFETY_EVENTS_ARN)
    assert se_actions == {"dynamodb:Query"}, (
        f"records role on safety-events base table: {sorted(se_actions)}; "
        "expected exactly {{dynamodb:Query}}."
    )


# ===========================================================================
# ── 7b-ii. IAM: records / crud-create / admin_provision exact statement sets
#          (kills C6, C7, and crud-create-PutItem-on-profiles) ─────────────
# ===========================================================================

def _ddb_stmt_set(stmts: list[dict], template: dict) -> set[tuple]:
    """Collect every statement as (frozenset(actions), frozenset(resources)).

    Fails the test if any resource in any statement cannot be resolved to a
    plain string.  Previously the helper dropped unresolvable resources and
    skipped the whole statement when every resource was unresolvable — that is
    the silent pass, not a guard.  Mutants C11 and C12 (DynamoDB statements
    whose resource is an Fn::ImportValue ARN) survived because of this.

    The helper now accepts statements with any action prefix so that C13
    (Action: "*" on a table) is included in the actual set and caught by
    the expected-set comparison.
    """
    import pytest as _pytest  # noqa: PLC0415
    result: set[tuple] = set()
    for s in stmts:
        actions = frozenset(_as_list(s.get("Action", [])))
        raw = s.get("Resource", [])
        items = raw if isinstance(raw, list) else [raw]
        resolved_resources: list[str] = []
        for item in items:
            r = _resolve(item, template)
            if not isinstance(r, str):
                _pytest.fail(
                    f"statement (actions={sorted(actions)}) contains a resource "
                    f"that did not resolve to a plain string: {item!r} → {r!r}. "
                    "Extend _resolve to cover this intrinsic, or list it in the "
                    "expected set via its resolved form."
                )
            resolved_resources.append(r)
        result.add((actions, frozenset(resolved_resources)))
    return result


def test_records_role_ddb_statements_exact_set(template: dict) -> None:
    """Pin the complete statement set (all action prefixes) on the records role.

    Derived from every call in subscription_records/handler.py and the
    _lib modules it imports (gate, grants, consent, delivery_stats,
    catalog, source_dispatch), plus the logs statement added by _role():
      - logs:   CreateLogGroup + CreateLogStream + PutLogEvents
      - handler.py:   GetItem + UpdateItem on subscriptions; UpdateItem on stats;
                      Query on vehicles vin-index; Query on telemetry;
                      Query on maintenance-alerts + GSI; Query on charging-sessions
      - gate.py:      BatchGetItem on vehicles (base table)
      - grants.py:    BatchGetItem on data-grants
      - consent.py:   BatchGetItem on consent
      - delivery_stats.py: UpdateItem on delivery-stats (same as handler)
      - source_dispatch.py: Query on safety-events + GSI

    Mutant C6 (BatchGetItem on subscriber-profiles) adds an extra pair
    → actual != expected → test FAILS.
    Mutant C7 (PutItem on subscriptions) changes the subscription pair's
    action set from {GetItem, UpdateItem} to {GetItem, UpdateItem, PutItem}
    → actual != expected → test FAILS.
    Mutant C11 (PutItem + DeleteItem on an Fn::ImportValue ARN) adds a pair
    with an "import:..." resource → actual != expected → test FAILS.
    Mutant C12 (stats statement gains a second imported resource) changes the
    stats pair's resource set → actual != expected → test FAILS.
    Mutant C13 (Action "*" on stats table) adds ({"*"}, {stats_arn}) pair
    → actual != expected → test FAILS.
    """
    stmts = _all_statements(template, _role_id(template, _RECORDS_FN))
    actual = _ddb_stmt_set(stmts, template)

    # Internal table ARNs (resolved from the stack's own DynamoDB resources).
    subs_arn = _arn_for_table_fragment(template, "storage-subscriptions-")
    grants_arn = _arn_for_table_fragment(template, "storage-data-grants")
    consent_arn = _arn_for_table_fragment(template, "storage-consent-")
    stats_arn = _arn_for_table_fragment(template, "storage-delivery-stats")

    # External table ARNs (not owned by this stack; named by convention).
    telemetry_arn = (
        f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-storage-telemetry"
    )
    ma_arn = (
        f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table"
        f"/cms-{_STAGE}-storage-maintenance-alerts"
    )
    cs_arn = (
        f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table"
        f"/cms-{_STAGE}-storage-charging-sessions"
    )

    expected = {
        # CloudWatch Logs statement added by _role() — one statement covering
        # the records Lambda's log group.
        (frozenset({"logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"}),
         frozenset({
             f"arn:aws:logs:{_REGION}:{_ACCOUNT}:log-group:/aws/lambda/{_RECORDS_FN}",
             f"arn:aws:logs:{_REGION}:{_ACCOUNT}:log-group:/aws/lambda/{_RECORDS_FN}:*",
         })),
        # subscription table: GetItem (fetch the subscription row) + UpdateItem
        # (quota reservation — a single conditional UpdateItem per branch).
        (frozenset({"dynamodb:GetItem", "dynamodb:UpdateItem"}),
         frozenset({subs_arn})),
        # vehicles vin-index: Query for VIN→vehicleId resolution.
        (frozenset({"dynamodb:Query"}),
         frozenset({_VEHICLES_VIN_INDEX_ARN})),
        # telemetry table: Query for the actual delivered records.
        (frozenset({"dynamodb:Query"}),
         frozenset({telemetry_arn})),
        # maintenance-alerts base + GSI: Query for diagnostics product (T4.1).
        # Both ARNs required by DynamoDB IAM when targeting the GSI.
        (frozenset({"dynamodb:Query"}),
         frozenset({ma_arn, ma_arn + "/index/vehicleId-timestamp-index"})),
        # charging-sessions base table: Query for charging product (T4.2d).
        (frozenset({"dynamodb:Query"}),
         frozenset({cs_arn})),
        # data-grants table: BatchGetItem for gate.load_grants (entitlements_for).
        (frozenset({"dynamodb:BatchGetItem"}),
         frozenset({grants_arn})),
        # consent table: BatchGetItem for consent.load_registry + load_consents.
        (frozenset({"dynamodb:BatchGetItem"}),
         frozenset({consent_arn})),
        # vehicles base table: BatchGetItem for gate._batch_get_vehicles
        # (VehicleFacts: vin, vehicleId, fleetId, sold_to projection).
        (frozenset({"dynamodb:BatchGetItem"}),
         frozenset({_VEHICLES_ARN})),
        # delivery-stats table: UpdateItem for delivery_stats.record_pull (D11).
        (frozenset({"dynamodb:UpdateItem"}),
         frozenset({stats_arn})),
        # safety-events base + GSI: Query for safety-events product (D14).
        (frozenset({"dynamodb:Query"}),
         frozenset({_SAFETY_EVENTS_ARN, _SAFETY_EVENTS_GSI_ARN})),
    }

    assert actual == expected, (
        "records role statement set does not match expected.\n"
        "  Extra (in role but not expected):\n"
        + "\n".join(f"    {a!r} on {sorted(r)}" for a, r in sorted(actual - expected))
        + "\n  Missing (expected but not in role):\n"
        + "\n".join(f"    {a!r} on {sorted(r)}" for a, r in sorted(expected - actual))
    )


def test_crud_create_role_ddb_statements_exact_set(template: dict) -> None:
    """Pin the complete statement set (all action prefixes) on the crud-create role.

    The crud role is shared by crud-create, crud-list and crud-detail, so its
    logs statement covers all three Lambda log groups.  DynamoDB statements:
    subscriptions (PutItem + GetItem), the ConsumerIdIndex (Query), and
    subscriber-profiles (GetItem).
    Mutant: crud-create gains PutItem on profiles → profiles pair gains
    PutItem → actual != expected → test FAILS.
    C11/C12 (imported-ARN resource on any statement) now also caught.
    """
    stmts = _all_statements(template, _role_id(template, _CRUD_CREATE_FN))
    actual = _ddb_stmt_set(stmts, template)

    subs_arn = _arn_for_table_fragment(template, "storage-subscriptions-")
    profiles_arn = _arn_for_table_fragment(template, "storage-subscriber-profiles")

    # The crud role is shared by three Lambdas; _role() adds all three log
    # groups to a single logs statement.
    _crud_names = [
        f"cms-{_STAGE}-subscriptions-crud-create",
        f"cms-{_STAGE}-subscriptions-crud-list",
        f"cms-{_STAGE}-subscriptions-crud-detail",
    ]
    _crud_logs_arns = frozenset(
        arn
        for name in _crud_names
        for arn in (
            f"arn:aws:logs:{_REGION}:{_ACCOUNT}:log-group:/aws/lambda/{name}",
            f"arn:aws:logs:{_REGION}:{_ACCOUNT}:log-group:/aws/lambda/{name}:*",
        )
    )

    expected = {
        # CloudWatch Logs statement — covers all three crud Lambda log groups.
        (frozenset({"logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"}),
         _crud_logs_arns),
        # subscription table: PutItem (create) + GetItem (detail / collision check).
        (frozenset({"dynamodb:PutItem", "dynamodb:GetItem"}),
         frozenset({subs_arn})),
        # ConsumerIdIndex: Query for subscription list.
        (frozenset({"dynamodb:Query"}),
         frozenset({subs_arn + "/index/ConsumerIdIndex"})),
        # subscriber-profiles table: GetItem only — read recipient_category at
        # subscription create time.  No write (create never updates the profile).
        (frozenset({"dynamodb:GetItem"}),
         frozenset({profiles_arn})),
    }

    assert actual == expected, (
        "crud-create role statement set does not match expected.\n"
        "  Extra:\n"
        + "\n".join(f"    {a!r} on {sorted(r)}" for a, r in sorted(actual - expected))
        + "\n  Missing:\n"
        + "\n".join(f"    {a!r} on {sorted(r)}" for a, r in sorted(expected - actual))
    )


def test_admin_provision_role_ddb_statements_exact_set(template: dict) -> None:
    """Pin the complete statement set (all action prefixes) on the admin_provision role.

    Statements: logs (one Lambda), cognito-idp AdminXxx on the imported user
    pool (SSM key → "ssm:/platform/staging/auth/user-pool-arn"), and
    DynamoDB PutItem on subscriber-profiles.
    C11/C12 (imported-ARN resource on a DynamoDB statement) now caught.
    C13 (Action "*" on profiles) now caught.
    """
    stmts = _all_statements(template, _role_id(template, _ADMIN_PROVISION_FN))
    actual = _ddb_stmt_set(stmts, template)

    profiles_arn = _arn_for_table_fragment(template, "storage-subscriber-profiles")

    expected = {
        # CloudWatch Logs statement added by _role().
        (frozenset({"logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"}),
         frozenset({
             f"arn:aws:logs:{_REGION}:{_ACCOUNT}:log-group:/aws/lambda/{_ADMIN_PROVISION_FN}",
             f"arn:aws:logs:{_REGION}:{_ACCOUNT}:log-group:/aws/lambda/{_ADMIN_PROVISION_FN}:*",
         })),
        # Cognito statement — AdminXxx on the user pool named by the platform
        # contract key, rebuilt in this stack's own account and Region (only the
        # key's pool-ID part is kept).  _resolve turns the SSM parameter Ref into
        # "ssm:<key>" and Select/Split into a "select(...)" sentinel.
        (frozenset({
             "cognito-idp:AdminCreateUser",
             "cognito-idp:AdminGetUser",
             "cognito-idp:AdminListGroupsForUser",
             "cognito-idp:AdminAddUserToGroup",
             "cognito-idp:AdminUpdateUserAttributes",
         }),
         frozenset({f"arn:aws:cognito-idp:{_REGION}:{_ACCOUNT}:userpool/"
                    f"select(1,split('/',ssm:/platform/{_STAGE}/auth/user-pool-arn))"})),
        # DynamoDB: PutItem on subscriber-profiles (provision writes the
        # subscriber's label + recipient_category row).
        (frozenset({"dynamodb:PutItem"}),
         frozenset({profiles_arn})),
    }

    assert actual == expected, (
        "admin_provision_subscriber role statement set does not match expected.\n"
        "  Extra:\n"
        + "\n".join(f"    {a!r} on {sorted(r)}" for a, r in sorted(actual - expected))
        + "\n  Missing:\n"
        + "\n".join(f"    {a!r} on {sorted(r)}" for a, r in sorted(expected - actual))
    )


def test_availability_listener_stream_read_is_vehicles_table_streams_only(template: dict) -> None:
    """The listener's stream-read statement names only ``<vehicles table arn>/stream/*``, never the
    ``/platform/<stage>/streams/vehicles`` SSM value (security review p464 G3 A cycle 1, Suggestion 1): a
    redirected event source mapping then fails on permissions instead of gaining them."""
    stmts = _all_statements(template, _role_id(template, f"cms-{_STAGE}-subscriptions-availability-listener"))
    stream_actions = frozenset({"dynamodb:DescribeStream", "dynamodb:GetRecords",
                                "dynamodb:GetShardIterator", "dynamodb:ListStreams"})
    actual = {entry for entry in _ddb_stmt_set(stmts, template) if entry[0] & stream_actions}
    assert actual == {(stream_actions, frozenset({f"{_VEHICLES_ARN}/stream/*"}))}, actual


# ===========================================================================
# ── 7c. Env: per-Lambda data-sharing table keys ───────────────────────────
# ===========================================================================

def _lambda_env(template: dict, fn_name: str) -> dict[str, str]:
    """Return the Environment Variables dict for a Lambda."""
    fn_id = _fn_id(template, fn_name)
    return template["Resources"][fn_id]["Properties"].get("Environment", {}).get(
        "Variables", {}
    )


_ADMIN_GRANTS_FN_ENV_NAME = f"cms-{_STAGE}-subscriptions-admin-grants"
_ADMIN_DATA_SHARING_FN_ENV_NAME = f"cms-{_STAGE}-subscriptions-admin-data-sharing"
_ADMIN_PROVISION_FN_ENV_NAME = f"cms-{_STAGE}-subscriptions-admin-provision-subscriber"
_RECORDS_FN_ENV_NAME = f"cms-{_STAGE}-subscriptions-records"
_CRUD_CREATE_FN_ENV_NAME = f"cms-{_STAGE}-subscriptions-crud-create"

_ALL_FOUR = {
    "DATA_GRANTS_TABLE_NAME",
    "CONSENT_TABLE_NAME",
    "DELIVERY_STATS_TABLE_NAME",
    "SUBSCRIBER_PROFILES_TABLE_NAME",
}


def test_records_env_has_exactly_three_new_vars(template: dict) -> None:
    """records Lambda env: DATA_GRANTS, CONSENT, DELIVERY_STATS — no PROFILES.

    Mutation guard: adding SUBSCRIBER_PROFILES_TABLE_NAME to records_env
    (back into the shared env or directly) must fail this test.
    """
    env = _lambda_env(template, _RECORDS_FN_ENV_NAME)
    present = _ALL_FOUR & env.keys()
    assert present == {"DATA_GRANTS_TABLE_NAME", "CONSENT_TABLE_NAME",
                       "DELIVERY_STATS_TABLE_NAME"}, (
        f"records env has {sorted(present)} of the four new vars; "
        "expected DATA_GRANTS + CONSENT + DELIVERY_STATS only. "
        "No profile lookup on the pull path."
    )


def test_crud_create_env_has_profiles_only(template: dict) -> None:
    """crud-create Lambda env: only SUBSCRIBER_PROFILES_TABLE_NAME among the four.

    Mutation guard: adding any other data-sharing table name to crud_create_env
    must fail this test.
    """
    env = _lambda_env(template, _CRUD_CREATE_FN_ENV_NAME)
    present = _ALL_FOUR & env.keys()
    assert present == {"SUBSCRIBER_PROFILES_TABLE_NAME"}, (
        f"crud-create env has {sorted(present)} of the four new vars; "
        "expected SUBSCRIBER_PROFILES_TABLE_NAME only."
    )


def test_admin_provision_env_has_profiles_only(template: dict) -> None:
    """admin_provision Lambda env: only SUBSCRIBER_PROFILES_TABLE_NAME among the four."""
    env = _lambda_env(template, _ADMIN_PROVISION_FN_ENV_NAME)
    present = _ALL_FOUR & env.keys()
    assert present == {"SUBSCRIBER_PROFILES_TABLE_NAME"}, (
        f"admin_provision env has {sorted(present)} of the four new vars; "
        "expected SUBSCRIBER_PROFILES_TABLE_NAME only."
    )


def test_admin_grants_env_has_three_new_vars(template: dict) -> None:
    """admin_grants Lambda env: DATA_GRANTS, CONSENT, PROFILES — no DELIVERY_STATS.

    admin_grants reads grants and consent tables and profiles; it does not
    read the delivery-stats table (read-only delivery reporting path).
    """
    env = _lambda_env(template, _ADMIN_GRANTS_FN_ENV_NAME)
    present = _ALL_FOUR & env.keys()
    assert present == {"DATA_GRANTS_TABLE_NAME", "CONSENT_TABLE_NAME",
                       "SUBSCRIBER_PROFILES_TABLE_NAME"}, (
        f"admin_grants env has {sorted(present)} of the four new vars; "
        "expected DATA_GRANTS + CONSENT + SUBSCRIBER_PROFILES."
    )


def test_admin_data_sharing_env_has_all_four_new_vars(template: dict) -> None:
    """admin_data_sharing Lambda env: all four data-sharing table names.

    admin_data_sharing reads grants, consent, delivery-stats and profiles.
    Mutation guard: dropping any of the four must fail this test.
    """
    env = _lambda_env(template, _ADMIN_DATA_SHARING_FN_ENV_NAME)
    present = _ALL_FOUR & env.keys()
    assert present == _ALL_FOUR, (
        f"admin_data_sharing env has {sorted(present)} of the four new vars; "
        f"expected all four: {sorted(_ALL_FOUR)}."
    )


def test_other_subscription_lambdas_have_no_new_vars(template: dict) -> None:
    """Lambdas that don't use data-sharing tables must not carry their names.

    Mutation guard: putting any of the four new vars back into _common_env
    must fail this test (the class of defect cited at stack line 1363-1364).
    """
    _LAMBDAS_WITH_NEW_VARS = {
        _RECORDS_FN_ENV_NAME,
        _CRUD_CREATE_FN_ENV_NAME,
        _ADMIN_PROVISION_FN_ENV_NAME,
        _ADMIN_GRANTS_FN_ENV_NAME,
        _ADMIN_DATA_SHARING_FN_ENV_NAME,
    }
    fn_names = {
        v["Properties"]["FunctionName"]
        for v in _of_type(template, "AWS::Lambda::Function").values()
        if "subscriptions" in v["Properties"].get("FunctionName", "")
    }
    for fn_name in fn_names - _LAMBDAS_WITH_NEW_VARS:
        env = _lambda_env(template, fn_name)
        leaked = _ALL_FOUR & env.keys()
        assert not leaked, (
            f"Lambda {fn_name!r} carries data-sharing table var(s) {sorted(leaked)} "
            "it doesn't read. These must stay out of _common_env."
        )



    """crud role: GetItem on profiles for subscription create (interfaces.md)."""
    stmts = _ddb_statements(template, _CRUD_CREATE_FN)
    profiles_arn = _arn_for_table_fragment(template, "storage-subscriber-profiles")
    actions = _actions_for_resource(stmts, template, profiles_arn)
    assert "dynamodb:GetItem" in actions, (
        "crud role missing GetItem on subscriber-profiles — "
        "subscription create cannot read the caller's recipient_category."
    )


def test_crud_role_profiles_no_write(template: dict) -> None:
    """crud role: no write actions on profiles (read-only for create path)."""
    stmts = _ddb_statements(template, _CRUD_CREATE_FN)
    profiles_arn = _arn_for_table_fragment(template, "storage-subscriber-profiles")
    actions = _actions_for_resource(stmts, template, profiles_arn)
    _WRITE = {"dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"}
    unexpected = actions & _WRITE
    assert not unexpected, (
        f"crud role has write action(s) {sorted(unexpected)} on profiles table. "
        "Create reads the profile; it does not write it."
    )


# ===========================================================================
# ── 9. IAM: admin_provision role — profiles PutItem ───────────────────────
# ===========================================================================

def test_admin_provision_role_profiles_putitem(template: dict) -> None:
    """admin_provision role: PutItem on profiles for storing label/category."""
    stmts = _ddb_statements(template, _ADMIN_PROVISION_FN)
    profiles_arn = _arn_for_table_fragment(template, "storage-subscriber-profiles")
    actions = _actions_for_resource(stmts, template, profiles_arn)
    assert "dynamodb:PutItem" in actions, (
        "admin_provision role missing PutItem on subscriber-profiles table — "
        "provisioning cannot store label + recipient_category."
    )


def test_admin_provision_role_profiles_no_scan_or_query(template: dict) -> None:
    """admin_provision must not scan/query profiles (write-only path)."""
    stmts = _ddb_statements(template, _ADMIN_PROVISION_FN)
    profiles_arn = _arn_for_table_fragment(template, "storage-subscriber-profiles")
    actions = _actions_for_resource(stmts, template, profiles_arn)
    unexpected = {"dynamodb:Scan", "dynamodb:Query"} & actions
    assert not unexpected, (
        f"admin_provision role has {sorted(unexpected)} on profiles table — "
        "provision is a write path only."
    )


# ===========================================================================
# ── 10. Lambda: admin_data_sharing — exists ────────────────────────────────
# ===========================================================================

_ADMIN_DATA_SHARING_FN = f"cms-{_STAGE}-subscriptions-admin-data-sharing"


def test_admin_data_sharing_lambda_exists(template: dict) -> None:
    """admin_data_sharing Lambda must be present in the stack."""
    fns = _of_type(template, "AWS::Lambda::Function")
    names = {v["Properties"].get("FunctionName") for v in fns.values()}
    assert _ADMIN_DATA_SHARING_FN in names, (
        f"Lambda {_ADMIN_DATA_SHARING_FN!r} not found. "
        f"Found: {sorted(n for n in names if n and 'subscriptions' in n)}"
    )


def test_admin_data_sharing_lambda_handler(template: dict) -> None:
    """Handler must match the module declared in admin_data_sharing/handler.py."""
    fn_id = _fn_id(template, _ADMIN_DATA_SHARING_FN)
    handler = template["Resources"][fn_id]["Properties"]["Handler"]
    assert handler == "handler.handler", (
        f"admin_data_sharing Lambda handler should be 'handler.handler', got {handler!r}"
    )


# ===========================================================================
# ── 11. Routes: admin_data_sharing (5 routes) ─────────────────────────────
# ===========================================================================

def _data_sharing_routes(template: dict) -> list[tuple[str, str, str]]:
    """Return (http_method, path, auth_type) for all admin_data_sharing methods."""
    fn_id = _fn_id(template, _ADMIN_DATA_SHARING_FN)
    res_props = {k: v["Properties"] for k, v in _of_type(
        template, "AWS::ApiGateway::Resource"
    ).items()}

    def _path_of(rid: str) -> str:
        parts: list[str] = []
        while rid in res_props:
            parts.append(res_props[rid]["PathPart"])
            parent = res_props[rid]["ParentId"]
            rid = parent.get("Ref") if isinstance(parent, dict) else parent
        return "/" + "/".join(reversed(parts))

    found: list[tuple[str, str, str]] = []
    for m in _of_type(template, "AWS::ApiGateway::Method").values():
        p = m["Properties"]
        if fn_id not in json.dumps(p.get("Integration", {})):
            continue
        rid_node = p["ResourceId"]
        rid = rid_node.get("Ref") if isinstance(rid_node, dict) else rid_node
        found.append((
            p["HttpMethod"],
            _path_of(rid),
            p.get("AuthorizationType", ""),
        ))
    return found


def test_route_get_admin_products_coverage_exists(template: dict) -> None:
    routes = _data_sharing_routes(template)
    assert (
        "GET", "/admin/products/{productId}/coverage", "COGNITO_USER_POOLS"
    ) in routes, (
        f"GET /admin/products/{{productId}}/coverage with COGNITO_USER_POOLS not found; "
        f"routes={routes}"
    )


def test_route_get_admin_products_delivery_exists(template: dict) -> None:
    routes = _data_sharing_routes(template)
    assert (
        "GET", "/admin/products/{productId}/delivery", "COGNITO_USER_POOLS"
    ) in routes, (
        f"GET /admin/products/{{productId}}/delivery with COGNITO_USER_POOLS not found; "
        f"routes={routes}"
    )


def test_route_get_admin_consent_coverage_exists(template: dict) -> None:
    routes = _data_sharing_routes(template)
    assert ("GET", "/admin/consent/coverage", "COGNITO_USER_POOLS") in routes, (
        f"GET /admin/consent/coverage with COGNITO_USER_POOLS not found; routes={routes}"
    )


def test_route_get_admin_consent_vehicle_vin_exists(template: dict) -> None:
    routes = _data_sharing_routes(template)
    assert ("GET", "/admin/consent/vehicles/{vin}", "COGNITO_USER_POOLS") in routes, (
        f"GET /admin/consent/vehicles/{{vin}} with COGNITO_USER_POOLS not found; "
        f"routes={routes}"
    )


def test_route_get_admin_consent_requests_exists(template: dict) -> None:
    routes = _data_sharing_routes(template)
    assert ("GET", "/admin/consent/requests", "COGNITO_USER_POOLS") in routes, (
        f"GET /admin/consent/requests with COGNITO_USER_POOLS not found; routes={routes}"
    )


def test_admin_data_sharing_routes_are_exactly_five(template: dict) -> None:
    """Mutation guard: dropping or adding a route must fail this test."""
    routes = _data_sharing_routes(template)
    assert len(routes) == 5, (
        f"expected exactly 5 routes for admin_data_sharing Lambda, "
        f"got {len(routes)}: {routes}"
    )


# ===========================================================================
# ── 12. IAM: admin_data_sharing role — read-only ───────────────────────────
# ===========================================================================

def _admin_data_sharing_ddb_stmts(template: dict) -> list[dict]:
    return _ddb_statements(template, _ADMIN_DATA_SHARING_FN)


def test_admin_data_sharing_no_wildcard_resource(template: dict) -> None:
    """Mutation guard: widening any resource to * must fail this test."""
    stmts = _admin_data_sharing_ddb_stmts(template)
    for s in stmts:
        for r in _resource_strings(s, template):
            assert r != "*", (
                "admin_data_sharing role has wildcard resource '*' — "
                "every table in the account would be accessible."
            )
            assert "*" not in r, (
                f"admin_data_sharing role has wildcard in resource {r!r}"
            )
    for s in stmts:
        raw = s.get("Resource", [])
        raw_list = raw if isinstance(raw, list) else [raw]
        for r in raw_list:
            if isinstance(r, str):
                assert r != "*", "bare wildcard resource on admin_data_sharing role"


def test_admin_data_sharing_dynamodb_action_set_is_exact(template: dict) -> None:
    """Full DynamoDB action set: read-only, no writes.

    Mutation guard: adding any write action (PutItem, UpdateItem, etc.)
    or removing a required read action must fail this test.
    """
    stmts = _admin_data_sharing_ddb_stmts(template)
    all_actions: set[str] = set()
    for s in stmts:
        for a in _as_list(s.get("Action", [])):
            all_actions.add(str(a))
    _EXPECTED = {
        "dynamodb:Scan",
        "dynamodb:Query",
        "dynamodb:GetItem",
        "dynamodb:BatchGetItem",
    }
    assert all_actions == _EXPECTED, (
        f"admin_data_sharing role DynamoDB action set is {sorted(all_actions)}; "
        f"expected {sorted(_EXPECTED)}.\n"
        f"  missing: {sorted(_EXPECTED - all_actions)}\n"
        f"  unexpected: {sorted(all_actions - _EXPECTED)}"
    )


def test_admin_data_sharing_no_write_actions_anywhere(template: dict) -> None:
    """Mutation guard: any write action on any table must fail.

    admin_data_sharing is a read-only reporting Lambda. PutItem/UpdateItem/
    DeleteItem/TransactWriteItems/BatchWriteItem must never appear.
    """
    stmts = _admin_data_sharing_ddb_stmts(template)
    _WRITE = {
        "dynamodb:PutItem",
        "dynamodb:UpdateItem",
        "dynamodb:DeleteItem",
        "dynamodb:TransactWriteItems",
        "dynamodb:BatchWriteItem",
    }
    for s in stmts:
        actions = set(_as_list(s.get("Action", [])))
        unexpected = actions & _WRITE
        assert not unexpected, (
            f"admin_data_sharing role has write action(s) {sorted(unexpected)} — "
            "this Lambda is read-only and must never mutate any table."
        )


def test_admin_data_sharing_subscription_table_scan(template: dict) -> None:
    """subscription plane table: Scan for _load_active_subscriptions."""
    stmts = _admin_data_sharing_ddb_stmts(template)
    subs_fragment = "storage-subscriptions"
    subs_table_arn = None
    for v in _of_type(template, "AWS::DynamoDB::Table").values():
        if subs_fragment in json.dumps(v["Properties"].get("TableName", "")):
            table_name = v["Properties"]["TableName"]
            subs_table_arn = (
                f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{table_name}"
            )
            break
    assert subs_table_arn, "Could not find subscription table"
    actions = _actions_for_resource(stmts, template, subs_table_arn)
    assert "dynamodb:Scan" in actions, (
        "admin_data_sharing role missing Scan on subscription plane table — "
        "_load_active_subscriptions will AccessDeny."
    )
    _WRITE = {"dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"}
    unexpected = actions & _WRITE
    assert not unexpected, (
        f"admin_data_sharing role has write action(s) {sorted(unexpected)} on "
        "subscription table."
    )


def test_admin_data_sharing_vehicles_scan_getitem_batchgetitem(template: dict) -> None:
    """vehicles table base: Scan (consent coverage), GetItem + BatchGetItem."""
    stmts = _admin_data_sharing_ddb_stmts(template)
    actions = _actions_for_resource(stmts, template, _VEHICLES_ARN)
    for required in ("dynamodb:Scan", "dynamodb:GetItem", "dynamodb:BatchGetItem"):
        assert required in actions, (
            f"admin_data_sharing role missing {required} on vehicles table"
        )


def test_admin_data_sharing_vehicles_vin_index_query(template: dict) -> None:
    """vin-index GSI ARN must appear in a Query statement's resources.

    Mutation guard: removing the vin-index ARN from the Query statement
    causes _resolve_vins / _get_vehicle_by_vin to AccessDeny on the GSI.
    """
    stmts = _admin_data_sharing_ddb_stmts(template)
    found = any(
        "dynamodb:Query" in _as_list(s.get("Action", []))
        and _VEHICLES_VIN_INDEX_ARN in _resource_strings(s, template)
        for s in stmts
    )
    assert found, (
        "admin_data_sharing role missing Query on vehicles vin-index GSI — "
        "_resolve_vins and _get_vehicle_by_vin will AccessDeny."
    )


def test_admin_data_sharing_grants_table_batchgetitem_only(template: dict) -> None:
    """grants table: BatchGetItem only (grants.load_grants via gate).

    Mutation guard: adding PutItem on grants must fail this test.
    """
    stmts = _admin_data_sharing_ddb_stmts(template)
    grants_arn = _arn_for_table_fragment(template, "storage-data-grants")
    actions = _actions_for_resource(stmts, template, grants_arn)
    assert "dynamodb:BatchGetItem" in actions, (
        "admin_data_sharing role missing BatchGetItem on grants table — "
        "gate.entitlements_for cannot load grants for product coverage."
    )
    _WRITE = {
        "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem",
        "dynamodb:TransactWriteItems",
    }
    unexpected = actions & _WRITE
    assert not unexpected, (
        f"admin_data_sharing role has write action(s) {sorted(unexpected)} on "
        "grants table — this Lambda must never mutate grants."
    )


def test_admin_data_sharing_consent_table_batchgetitem_and_query(template: dict) -> None:
    """consent table: BatchGetItem (load_registry, load_consents) + Query
    (consent_history, list_dsr, _query_consent_all_purposes).

    No writes allowed.
    """
    stmts = _admin_data_sharing_ddb_stmts(template)
    consent_fragment = "storage-consent"
    consent_table_arn = None
    for v in _of_type(template, "AWS::DynamoDB::Table").values():
        tn = json.dumps(v["Properties"].get("TableName", ""))
        if consent_fragment in tn and "delivery" not in tn:
            table_name = v["Properties"]["TableName"]
            consent_table_arn = (
                f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{table_name}"
            )
            break
    assert consent_table_arn, "Could not find consent table"
    actions = _actions_for_resource(stmts, template, consent_table_arn)
    assert "dynamodb:BatchGetItem" in actions, (
        "admin_data_sharing role missing BatchGetItem on consent table — "
        "load_registry and load_consents will AccessDeny."
    )
    assert "dynamodb:Query" in actions, (
        "admin_data_sharing role missing Query on consent table — "
        "consent_history, list_dsr, _query_consent_all_purposes will AccessDeny."
    )
    _WRITE = {
        "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem",
        "dynamodb:TransactWriteItems",
    }
    unexpected = actions & _WRITE
    assert not unexpected, (
        f"admin_data_sharing role has write action(s) {sorted(unexpected)} on "
        "consent table — this Lambda must never mutate consent records."
    )


def test_admin_data_sharing_delivery_stats_query(template: dict) -> None:
    """delivery-stats table: Query for delivery_stats.read_window."""
    stmts = _admin_data_sharing_ddb_stmts(template)
    stats_arn = _arn_for_table_fragment(template, "storage-delivery-stats")
    actions = _actions_for_resource(stmts, template, stats_arn)
    assert "dynamodb:Query" in actions, (
        "admin_data_sharing role missing Query on delivery-stats table — "
        "read_window will AccessDeny."
    )
    _WRITE = {"dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"}
    unexpected = actions & _WRITE
    assert not unexpected, (
        f"admin_data_sharing role has write action(s) {sorted(unexpected)} on "
        "delivery-stats table."
    )


def test_admin_data_sharing_profiles_table_batchgetitem(template: dict) -> None:
    """subscriber-profiles table: BatchGetItem for get_profiles (delivery route)."""
    stmts = _admin_data_sharing_ddb_stmts(template)
    profiles_arn = _arn_for_table_fragment(template, "storage-subscriber-profiles")
    actions = _actions_for_resource(stmts, template, profiles_arn)
    assert "dynamodb:BatchGetItem" in actions, (
        "admin_data_sharing role missing BatchGetItem on subscriber-profiles table — "
        "get_profiles will AccessDeny in the delivery route."
    )
    _WRITE = {
        "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem",
        "dynamodb:TransactWriteItems",
    }
    unexpected = actions & _WRITE
    assert not unexpected, (
        f"admin_data_sharing role has write action(s) {sorted(unexpected)} on "
        "subscriber-profiles table."
    )
