# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guards for the Fleet Intelligence cost-actions table and routes (G6).

Spec: `.kiro/specs/2026-10-02-fi-cost-stage-b` § G6-D6.

What this file pins
-------------------
Four properties asserted against the synthesized CloudFormation template:

1. **Cost-actions table** (``cms-{stage}-storage-cost-actions``):
   RETAIN, PITR enabled, encryption AWS_MANAGED, GSI
   ``fleet_id-created_at-index`` (projection ALL).

2. **FI role DynamoDB grant** (Sid ``FiCostActionsTableAccess``):
   exactly ``PutItem``/``GetItem``/``Query``/``Scan`` on the table and its
   indexes — nothing else, nothing wider.

3. **No s3:GetObject on the ADP lake's ``restricted/`` prefix or bucket-wide
   ``/*``** (spec R2 CMS half): the ``AdpLakeS3Read`` statement must name only
   ``curated/<product>/*`` and ``dimensions/<table>/*`` objects, never
   ``restricted/`` and never the bare bucket ``/*``.

4. **Three new API Gateway routes** behind the Cognito authorizer:
   ``GET /api/v1/fleet-intelligence/cost``,
   ``GET /api/v1/fleet-intelligence/cost-actions``,
   ``POST /api/v1/fleet-intelligence/cost-actions``.

5. **fleet_cost and fleet_ops Glue grants**: both products must appear in the
   ``AdpGlueMetadataRead`` statement's resource set.

Mutation targets:
  1. Drop PITR on cost-actions            → test_cost_actions_table_has_pitr
  2. Change DeletionPolicy to Delete       → test_cost_actions_table_is_retained
  3. Drop SSEEnabled                       → test_cost_actions_table_is_encrypted
  4. Drop the GSI                          → test_cost_actions_table_has_gsi
  5. Drop PutItem from the grant           → test_fi_role_cost_actions_grant_is_exact
  6. Add UpdateItem to the grant           → test_fi_role_cost_actions_grant_is_exact
  7. Widen to table/*                      → test_fi_role_cost_actions_grant_is_exact
  8. Add s3:GetObject on restricted/*      → test_fi_role_no_getobject_on_restricted
  9. Add s3:GetObject on bucket/*          → test_fi_role_no_getobject_on_lake_bucket_root
 10. Remove GET /cost route                → test_fi_cost_get_route_exists
 11. Remove GET /cost-actions route        → test_fi_cost_actions_get_route_exists
 12. Remove POST /cost-actions route       → test_fi_cost_actions_post_route_exists
 13. Drop fleet_cost from ADP_PRODUCTS     → test_fi_role_fleet_cost_glue_grants
 14. Drop fleet_ops from ADP_PRODUCTS      → test_fi_role_fleet_ops_glue_grants

Assertions are against the synthesized CloudFormation template, never source
text.  All identifiers are synthetic (AWS-documentation account placeholder).

Run (from deployment/):
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_fi_cost_actions.py -v
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent        # deployment/stacks/tests/
_STACKS = _HERE.parent                         # deployment/stacks/
_DEPLOYMENT = _STACKS.parent                   # deployment/

for _dir in (str(_DEPLOYMENT), str(_STACKS)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"   # AWS-documentation placeholder — never a real account
_REGION = "us-west-2"
_ADP_REGION = "us-east-1"
_UI_STACK = f"cms-{_STAGE}-ui"
_STORAGE_STACK = f"cms-{_STAGE}-storage"

_COST_ACTIONS_TABLE = f"{_STORAGE_STACK}-cost-actions"
_ADP_LAKE_BUCKET = f"adp-{_STAGE}-foundation-lake-{_ACCOUNT}-{_ADP_REGION}"

# The two new cost products — restated independently from _fleet_intelligence_naming
# so a mutation to the naming module fails here rather than moving both sides.
_NEW_PRODUCTS = ("fleet_cost", "fleet_ops")

if not (_DEPLOYMENT.parent / "modules/cms_ui/source/frontend/build").is_dir():
    # Create a placeholder so synth can proceed without a full yarn build.
    # This matches the pattern used by test_ui_stack_fleet_intelligence_adp_grants.py.
    (_DEPLOYMENT.parent / "modules/cms_ui/source/frontend/build").mkdir(
        parents=True, exist_ok=True
    )


# ---------------------------------------------------------------------------
# Synth helpers
# ---------------------------------------------------------------------------

def _resolve(node):
    """Collapse Fn::Join / Ref::AWS::Partition to a readable string."""
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        if set(node) == {"Ref"} and node["Ref"] == "AWS::Partition":
            return "aws"
        if "Fn::Join" in node:
            sep, parts = node["Fn::Join"]
            return sep.join(_resolve(p) for p in parts)
        return node
    if isinstance(node, list):
        return [_resolve(p) for p in node]
    return node


def _as_set(node) -> set:
    resolved = _resolve(node)
    if isinstance(resolved, str):
        return {resolved}
    return set(resolved)


def _resources_of_type(template: dict, cfn_type: str) -> dict:
    return {k: v for k, v in template["Resources"].items() if v["Type"] == cfn_type}


@pytest.fixture(scope="module")
def ui_template() -> dict:
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ.setdefault("DRIVER_SELF_GUARD_ENABLED", "true")
    app = App(context={})
    UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
    raw = app.synth().get_stack_by_name(_UI_STACK).template
    return json.loads(json.dumps(raw))


@pytest.fixture(scope="module")
def storage_template() -> dict:
    from aws_cdk import App, Environment
    from stacks.storage_stack import StorageStack  # noqa: PLC0415

    saved = {}
    overrides = {"DEPLOYMENT_STAGE": _STAGE, "AWS_REGION": _REGION}
    for k, v in overrides.items():
        saved[k] = os.environ.get(k)
        os.environ[k] = v
    try:
        app = App()
        StorageStack(app, _STORAGE_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        return json.loads(json.dumps(app.synth().get_stack_by_name(_STORAGE_STACK).template))
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _ddb_table(template: dict, table_name: str) -> dict:
    """Return the CFN resource for *table_name*, failing with a useful message."""
    for resource in template["Resources"].values():
        if resource.get("Type") != "AWS::DynamoDB::Table":
            continue
        if resource["Properties"].get("TableName") == table_name:
            return resource
    tables = [
        r["Properties"].get("TableName")
        for r in template["Resources"].values()
        if r.get("Type") == "AWS::DynamoDB::Table"
    ]
    assert False, (
        f"Table {table_name!r} not found in the synthesized template. "
        f"Tables present: {sorted(t for t in tables if isinstance(t, str))}"
    )


def _fi_policy_document(template: dict) -> dict:
    """Return the IAM::Policy document attached to FleetIntelligenceRole."""
    role_ids = [
        k for k, v in template["Resources"].items()
        if v["Type"] == "AWS::IAM::Role" and k.startswith("FleetIntelligenceRole")
    ]
    assert len(role_ids) == 1, f"expected one FleetIntelligenceRole, got {role_ids}"
    docs = [
        v["Properties"]["PolicyDocument"]
        for v in template["Resources"].values()
        if v["Type"] == "AWS::IAM::Policy"
        and any(rid in json.dumps(v["Properties"].get("Roles", [])) for rid in role_ids)
    ]
    assert len(docs) == 1, (
        f"expected exactly one IAM::Policy on FleetIntelligenceRole, got {len(docs)}"
    )
    managed = [
        v["Properties"]["PolicyDocument"]
        for v in template["Resources"].values()
        if v["Type"] == "AWS::IAM::ManagedPolicy"
        and any(rid in json.dumps(v["Properties"].get("Roles", [])) for rid in role_ids)
    ]
    # Statements in managed policies attached to the role (CDK overflow, and stage D's
    # FleetIntelligenceHealthPolicy) are the role's grants too (FI stage D G7F2.2).
    return {**docs[0], "Statement": list(docs[0]["Statement"]) + [s for d in managed for s in d["Statement"]]}


def _statement_by_sid(template: dict, sid: str) -> dict:
    doc = _fi_policy_document(template)
    matches = [s for s in doc["Statement"] if s.get("Sid") == sid]
    assert len(matches) == 1, (
        f"expected exactly one statement with Sid={sid!r}, "
        f"found {len(matches)}. Sids present: "
        f"{sorted(s.get('Sid') for s in doc['Statement'])}"
    )
    return matches[0]



# ---------------------------------------------------------------------------
# 1. Cost-actions table shape (storage stack)
# ---------------------------------------------------------------------------

class TestCostActionsTableShape:
    """cms-{stage}-storage-cost-actions is synthesized with the right properties."""

    def test_cost_actions_table_exists(self, storage_template) -> None:
        """Mutation: remove the cost_actions_table from storage_stack.py → fails here."""
        _ddb_table(storage_template, _COST_ACTIONS_TABLE)

    def test_cost_actions_table_is_retained(self, storage_template) -> None:
        """Mutation: change RemovalPolicy to DESTROY → DeletionPolicy becomes 'Delete'."""
        resource = _ddb_table(storage_template, _COST_ACTIONS_TABLE)
        assert resource.get("DeletionPolicy") == "Retain", (
            f"DeletionPolicy is {resource.get('DeletionPolicy')!r}; expected 'Retain'. "
            "cost-actions is a globally-namespaced table."
        )
        assert resource.get("UpdateReplacePolicy") == "Retain"

    def test_cost_actions_table_has_pitr(self, storage_template) -> None:
        """Mutation: disable PITR → PointInTimeRecoveryEnabled becomes False."""
        resource = _ddb_table(storage_template, _COST_ACTIONS_TABLE)
        pitr = resource["Properties"].get("PointInTimeRecoverySpecification", {})
        assert pitr.get("PointInTimeRecoveryEnabled") is True, (
            f"PointInTimeRecoveryEnabled is {pitr.get('PointInTimeRecoveryEnabled')!r}; "
            "expected True"
        )

    def test_cost_actions_table_is_encrypted(self, storage_template) -> None:
        """Mutation: drop encryption=AWS_MANAGED → SSEEnabled absent/False."""
        resource = _ddb_table(storage_template, _COST_ACTIONS_TABLE)
        sse = resource["Properties"].get("SSESpecification", {})
        assert sse.get("SSEEnabled") is True, (
            f"SSESpecification is {sse!r}; expected SSEEnabled True "
            "(TableEncryption.AWS_MANAGED)"
        )
        assert sse.get("SSEType", "KMS") == "KMS"
        assert "KMSMasterKeyId" not in sse, (
            "KMSMasterKeyId present; spec uses the AWS-managed key"
        )

    def test_cost_actions_table_pk_is_record_id(self, storage_template) -> None:
        """PK record_id (S) — spec G6-D6."""
        resource = _ddb_table(storage_template, _COST_ACTIONS_TABLE)
        props = resource["Properties"]
        schema = {k["AttributeName"]: k["KeyType"] for k in props["KeySchema"]}
        assert schema.get("record_id") == "HASH", (
            f"KeySchema is {schema!r}; expected record_id (HASH)"
        )
        attr_types = {a["AttributeName"]: a["AttributeType"] for a in props["AttributeDefinitions"]}
        assert attr_types.get("record_id") == "S", "record_id must be type S"

    def test_cost_actions_table_has_gsi(self, storage_template) -> None:
        """GSI fleet_id-created_at-index, projection ALL — spec G6-D6.

        Mutation: remove the GSI → GlobalSecondaryIndexes absent → fails here.
        """
        resource = _ddb_table(storage_template, _COST_ACTIONS_TABLE)
        gsis = resource["Properties"].get("GlobalSecondaryIndexes", [])
        names = [g["IndexName"] for g in gsis]
        assert "fleet_id-created_at-index" in names, (
            f"GSI fleet_id-created_at-index not found; GSIs present: {names}"
        )
        gsi = next(g for g in gsis if g["IndexName"] == "fleet_id-created_at-index")
        gsi_schema = {k["AttributeName"]: k["KeyType"] for k in gsi["KeySchema"]}
        assert gsi_schema.get("fleet_id") == "HASH", f"GSI schema: {gsi_schema!r}"
        assert gsi_schema.get("created_at") == "RANGE", f"GSI schema: {gsi_schema!r}"
        assert gsi.get("Projection", {}).get("ProjectionType") == "ALL", (
            f"projection is {gsi.get('Projection')!r}; expected ALL"
        )

    def test_cost_actions_table_has_record_kind_gsi(self, storage_template) -> None:
        """W3: GSI record_kind-created_at-index must exist, projection ALL.

        Mutation: remove or rename this GSI → fails here.  Cross-fleet GET
        queries this index; without it the handler falls back to a Scan.
        """
        resource = _ddb_table(storage_template, _COST_ACTIONS_TABLE)
        gsis = resource["Properties"].get("GlobalSecondaryIndexes", [])
        names = [g["IndexName"] for g in gsis]
        assert "record_kind-created_at-index" in names, (
            f"GSI record_kind-created_at-index not found (W3); GSIs present: {names}"
        )
        gsi = next(g for g in gsis if g["IndexName"] == "record_kind-created_at-index")
        gsi_schema = {k["AttributeName"]: k["KeyType"] for k in gsi["KeySchema"]}
        assert gsi_schema.get("record_kind") == "HASH", (
            f"record_kind-created_at-index: expected record_kind as HASH; got {gsi_schema!r}"
        )
        assert gsi_schema.get("created_at") == "RANGE", (
            f"record_kind-created_at-index: expected created_at as RANGE; got {gsi_schema!r}"
        )
        assert gsi.get("Projection", {}).get("ProjectionType") == "ALL", (
            f"record_kind-created_at-index: expected projection ALL; "
            f"got {gsi.get('Projection')!r}"
        )

    def test_cost_actions_table_has_vehicle_id_gsi(self, storage_template) -> None:
        """V1 (Fix G6-V1): GSI vehicle_id-created_at-index must exist, projection ALL.

        Mutation: remove this GSI from storage_stack.py → fails here.  Without it
        the handler falls back to reading the fleet's newest 201 records and
        Python-filtering by vehicle_id, which drops a target vehicle's older
        records when those 201 are dominated by other vehicles (the security
        review's probe:  500 records in a fleet, 201 newest for another
        vehicle, 299 older for the target → empty response with ``truncated``
        unset).
        """
        resource = _ddb_table(storage_template, _COST_ACTIONS_TABLE)
        gsis = resource["Properties"].get("GlobalSecondaryIndexes", [])
        names = [g["IndexName"] for g in gsis]
        assert "vehicle_id-created_at-index" in names, (
            f"GSI vehicle_id-created_at-index not found (V1); GSIs present: {names}"
        )
        gsi = next(g for g in gsis if g["IndexName"] == "vehicle_id-created_at-index")
        gsi_schema = {k["AttributeName"]: k["KeyType"] for k in gsi["KeySchema"]}
        assert gsi_schema.get("vehicle_id") == "HASH", (
            f"vehicle_id-created_at-index: expected vehicle_id as HASH; got {gsi_schema!r}"
        )
        assert gsi_schema.get("created_at") == "RANGE", (
            f"vehicle_id-created_at-index: expected created_at as RANGE; got {gsi_schema!r}"
        )
        assert gsi.get("Projection", {}).get("ProjectionType") == "ALL", (
            f"vehicle_id-created_at-index: expected projection ALL; "
            f"got {gsi.get('Projection')!r}"
        )


# ---------------------------------------------------------------------------
# 2. FI role DynamoDB grant for cost-actions  (ui stack)
# ---------------------------------------------------------------------------

class TestCostActionsTableGrant:
    """FiCostActionsTableAccess: exactly PutItem/GetItem/Query — nothing else.

    W3 (security fix): dynamodb:Scan was removed from this statement.
    Cross-fleet GET now queries record_kind-created_at-index instead.
    """

    def test_fi_role_cost_actions_grant_is_exact(self, ui_template) -> None:
        """Mutation: add UpdateItem, or add Scan, or widen resource to table/*, or drop PutItem.

        All four must FAIL this test, which is why it asserts both the action
        set (exact) and the resource set (exact — table + its indexes only).

        Mutation for W3: add 'dynamodb:Scan' back to the actions list → fails here.
        """
        st = _statement_by_sid(ui_template, "FiCostActionsTableAccess")
        assert st["Effect"] == "Allow"
        assert _as_set(st["Action"]) == {
            "dynamodb:PutItem",
            "dynamodb:GetItem",
            "dynamodb:Query",
        }, (
            f"FiCostActionsTableAccess actions are {_as_set(st['Action'])!r}; "
            "expected exactly PutItem/GetItem/Query (Scan removed by W3)"
        )
        table_arn = (
            f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_COST_ACTIONS_TABLE}"
        )
        expected_resources = {table_arn, f"{table_arn}/index/*"}
        actual_resources = {_resolve(r) for r in _as_set(st["Resource"])}
        assert actual_resources == expected_resources, (
            f"FiCostActionsTableAccess resources:\n"
            f"  expected: {sorted(expected_resources)}\n"
            f"  actual:   {sorted(actual_resources)}"
        )
        assert "Condition" not in st

    def test_fi_role_cost_actions_grant_has_no_scan(self, ui_template) -> None:
        """W3 mutation: add 'dynamodb:Scan' back to the grant → fails here.

        The handler used to Scan the cost-actions table for cross-fleet GET.
        W3 replaces this with a Query on record_kind-created_at-index, so Scan
        must not appear in the grant.  A compromised Lambda cannot enumerate all
        cost-action records via Scan.
        """
        st = _statement_by_sid(ui_template, "FiCostActionsTableAccess")
        granted = _as_set(st["Action"])
        assert "dynamodb:Scan" not in granted, (
            "dynamodb:Scan must not be in FiCostActionsTableAccess (W3): "
            "cross-fleet GET uses record_kind-created_at-index Query."
        )

    def test_fi_role_cost_actions_grant_has_no_write_beyond_put(self, ui_template) -> None:
        """Mutation: add UpdateItem/DeleteItem to the grant → fails here.

        The handler does conditional PutItem; it never UpdateItem or DeleteItem.
        """
        st = _statement_by_sid(ui_template, "FiCostActionsTableAccess")
        disallowed = {"dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:BatchWriteItem"}
        granted = _as_set(st["Action"])
        found = disallowed & granted
        assert not found, (
            f"FiCostActionsTableAccess grants {sorted(found)!r}; the handler "
            "does only conditional PutItem — UpdateItem/DeleteItem/BatchWriteItem "
            "must not appear"
        )


# ---------------------------------------------------------------------------
# 3. No s3:GetObject on restricted/ or bucket-wide /*  (spec R2 CMS half)
# ---------------------------------------------------------------------------

class TestNoRestrictedS3GetObject:
    """The FI role must not read the ADP lake's restricted/ prefix or the whole bucket.

    The ADP lake shares one S3 bucket across all products; some products have a
    `restricted/` prefix for PII-adjacent data the LF share does not grant. An
    IAM GetObject on `<lake-bucket>/restricted/*` or on the bare `<lake-bucket>/*`
    would bypass Lake Formation and let the FI Lambda read PII directly.

    Each Allow statement on the FI role's IAM policy is checked with IAM's own
    wildcard semantics (`*` matches any run of characters, `/` included).
    """

    def _allow_statements(self, template: dict) -> list[dict]:
        doc = _fi_policy_document(template)
        return [s for s in doc["Statement"] if s.get("Effect") == "Allow"]

    def _iam_match(self, pattern: str, value: str) -> bool:
        rx = "^" + re.escape(pattern).replace(r"\*", ".*").replace(r"\?", ".") + "$"
        return bool(re.match(rx, value))

    def test_fi_role_no_getobject_on_restricted(self, ui_template) -> None:
        """Mutation: add s3:GetObject on '<lake-bucket>/restricted/*' → fails here."""
        restricted_object = (
            f"arn:aws:s3:::{_ADP_LAKE_BUCKET}/restricted/pii-table/record.parquet"
        )
        for st in self._allow_statements(ui_template):
            actions = _as_set(st["Action"])
            if not any(
                self._iam_match(a, "s3:GetObject") or a in ("s3:*", "*")
                for a in actions
            ):
                continue
            for r in _as_set(st["Resource"]):
                r_str = _resolve(r) if not isinstance(r, str) else r
                assert not self._iam_match(r_str, restricted_object), (
                    f"Statement Sid={st.get('Sid')!r} grants s3:GetObject "
                    f"on a pattern that reaches {restricted_object!r}. "
                    "The ADP lake's restricted/ prefix must not be readable "
                    "by the FI role — spec R2 CMS half."
                )

    def test_fi_role_no_getobject_on_restricted_fleet_cost(self, ui_template) -> None:
        """Mutation: add s3:GetObject on '<lake-bucket>/restricted/fleet_cost/*' → fails here.

        The pii-table probe only checks one path; a grant on the fleet_cost plants
        answer key (under restricted/) would pass it.  This probe covers the real
        restricted/ prefix that holds fleet cost data.
        """
        restricted_fleet_cost = (
            f"arn:aws:s3:::{_ADP_LAKE_BUCKET}/restricted/fleet_cost/data.parquet"
        )
        for st in self._allow_statements(ui_template):
            actions = _as_set(st["Action"])
            if not any(
                self._iam_match(a, "s3:GetObject") or a in ("s3:*", "*")
                for a in actions
            ):
                continue
            for r in _as_set(st["Resource"]):
                r_str = _resolve(r) if not isinstance(r, str) else r
                assert not self._iam_match(r_str, restricted_fleet_cost), (
                    f"Statement Sid={st.get('Sid')!r} grants s3:GetObject "
                    f"on a pattern that reaches {restricted_fleet_cost!r}. "
                    "The ADP lake's restricted/fleet_cost/* prefix (plants answer key) "
                    "must not be readable by the FI role — spec R2 CMS half."
                )

    def test_fi_role_no_getobject_on_lake_bucket_root(self, ui_template) -> None:
        """Mutation: add s3:GetObject on '<lake-bucket>/*' (bucket-wide) → fails here.

        A bucket-wide wildcard bypasses Lake Formation's per-database scoping
        and lets the Lambda read any object in ADP's lake, including restricted/.
        The AdpLakeS3Read statement grants only curated/<product>/* and
        dimensions/<table>/* — never the bare /*."""
        bucket_root_object = f"arn:aws:s3:::{_ADP_LAKE_BUCKET}/some-other-prefix/file.parquet"
        for st in self._allow_statements(ui_template):
            actions = _as_set(st["Action"])
            if not any(
                self._iam_match(a, "s3:GetObject") or a in ("s3:*", "*")
                for a in actions
            ):
                continue
            for r in _as_set(st["Resource"]):
                r_str = _resolve(r) if not isinstance(r, str) else r
                # `<bucket>/*` pattern would match any object in the lake.
                if self._iam_match(r_str, bucket_root_object):
                    # Is this reaching somewhere outside the allowed prefixes?
                    # Allowed: curated/<product>/* and dimensions/<table>/*
                    # Anything that also matches `some-other-prefix/file.parquet`
                    # is too wide.
                    assert False, (
                        f"Statement Sid={st.get('Sid')!r} grants s3:GetObject "
                        f"on {r_str!r}, which reaches objects outside the "
                        "allowed curated/<product>/* and dimensions/<table>/* "
                        "prefixes. A bucket-wide /* grant bypasses Lake Formation."
                    )


# ---------------------------------------------------------------------------
# 4. fleet_cost and fleet_ops Glue grants
# ---------------------------------------------------------------------------

class TestNewProductGlueGrants:
    """fleet_cost and fleet_ops must appear in the AdpGlueMetadataRead resource set.

    Mutation: remove fleet_cost or fleet_ops from ADP_PRODUCTS →
    the corresponding Glue ARNs vanish from the statement → fails here.
    """

    def test_fi_role_fleet_cost_glue_grants(self, ui_template) -> None:
        """fleet_cost database and table/* must be in AdpGlueMetadataRead."""
        st = _statement_by_sid(ui_template, "AdpGlueMetadataRead")
        resources = {_resolve(r) for r in _as_set(st["Resource"])}
        db_arn = (
            f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:database/"
            f"adp_{_STAGE}_fleet_cost"
        )
        table_arn = (
            f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:table/"
            f"adp_{_STAGE}_fleet_cost/*"
        )
        assert db_arn in resources, (
            f"AdpGlueMetadataRead is missing the fleet_cost database ARN {db_arn!r}. "
            f"Present: {sorted(r for r in resources if 'fleet' in r)}"
        )
        assert table_arn in resources, (
            f"AdpGlueMetadataRead is missing the fleet_cost table wildcard {table_arn!r}."
        )

    def test_fi_role_fleet_ops_glue_grants(self, ui_template) -> None:
        """fleet_ops database and table/* must be in AdpGlueMetadataRead."""
        st = _statement_by_sid(ui_template, "AdpGlueMetadataRead")
        resources = {_resolve(r) for r in _as_set(st["Resource"])}
        db_arn = (
            f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:database/"
            f"adp_{_STAGE}_fleet_ops"
        )
        table_arn = (
            f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:table/"
            f"adp_{_STAGE}_fleet_ops/*"
        )
        assert db_arn in resources, (
            f"AdpGlueMetadataRead is missing the fleet_ops database ARN {db_arn!r}. "
            f"Present: {sorted(r for r in resources if 'fleet' in r)}"
        )
        assert table_arn in resources, (
            f"AdpGlueMetadataRead is missing the fleet_ops table wildcard {table_arn!r}."
        )

    def test_new_products_s3_read_granted(self, ui_template) -> None:
        """curated/fleet_cost/* and curated/fleet_ops/* must be in AdpLakeS3Read."""
        st = _statement_by_sid(ui_template, "AdpLakeS3Read")
        resources = {_resolve(r) for r in _as_set(st["Resource"])}
        for product in _NEW_PRODUCTS:
            expected = f"arn:aws:s3:::{_ADP_LAKE_BUCKET}/curated/{product}/*"
            assert expected in resources, (
                f"AdpLakeS3Read is missing {expected!r}. "
                f"Present curated resources: "
                f"{sorted(r for r in resources if '/curated/' in r)}"
            )


# ---------------------------------------------------------------------------
# 5. Three new routes behind the Cognito authorizer
# ---------------------------------------------------------------------------

class TestCostRoutes:
    """GET /cost, GET /cost-actions and POST /cost-actions exist behind Cognito.

    Mutation: remove the route from ui_stack.py → no ApiGateway::Method for that
    path+verb → fails here.
    """

    def _fi_resource_ids(self, ui_template: dict) -> dict[str, str]:
        """Map PathPart → logical ID for resources under fleet-intelligence."""
        resources = _resources_of_type(ui_template, "AWS::ApiGateway::Resource")
        # Find the fleet-intelligence resource id first
        fi_ids = {
            k for k, v in resources.items()
            if v["Properties"].get("PathPart") == "fleet-intelligence"
        }
        # Map PathPart → id for direct children of any fi resource
        result: dict[str, str] = {}
        for lid, r in resources.items():
            parent = r["Properties"].get("ParentId")
            parent_ref = None
            if isinstance(parent, dict) and "Ref" in parent:
                parent_ref = parent["Ref"]
            if parent_ref in fi_ids:
                result[r["Properties"]["PathPart"]] = lid
        return result

    def _methods_by_resource(
        self, ui_template: dict, resource_id: str
    ) -> dict[str, dict]:
        """Map HTTP method → method properties for *resource_id*."""
        result: dict[str, dict] = {}
        for r in _resources_of_type(ui_template, "AWS::ApiGateway::Method").values():
            props = r["Properties"]
            rid = props.get("ResourceId")
            if isinstance(rid, dict) and rid.get("Ref") == resource_id:
                result[props.get("HttpMethod", "?")] = props
        return result

    def _assert_cognito_method(
        self, ui_template: dict, path_part: str, http_method: str
    ) -> None:
        """Assert *http_method* on PathPart=*path_part* child of fleet-intelligence."""
        fi_children = self._fi_resource_ids(ui_template)
        assert path_part in fi_children, (
            f"No fleet-intelligence/{path_part} resource found. "
            f"FI child path parts present: {sorted(fi_children)}"
        )
        resource_id = fi_children[path_part]
        methods = self._methods_by_resource(ui_template, resource_id)
        assert http_method in methods, (
            f"{http_method} not found on fleet-intelligence/{path_part}; "
            f"methods present: {sorted(methods)}"
        )
        auth_type = methods[http_method].get("AuthorizationType", "")
        assert auth_type == "COGNITO_USER_POOLS", (
            f"{http_method} fleet-intelligence/{path_part} has "
            f"AuthorizationType={auth_type!r}; expected COGNITO_USER_POOLS"
        )

    def test_fi_cost_get_route_exists(self, ui_template) -> None:
        """Mutation: remove fi_root.add_resource('cost') → fails here."""
        self._assert_cognito_method(ui_template, "cost", "GET")

    def test_fi_cost_actions_get_route_exists(self, ui_template) -> None:
        """Mutation: remove GET on cost-actions → fails here."""
        self._assert_cognito_method(ui_template, "cost-actions", "GET")

    def test_fi_cost_actions_post_route_exists(self, ui_template) -> None:
        """Mutation: remove POST on cost-actions → fails here."""
        self._assert_cognito_method(ui_template, "cost-actions", "POST")



class TestDeleteGrantCoversCostandLifecycleRoots:
    """Call 18: the FiViewGenerationsDelete grant covers both the lifecycle-views
    root (fi-views-v2) and the CPM-views root (fi-cost-views-v1).

    N18c killer: both pattern tests derive the expected root segment from
    lifecycle_cache.views_root / cost_views_root.  If cost_views_root is changed
    to return "fi-cost-views-v2/..." the derived expected segment is
    "fi-cost-views-v2", which is absent from the CDK template (still
    "fi-cost-views-v1"), so the test fails even though the literal
    "fi-cost-views-v1" still appears in the template.
    """

    @staticmethod
    def _root_segment(fn_name: str) -> str:
        """Extract the version segment from a lifecycle_cache root function.

        e.g. cost_views_root(1) -> "fi-cost-views-v1"
             views_root(1) -> "fi-views-v2"
        """
        import os as _os  # noqa: PLC0415
        import sys as _sys  # noqa: PLC0415
        import unittest.mock as _mock  # noqa: PLC0415
        # Ensure the repo root (parent of deployment/) is on sys.path so that
        # "services.fleet_intelligence" is importable from the stack test.
        _repo_root = str(Path(__file__).resolve().parents[3])
        if _repo_root not in _sys.path:
            _sys.path.insert(0, _repo_root)
        from services.fleet_intelligence import lifecycle_cache as _lc  # noqa: PLC0415
        fn = getattr(_lc, fn_name)
        with _mock.patch.dict(_os.environ, {"ATHENA_OUTPUT_LOC": "s3://test-bucket/prefix/"}):
            result = fn(1)
        if result is None:
            return "fi-cost-views-v1" if "cost" in fn_name else "fi-views-v2"
        _, prefix = result
        # prefix = "prefix/_cache/fi-cost-views-v1/w1/"
        return prefix.split("_cache/")[1].split("/")[0]

    def test_lifecycle_views_pattern_present(self, ui_template) -> None:
        """Delete grant must cover lifecycle-view generation objects.

        The expected segment is derived from lifecycle_cache.views_root so
        renaming that root segment causes this test to fail.
        """
        st = _statement_by_sid(ui_template, "FiViewGenerationsDelete")
        patterns = _as_set(st["Resource"])
        seg = self._root_segment("views_root")
        assert any(f"{seg}/w*/2*Z-*/*" in p for p in patterns), (
            f"Delete grant must have a {seg!r} generation pattern "
            f"(derived from lifecycle_cache.views_root); got {patterns!r}"
        )

    def test_cpm_views_pattern_present(self, ui_template) -> None:
        """Delete grant must cover CPM-view generation objects (call 18 / W2).

        N18c killer: the expected segment is derived from
        lifecycle_cache.cost_views_root.  Renaming cost_views_root to
        fi-cost-views-v2 makes this test fail because the CDK template still
        carries the old literal fi-cost-views-v1.
        """
        st = _statement_by_sid(ui_template, "FiViewGenerationsDelete")
        patterns = _as_set(st["Resource"])
        seg = self._root_segment("cost_views_root")
        assert any(f"{seg}/w*/2*Z-*/*" in p for p in patterns), (
            f"Delete grant must have a {seg!r} generation pattern "
            f"(derived from lifecycle_cache.cost_views_root; N18c killer); "
            f"got {patterns!r}"
        )

    def test_snapshot_objects_not_in_grant(self, ui_template) -> None:
        """Delete grant must NOT include snapshot prefix."""
        st = _statement_by_sid(ui_template, "FiViewGenerationsDelete")
        patterns = _as_set(st["Resource"])
        assert not any("snapshot" in p for p in patterns), (
            f"Snapshot prefix must NOT be in the delete grant; got {patterns!r}"
        )
