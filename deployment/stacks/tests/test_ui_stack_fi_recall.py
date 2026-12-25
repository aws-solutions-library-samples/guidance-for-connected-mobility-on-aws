# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth guards for Fleet Intelligence recall/warranty/grounding additions.

Spec: 2026-10-05-fi-recall-warranty-stage-c task 6.2.

Pins against the synthesized ``cms-staging-ui`` CloudFormation template:

1. ``FiGroundingsTableAccess`` — exactly GetItem/PutItem/UpdateItem/Query on
   the table ARN and the named index ARN; no Scan; no Delete; no ``table/*``.
2. ``LakeFormationGetDataAccess`` — ``resources: ["*"]`` present.
3. ``DmsGlueMetadataRead`` — catalog + ``dms_{stage}`` database + exactly 6
   named table ARNs; no wildcard table.
4. ``DmsWarehouseS3Read`` — bucket + bucket/* for DMS warehouse.
5. ``FiViewGenerationsDelete`` — contains the recall and warranty cache prefixes
   derived from lifecycle_cache.recall_views_root / warranty_views_root.
6. ``GROUNDINGS_TABLE_NAME`` env var present.
7. Hourly recall cache schedule — target input key is
   ``fleetIntelligenceTask = "refresh-recall-cache"``.
8. Recall and warranty alarms — AlarmActions non-empty.
9. 8 new routes present in the template.

Mutation targets (each fails exactly its own assertion):
  M1: Remove GetDataAccess                → test_lakeformation_getdataaccess_present
  M2: Add Scan to groundings grant        → test_fi_groundings_grant_is_exact
  M3: Drop one dms table                  → test_dms_glue_tables_are_named_exactly
  M4: Remove recall cache delete prefix   → test_fi_view_delete_includes_recall_prefix
  M5: Change schedule task key            → test_recall_cache_schedule_task_key
  M6: Remove recall alarm action          → test_recall_alarm_actions_nonempty
  M7: Remove warranty alarm action        → test_warranty_alarm_actions_nonempty

Run (from deployment/):
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_fi_recall.py -v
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
for _dir in (str(_DEPLOYMENT), str(_STACKS)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_ADP_REGION = "us-east-1"
_UI_STACK = f"cms-{_STAGE}-ui"
_STORAGE_STACK = f"cms-{_STAGE}-storage"
_GROUNDINGS_TABLE = f"{_STORAGE_STACK}-vehicle-groundings"
_DMS_DB = f"dms_{_STAGE}"
_DMS_WAREHOUSE = f"dms-{_STAGE}-iceberg-{_ADP_REGION}-{_ACCOUNT}"
_RESULTS_BUCKET = f"cms-{_STAGE}-athena-results-{_ACCOUNT}-{_ADP_REGION}"
_RESULTS_PREFIX = "fleet-intelligence/"

_DMS_TABLES = frozenset({
    "repair_orders", "warranty_candidates", "warranty_terms",
    "parts_inventory", "rooftops", "warranty_claims",
})

# Recall/warranty delete prefixes derived from lifecycle_cache root fns.
# recall_views_root() returns (bucket, f"{prefix}_cache/fi-recall-views-v1/")
# _view_key builds  {root_prefix}{generation}/{kind}/{name}.json.gz — no w{window}/ folder.
# So the IAM delete pattern is _cache/fi-recall-views-v1/2*Z-*/* (no w* segment).
_RECALL_DELETE_PATTERN = "fleet-intelligence/_cache/fi-recall-views-v1/2*Z-*/*"
_WARRANTY_DELETE_PATTERN = "fleet-intelligence/_cache/fi-warranty-views-v1/2*Z-*/*"

if not (_DEPLOYMENT.parent / "modules/cms_ui/source/frontend/build").is_dir():
    (_DEPLOYMENT.parent / "modules/cms_ui/source/frontend/build").mkdir(
        parents=True, exist_ok=True
    )


# ---------------------------------------------------------------------------
# Synth helpers
# ---------------------------------------------------------------------------

def _resolve(node):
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


def _fi_policy_document(template: dict) -> dict:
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
    assert len(docs) == 1, f"expected 1 policy on FleetIntelligenceRole, got {len(docs)}"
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
        f"expected one statement with Sid={sid!r}, found {len(matches)}. "
        f"Sids present: {sorted(s.get('Sid') for s in doc['Statement'])}"
    )
    return matches[0]


def _fi_function_env(template: dict) -> dict:
    fns = [
        v for k, v in _resources_of_type(template, "AWS::Lambda::Function").items()
        if k.startswith("FleetIntelligenceFunction")
    ]
    assert len(fns) == 1
    return fns[0]["Properties"]["Environment"]["Variables"]


def _rules(template: dict) -> list[dict]:
    return [v["Properties"] for v in _resources_of_type(template, "AWS::Events::Rule").values()]


def _alarms_by_name(template: dict) -> dict[str, dict]:
    return {
        v["Properties"]["AlarmName"]: v["Properties"]
        for v in _resources_of_type(template, "AWS::CloudWatch::Alarm").values()
        if isinstance(v["Properties"].get("AlarmName"), str)
    }


# ---------------------------------------------------------------------------
# 1. Groundings DDB grant
# ---------------------------------------------------------------------------

class TestGroundingsGrant:
    """FiGroundingsTableAccess: exactly GetItem/PutItem/UpdateItem/Query; no Scan; no Delete."""

    def test_fi_groundings_grant_is_exact(self, ui_template) -> None:
        """Mutation M2: add Scan → actions set is wrong → fails here."""
        stmt = _statement_by_sid(ui_template, "FiGroundingsTableAccess")
        actions = set(_as_set(stmt["Action"]))
        expected = {
            "dynamodb:GetItem", "dynamodb:PutItem",
            "dynamodb:UpdateItem", "dynamodb:Query",
        }
        assert actions == expected, (
            f"FiGroundingsTableAccess actions: got {sorted(actions)}, "
            f"expected {sorted(expected)}"
        )

    def test_fi_groundings_grant_resources_are_named_not_wildcard(self, ui_template) -> None:
        """No ``table/*``: only the table ARN and the named index ARN."""
        stmt = _statement_by_sid(ui_template, "FiGroundingsTableAccess")
        resources = list(_as_set(stmt["Resource"]))
        resolved = [_resolve(r) for r in stmt["Resource"]]
        raw_str = json.dumps(resolved)
        assert "table/*" not in raw_str, (
            "FiGroundingsTableAccess grants table/*, should name table and index explicitly"
        )
        # The table ARN itself
        assert any(_GROUNDINGS_TABLE in json.dumps(_resolve(r)) for r in stmt["Resource"]), (
            f"table ARN containing {_GROUNDINGS_TABLE!r} not found in grant"
        )
        # The open-groundings-index ARN
        assert any(
            "open-groundings-index" in json.dumps(_resolve(r))
            for r in stmt["Resource"]
        ), "open-groundings-index ARN not in FiGroundingsTableAccess resources"

    def test_groundings_table_name_in_env(self, ui_template) -> None:
        """GROUNDINGS_TABLE_NAME env var must equal cms-{stage}-storage-vehicle-groundings."""
        env = _fi_function_env(ui_template)
        assert env.get("GROUNDINGS_TABLE_NAME") == _GROUNDINGS_TABLE, (
            f"GROUNDINGS_TABLE_NAME is {env.get('GROUNDINGS_TABLE_NAME')!r}; "
            f"expected {_GROUNDINGS_TABLE!r}"
        )


# ---------------------------------------------------------------------------
# 2. LakeFormationGetDataAccess
# ---------------------------------------------------------------------------

def test_lakeformation_getdataaccess_present(ui_template) -> None:
    """Mutation M1: remove GetDataAccess → statement absent or missing action → fails."""
    stmt = _statement_by_sid(ui_template, "LakeFormationGetDataAccess")
    actions = set(_as_set(stmt["Action"]))
    assert "lakeformation:GetDataAccess" in actions, (
        f"lakeformation:GetDataAccess not in {sorted(actions)}"
    )
    resources = list(_as_set(stmt["Resource"]))
    assert resources == ["*"], f"LakeFormationGetDataAccess resources: {resources!r}"


# ---------------------------------------------------------------------------
# 3. DMS Glue metadata grant
# ---------------------------------------------------------------------------

class TestDmsGlueGrant:
    """DmsGlueMetadataRead: catalog + database + exactly 6 named tables; no wildcard."""

    def test_dms_glue_statement_present(self, ui_template) -> None:
        _statement_by_sid(ui_template, "DmsGlueMetadataRead")

    def test_dms_glue_tables_are_named_exactly(self, ui_template) -> None:
        """Mutation M3: drop one table → missing_tables is non-empty → fails."""
        stmt = _statement_by_sid(ui_template, "DmsGlueMetadataRead")
        raw = json.dumps(_resolve(stmt["Resource"]))
        # No wildcard table grant
        assert f"table/{_DMS_DB}/*" not in raw, (
            "DmsGlueMetadataRead grants a wildcard table; expected per-table ARNs only"
        )
        # Each of the 6 tables must appear
        missing = [t for t in _DMS_TABLES if f"table/{_DMS_DB}/{t}" not in raw]
        assert not missing, (
            f"DmsGlueMetadataRead missing table ARNs for: {sorted(missing)}"
        )
        # Database and catalog present
        assert f"database/{_DMS_DB}" in raw, f"database/{_DMS_DB} not in DmsGlueMetadataRead"
        assert ":catalog" in raw, "catalog ARN not in DmsGlueMetadataRead"

    def test_dms_glue_tables_count_is_exact(self, ui_template) -> None:
        """Exact set: an extra table ARN (or table/*/*) must fail. Mutation M2 (add dealer_performance) → fails here."""
        stmt = _statement_by_sid(ui_template, "DmsGlueMetadataRead")
        resources = _as_set(stmt["Resource"])
        catalog_arn = next(
            (r for r in resources if r.endswith(":catalog")), None
        )
        assert catalog_arn, "catalog ARN missing from DmsGlueMetadataRead"
        # The region/account are synthesized; derive the prefix from the catalog ARN.
        arn_prefix = catalog_arn[: catalog_arn.rfind(":catalog")]
        expected = {
            catalog_arn,
            f"{arn_prefix}:database/{_DMS_DB}",
        } | {
            f"{arn_prefix}:table/{_DMS_DB}/{t}" for t in _DMS_TABLES
        }
        assert resources == expected, (
            f"DmsGlueMetadataRead exact resource set mismatch.\n"
            f"Extra: {sorted(resources - expected)}\n"
            f"Missing: {sorted(expected - resources)}"
        )


# ---------------------------------------------------------------------------
# 4. DMS warehouse S3 grant
# ---------------------------------------------------------------------------

_DMS_ICEBERG_DB = f"iceberg/{_DMS_DB}.db"


def test_dms_warehouse_s3_grant_present(ui_template) -> None:
    """DmsWarehouseS3Read must name the six per-table object prefixes (not bucket-wide).

    Stage C task 6.6 (carried from 5.1, call 68; AVX issue
    2026-10-09-tier2-role-cannot-read-dms-iceberg-s3): the DMS warehouse bucket isn't
    LF-registered, so Athena reads its Iceberg files with this role's own IAM. The views the
    refresh reads reach `repair_orders` (recall_vehicle_status) and `warranty_terms`
    (warranty_coverage); without those two prefixes the refresh fails live after every test
    passes. Read-only, exactly `s3:GetObject`.
    """
    stmt = _statement_by_sid(ui_template, "DmsWarehouseS3Read")
    assert stmt.get("Effect", "Allow") == "Allow"
    assert _as_set(stmt["Action"]) == {"s3:GetObject"}, (
        f"DmsWarehouseS3Read must grant exactly s3:GetObject: {_as_set(stmt['Action'])}"
    )
    assert "Condition" not in stmt
    expected_resources = {
        f"arn:aws:s3:::{_DMS_WAREHOUSE}/{_DMS_ICEBERG_DB}/{t}/*" for t in _DMS_TABLES
    }
    resources = _as_set(stmt["Resource"])
    for carried in ("repair_orders", "warranty_terms"):
        assert f"arn:aws:s3:::{_DMS_WAREHOUSE}/{_DMS_ICEBERG_DB}/{carried}/*" in resources
    assert resources == expected_resources, (
        f"DmsWarehouseS3Read resources mismatch.\n"
        f"Expected: {sorted(expected_resources)}\n"
        f"Got:      {sorted(resources)}"
    )


def test_dms_warehouse_s3_list_is_prefix_conditioned(ui_template) -> None:
    """DmsWarehouseS3List grants ListBucket conditioned on the six table prefixes only."""
    stmt = _statement_by_sid(ui_template, "DmsWarehouseS3List")
    assert _as_set(stmt["Action"]) == {"s3:ListBucket"}
    assert _as_set(stmt["Resource"]) == {f"arn:aws:s3:::{_DMS_WAREHOUSE}"}
    cond = stmt.get("Condition", {})
    like_vals = cond.get("StringLike", {}).get("s3:prefix", [])
    expected_prefixes = {f"{_DMS_ICEBERG_DB}/{t}/*" for t in _DMS_TABLES}
    assert set(like_vals) == expected_prefixes, (
        f"DmsWarehouseS3List condition prefixes mismatch.\n"
        f"Expected: {sorted(expected_prefixes)}\nGot: {sorted(like_vals)}"
    )


def test_dms_warehouse_bucket_location_is_on_bucket_arn(ui_template) -> None:
    """GetBucketLocation must be on the bucket ARN, unconditioned.

    GetBucketLocation is a bucket-level action; placing it in DmsWarehouseS3Read
    (object ARNs …/<table>/*) authorises nothing — Athena calls it before reading
    any object and the query fails.  This test fails if GetBucketLocation moves
    back to object ARNs.
    """
    st = _statement_by_sid(ui_template, "DmsWarehouseBucketLocation")
    assert _as_set(st["Action"]) == {"s3:GetBucketLocation"}, (
        f"DmsWarehouseBucketLocation must grant exactly s3:GetBucketLocation; got {st['Action']}"
    )
    assert _as_set(st["Resource"]) == {f"arn:aws:s3:::{_DMS_WAREHOUSE}"}, (
        "DmsWarehouseBucketLocation must be on the bucket ARN only (not …/*). "
        f"Expected {{arn:aws:s3:::{_DMS_WAREHOUSE}}}, got {_as_set(st['Resource'])}"
    )
    assert not st.get("Condition"), (
        "DmsWarehouseBucketLocation must be unconditioned; a conditioned "
        "GetBucketLocation on a bucket-level call never matches."
    )
    # Guard: DmsWarehouseS3Read must NOT also grant GetBucketLocation (on object ARNs
    # it authorises nothing, and a duplicate here conceals that the bucket ARN is missing).
    read_st = _statement_by_sid(ui_template, "DmsWarehouseS3Read")
    assert "s3:GetBucketLocation" not in _as_set(read_st["Action"]), (
        "s3:GetBucketLocation must live in DmsWarehouseBucketLocation (bucket ARN), "
        "not in DmsWarehouseS3Read (object ARNs)."
    )


# ---------------------------------------------------------------------------
# 5. FiViewGenerationsDelete — recall and warranty prefixes
# ---------------------------------------------------------------------------

def test_fi_view_delete_includes_recall_prefix(ui_template) -> None:
    """Mutation M4: remove recall cache delete pattern → fails here."""
    stmt = _statement_by_sid(ui_template, "FiViewGenerationsDelete")
    raw = json.dumps(_resolve(stmt["Resource"]))
    assert "fi-recall-views-v1" in raw, (
        "FiViewGenerationsDelete missing fi-recall-views-v1 prefix. "
        f"Expected pattern containing: {_RECALL_DELETE_PATTERN!r}"
    )


def test_fi_view_delete_includes_warranty_prefix(ui_template) -> None:
    """Ensures warranty cache delete pattern is also present."""
    stmt = _statement_by_sid(ui_template, "FiViewGenerationsDelete")
    raw = json.dumps(_resolve(stmt["Resource"]))
    assert "fi-warranty-views-v1" in raw, (
        "FiViewGenerationsDelete missing fi-warranty-views-v1 prefix. "
        f"Expected pattern containing: {_WARRANTY_DELETE_PATTERN!r}"
    )


def test_fi_recall_warranty_delete_pattern_matches_real_keys(ui_template) -> None:
    """FiViewGenerationsDelete patterns match keys lifecycle_cache.publish actually writes.

    Derives view keys by calling lifecycle_cache.publish against a fake S3, so
    mutations to lifecycle_cache (e.g. recall_views_root() gains a w0/ segment —
    mutant D2) cause the derived keys to diverge from the IAM patterns and fail
    this test.  Hardcoded strings cannot catch that class of drift.
    """
    import datetime  # noqa: PLC0415
    import fnmatch  # noqa: PLC0415
    import sys  # noqa: PLC0415

    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from services.fleet_intelligence import lifecycle_cache  # noqa: PLC0415
    from services.fleet_intelligence.lifecycle_cache import (  # noqa: PLC0415
        KIND_RECALL, KIND_WARRANTY, _manifest_key,
    )

    os.environ["ATHENA_OUTPUT_LOC"] = f"s3://{_RESULTS_BUCKET}/{_RESULTS_PREFIX}"

    written: list[str] = []

    class _FakeS3:  # minimal stub — just captures put_object calls
        def put_object(self, **kwargs: object) -> None:
            written.append(str(kwargs["Key"]))
        def get_object(self, **_kwargs: object) -> dict:  # manifest read → treated as missing
            raise Exception("NoSuchKey")

    ts = datetime.datetime(2026, 10, 7, 8, 30, 0, tzinfo=datetime.timezone.utc)

    recall_root = lifecycle_cache.recall_views_root()
    warranty_root = lifecycle_cache.warranty_views_root()
    assert recall_root is not None, "recall_views_root() returned None — ATHENA_OUTPUT_LOC not set?"
    assert warranty_root is not None, "warranty_views_root() returned None — ATHENA_OUTPUT_LOC not set?"

    lifecycle_cache.publish(
        12,
        [(KIND_RECALL, "all", {}, {}), (KIND_RECALL, "fleet-aabbcc", {}, {})],
        computed_at=ts, kinds=[KIND_RECALL], fleets=["aabbcc"],
        s3_client=_FakeS3(), root=recall_root,
    )
    lifecycle_cache.publish(
        12,
        [(KIND_WARRANTY, "all", {}, {})],
        computed_at=ts, kinds=[KIND_WARRANTY], fleets=[],
        s3_client=_FakeS3(), root=warranty_root,
    )

    stmt = _statement_by_sid(ui_template, "FiViewGenerationsDelete")
    patterns = _as_set(stmt["Resource"])

    _, recall_prefix = recall_root
    _, warranty_prefix = warranty_root
    manifest_keys = {_manifest_key(recall_prefix), _manifest_key(warranty_prefix)}

    for key in written:
        arn = f"arn:aws:s3:::{_RESULTS_BUCKET}/{key}"
        is_manifest = key in manifest_keys
        matched = any(fnmatch.fnmatchcase(arn, p) for p in patterns)
        if is_manifest:
            assert not matched, (
                f"manifest key {key!r} matched a delete pattern (prune must not delete manifests).\n"
                f"patterns: {sorted(patterns)}"
            )
        else:
            assert matched, (
                f"view key {key!r} did not match any delete pattern.\n"
                f"patterns: {sorted(patterns)}\n"
                "If lifecycle_cache changed its key layout, the IAM patterns in ui_stack.py "
                "must be updated to match."
            )


# ---------------------------------------------------------------------------
# 6. Recall cache schedule
# ---------------------------------------------------------------------------

def test_recall_cache_schedule_task_key(ui_template) -> None:
    """Mutation M5: change task key → input JSON mismatch → fails here."""
    rules = _rules(ui_template)
    recall_targets = []
    for rule in rules:
        for target in rule.get("Targets", []):
            inp = target.get("Input", "")
            try:
                parsed = json.loads(inp)
            except (ValueError, TypeError):
                continue
            if parsed.get("fleetIntelligenceTask") == "refresh-recall-cache":
                recall_targets.append((rule, target, parsed))
    assert len(recall_targets) >= 1, (
        "No EventBridge rule target with "
        '{"fleetIntelligenceTask": "refresh-recall-cache"} found. '
        "Expected an hourly recall cache refresh rule."
    )


def test_recall_cache_schedule_is_hourly(ui_template) -> None:
    """Mutation M3: Duration.hours(1) → Duration.days(1) → schedule expression changes → fails.
    Against the 26 h staleness limit a daily refresh is one missed run from a 503."""
    rules = _rules(ui_template)
    for rule in rules:
        for target in rule.get("Targets", []):
            inp = target.get("Input", "")
            try:
                parsed = json.loads(inp)
            except (ValueError, TypeError):
                continue
            if parsed.get("fleetIntelligenceTask") == "refresh-recall-cache":
                expr = rule.get("ScheduleExpression")
                assert expr == "rate(1 hour)", (
                    f"recall-cache refresh rule must be rate(1 hour); got {expr!r}. "
                    "A daily rate would miss the 26 h staleness deadline on one failed run."
                )
                return
    pytest.fail("No EventBridge rule with fleetIntelligenceTask=refresh-recall-cache found")


# ---------------------------------------------------------------------------
# 7. Recall and warranty alarms
# ---------------------------------------------------------------------------

def test_recall_alarm_actions_nonempty(ui_template) -> None:
    """Mutation M6: remove alarm action → AlarmActions empty → fails here."""
    alarms = _alarms_by_name(ui_template)
    recall_alarms = {n: p for n, p in alarms.items() if "recall" in n and "fi-" in n}
    assert recall_alarms, "No FI recall alarm found in the synthesized template"
    for name, props in recall_alarms.items():
        assert props.get("AlarmActions"), (
            f"Recall alarm {name!r} has empty AlarmActions"
        )


def test_warranty_alarm_actions_nonempty(ui_template) -> None:
    """Mutation M7: remove warranty alarm action → AlarmActions empty → fails here."""
    alarms = _alarms_by_name(ui_template)
    warranty_alarms = {n: p for n, p in alarms.items() if "warranty" in n and "fi-" in n}
    assert warranty_alarms, "No FI warranty alarm found in the synthesized template"
    for name, props in warranty_alarms.items():
        assert props.get("AlarmActions"), (
            f"Warranty alarm {name!r} has empty AlarmActions"
        )


# ---------------------------------------------------------------------------
# 8. Eight new routes present
# ---------------------------------------------------------------------------

_NEW_ROUTES = frozenset({
    ("GET",  "/api/v1/fleet-intelligence/recalls"),
    ("GET",  "/api/v1/fleet-intelligence/recalls/{campaignId}/vehicles"),
    ("GET",  "/api/v1/fleet-intelligence/vehicles/{vin}/recalls"),
    ("GET",  "/api/v1/fleet-intelligence/vehicles/{vin}/coverage"),
    ("GET",  "/api/v1/fleet-intelligence/warranty/summary"),
    ("GET",  "/api/v1/fleet-intelligence/warranty/claims"),
    ("POST", "/api/v1/fleet-intelligence/groundings"),
    ("POST", "/api/v1/fleet-intelligence/groundings/{vehicleId}/return-to-service"),
})


def test_all_new_routes_are_in_template(ui_template) -> None:
    """All 8 § G6-5 routes must appear in API Gateway resources."""
    # Use the same AST-based enumeration the authorization tests use.
    import ast  # noqa: PLC0415
    import pathlib  # noqa: PLC0415

    repo = pathlib.Path(__file__).resolve().parents[3]
    src = (repo / "deployment" / "stacks" / "ui_stack.py").read_text()
    tree = ast.parse(src)
    segment_for_name: dict = {}

    def _rn(expr):
        if not (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute)
                and expr.func.attr == "add_resource"):
            return None
        base = expr.func.value
        if isinstance(base, ast.Name):
            return base.id
        if (isinstance(base, ast.Attribute) and base.attr == "root"
                and isinstance(base.value, ast.Attribute) and base.value.attr == "api"):
            return "__ROOT__"
        return None

    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)):
            t = node.targets[0].id
            p = _rn(node.value)
            if p is not None and node.value.args and isinstance(node.value.args[0], ast.Constant):
                segment_for_name[t] = (node.value.args[0].value, p)

    routes = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "_fi_method" and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)):
            http = node.args[1].value
            a0 = node.args[0]
            if isinstance(a0, ast.Name):
                name = a0.id
            elif (isinstance(a0, ast.Call) and isinstance(a0.func, ast.Attribute)
                  and a0.func.attr == "add_resource"):
                base = _rn(a0)
                seg = a0.args[0].value if a0.args and isinstance(a0.args[0], ast.Constant) else None
                if base and seg:
                    name = f"__inline_{id(a0)}"
                    segment_for_name[name] = (seg, base)
                else:
                    continue
            else:
                continue
            parts: list[str] = []
            cur: str | None = name
            while cur and cur != "__ROOT__":
                sp = segment_for_name.get(cur)
                if not sp:
                    break
                parts.append(sp[0])
                cur = sp[1]
            else:
                parts.reverse()
                routes.add((http, "/" + "/".join(parts)))

    missing = _NEW_ROUTES - routes
    assert not missing, (
        f"Routes missing from ui_stack.py: {sorted(missing)}. "
        f"Found routes: {sorted(routes)}"
    )


# ---------------------------------------------------------------------------
# Security p223 cycle 1 W1: the recall index writer pattern names this role
# ---------------------------------------------------------------------------
# fleet_intelligence_analytics_stack denies writes to the recall campaign index key to every principal whose ARN is
# not `role/<recall_index_writer_role_name_pattern(stage)>`. The role is auto-named by CloudFormation as
# `<stack>-<logical id>-<12-char suffix>`, so these tests pin the half of the agreement that lives here.
# Mutations: rename/move the FleetIntelligenceRole construct (logical id changes), give it a role_name, point the
# recall schedule at another function, or widen the pattern so another UI role matches -> fails here.

_CFN_SUFFIX = "Ab3dEf6hIj9L"   # shape of CloudFormation's generated suffix (12 alphanumerics)


def _cfn_generated_role_name(logical_id: str) -> str:
    return f"{_UI_STACK}-{logical_id}-{_CFN_SUFFIX}"


def _recall_refresh_role_logical_id(template: dict) -> str:
    """The role of the function the `refresh-recall-cache` schedule invokes."""
    fns = []
    for rule in _rules(template):
        for target in rule.get("Targets", []):
            try:
                parsed = json.loads(target.get("Input", ""))
            except (ValueError, TypeError):
                continue
            if parsed.get("fleetIntelligenceTask") == "refresh-recall-cache":
                arn = target["Arn"]
                assert set(arn) == {"Fn::GetAtt"} and arn["Fn::GetAtt"][1] == "Arn", arn
                fns.append(arn["Fn::GetAtt"][0])
    assert len(set(fns)) == 1, f"expected one recall refresh function, got {fns}"
    fn = template["Resources"][fns[0]]
    assert fn["Type"] == "AWS::Lambda::Function" and fns[0].startswith("FleetIntelligenceFunction")
    role = fn["Properties"]["Role"]
    assert set(role) == {"Fn::GetAtt"} and role["Fn::GetAtt"][1] == "Arn", role
    return role["Fn::GetAtt"][0]


class TestRecallIndexWriterPattern:
    def test_ui_stack_name_is_the_naming_module_value(self) -> None:
        from stacks import _fleet_intelligence_naming as fi_naming  # noqa: PLC0415

        assert fi_naming.ui_stack_name(_STAGE) == _UI_STACK

    def test_recall_refresh_role_is_auto_named_with_the_pinned_logical_id(self, ui_template) -> None:
        from stacks import _fleet_intelligence_naming as fi_naming  # noqa: PLC0415

        lid = _recall_refresh_role_logical_id(ui_template)
        assert lid == fi_naming.FI_ROLE_LOGICAL_ID
        props = ui_template["Resources"][lid]["Properties"]
        assert "RoleName" not in props, "an explicit role_name would not match the writer pattern"
        assert props.get("Path", "/") == "/"

    def test_recall_refresh_role_name_matches_the_writer_pattern(self, ui_template) -> None:
        import fnmatch  # noqa: PLC0415

        from stacks import _fleet_intelligence_naming as fi_naming  # noqa: PLC0415

        name = _cfn_generated_role_name(_recall_refresh_role_logical_id(ui_template))
        assert len(name) <= 64, f"{name} would be shortened by CloudFormation"
        assert fnmatch.fnmatchcase(name, fi_naming.recall_index_writer_role_name_pattern(_STAGE))

    def test_no_other_ui_role_matches_the_writer_pattern(self, ui_template) -> None:
        import fnmatch  # noqa: PLC0415

        from stacks import _fleet_intelligence_naming as fi_naming  # noqa: PLC0415

        pattern = fi_naming.recall_index_writer_role_name_pattern(_STAGE)
        writer = _recall_refresh_role_logical_id(ui_template)
        roles = _resources_of_type(ui_template, "AWS::IAM::Role")
        assert len(roles) > 1
        matching = []
        for lid, role in roles.items():
            if lid == writer:
                continue
            explicit = role["Properties"].get("RoleName")
            name = explicit if isinstance(explicit, str) else _cfn_generated_role_name(lid)
            if fnmatch.fnmatchcase(name, pattern):
                matching.append(lid)
        assert matching == [], f"roles other than the recall refresh role match {pattern}: {matching}"
