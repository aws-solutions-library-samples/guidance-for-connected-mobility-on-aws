"""Synth-based tests for VehicleSnapshotStack (task 4.1).

What this file pins
-------------------
* DynamoDB table: PAY_PER_REQUEST, PITR on, AWS_MANAGED encryption, RETAIN,
  no stream.
* Schedule DISABLED by default; ENABLED with vehicle_snapshot_schedule_enabled=true.
* Cron string is exactly cron(30 7 * * ? *).
* Both alarms (Errors and Invocations) have AlarmActions and OKActions equal
  exactly [topic ARN].
* Env key set = exactly the 11 keys from the brief.
* Role statements: (actions, resources, conditions) equals expected set across
  all IAM channels (AWS::IAM::Policy, Role inline policies, AWS::IAM::RolePolicy)
  — any added statement, widened resource, or dropped condition fails.
* No ``*`` resource on DynamoDB, Glue, or S3 (only lakeformation:GetDataAccess
  may use ``*``).
* No DynamoDB write action except BatchWriteItem, and only on the snapshot table.
* No action on the vehicles table except Scan.
* Glue resources = catalog + 7 databases + 14 tables named by ADP_READ_OBJECTS.
* No RoleName on the Lambda execution role.
* Bundle holds exactly four source files; handler path exists in the bundle.
* Lockstep: if the ADP checkout is reachable, its SNAPSHOT_GRANT_OBJECTS ==
  ADP_READ_OBJECTS (or pytest.skip).

Mutation tests to try (record results in K-notes.md):
  M1: widen a Glue table ARN to /*
  M2: add dynamodb:PutItem on vehicles table
  M3: drop alarm actions
  M4: enable schedule by default

Run with (from deployment/):
    ../.venv/bin/python -m pytest stacks/tests/test_vehicle_snapshot_stack.py -q -p no:cacheprovider
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# sys.path setup (mirrors test_managed_history_topup_stack.py)
# ---------------------------------------------------------------------------

_HERE = Path(__file__).resolve().parent
_STACKS = _HERE.parent
_DEPLOYMENT = _STACKS.parent

for _d in (str(_DEPLOYMENT), str(_STACKS)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

# ---------------------------------------------------------------------------
# Constants — independent restatements (not imported from the stack or naming
# modules) so a mutation in either side fails here.
# ---------------------------------------------------------------------------

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_ADP_REGION = "us-east-1"
_STACK_NAME = f"cms-{_STAGE}-vehicle-snapshot"

_WORKGROUP = f"cms-{_STAGE}-analytics"
_RESULTS_BUCKET = f"cms-{_STAGE}-athena-results-{_ACCOUNT}-{_ADP_REGION}"
_RESULTS_PREFIX = "fleet-intelligence/"
_LAKE_BUCKET = f"adp-{_STAGE}-foundation-lake-{_ACCOUNT}-{_ADP_REGION}"
_TOPIC_ARN = f"arn:aws:sns:{_REGION}:{_ACCOUNT}:cms-{_STAGE}-simulation-alarms"

_EXPECTED_CRON = "cron(30 7 * * ? *)"

_ENV_KEYS = frozenset({
    "STAGE",
    "ADP_STAGE",
    "ADP_REGION",
    "VEHICLES_TABLE_NAME",
    "SNAPSHOT_TABLE_NAME",
    "SERVICE_HISTORY_TABLE_NAME",
    "AVX_FINDINGS_TABLE_NAME",
    "AVX_ACTIONS_TABLE_NAME",
    "DMS_REPAIR_ORDERS_TABLE_NAME",
    "ATHENA_WORKGROUP",
    "ATHENA_OUTPUT_LOC",
})

# Restated independently (must not import from vehicle_snapshot_stack).
_ADP_READ_OBJECTS: tuple[str, ...] = tuple(sorted([
    "cms_ingest.fleet_enrollment",
    "cms_ingest.fleets",
    "cms_ingest.record_coverage",
    "cms_ingest.trips",
    "cms_ingest.vehicles",
    "cms_ingest.vin_cms_fleet",
    "dimensions.vins",
    "energy_usage.energy_usage",
    "fleet_health.pm_vehicle_status_daily",
    "fleet_health.snapshot_runs",
    "fleet_health.vehicle_fault_status_daily",
    "fleet_ops.daily_usage",
    "service_records.service_records",
    "tire_health.tire_health",
]))

_ADP_READ_DATABASES: tuple[str, ...] = (
    "cms_ingest",
    "dimensions",
    "energy_usage",
    "fleet_health",
    "fleet_ops",
    "service_records",
    "tire_health",
)

_ADP_DATA_LOCATIONS: tuple[str, ...] = (
    "curated/cms-ingest/fleet_enrollment",
    "curated/cms-ingest/fleets",
    "curated/cms-ingest/record_coverage",
    "curated/cms-ingest/trips",
    "curated/cms-ingest/vehicles",
    "curated/fleet_health/pm_vehicle_status_daily",
    "curated/fleet_health/snapshot_runs",
    "curated/fleet_health/vehicle_fault_status_daily",
    "curated/tire_health/tire_health",
    "dimensions/vins",
    "iceberg/energy_usage/energy_usage",
    "iceberg/service_records/service_records",
)

# ---------------------------------------------------------------------------
# Synth helpers
# ---------------------------------------------------------------------------

def _synth_stack(extra_context: dict | None = None) -> dict:
    try:
        from aws_cdk import App, Environment
        from stacks.vehicle_snapshot_stack import VehicleSnapshotStack
    except ImportError as exc:
        pytest.skip(f"aws_cdk or VehicleSnapshotStack unavailable: {exc}")

    ctx = extra_context or {}
    app = App(context=ctx)
    VehicleSnapshotStack(
        app,
        _STACK_NAME,
        stage=_STAGE,
        env=Environment(account=_ACCOUNT, region=_REGION),
    )
    raw = app.synth().get_stack_by_name(_STACK_NAME).template
    return json.loads(json.dumps(raw))


@pytest.fixture(scope="module")
def template() -> dict:
    return _synth_stack()


@pytest.fixture(scope="module")
def template_enabled() -> dict:
    return _synth_stack({"vehicle_snapshot_schedule_enabled": "true"})


def _of_type(t: dict, cfn_type: str) -> dict[str, dict]:
    return {k: v for k, v in t["Resources"].items() if v["Type"] == cfn_type}


def _resolve(node, template: dict | None = None):
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        if set(node) == {"Ref"}:
            ref = node["Ref"]
            if ref == "AWS::Partition":
                return "aws"
            if ref == "AWS::AccountId":
                return _ACCOUNT
            if ref == "AWS::Region":
                return _REGION
            return f"{{Ref:{ref}}}"
        if "Fn::Join" in node:
            sep, parts = node["Fn::Join"]
            return sep.join(_resolve(p, template) for p in parts)
        if "Fn::GetAtt" in node and template is not None:
            logical_id, attr = node["Fn::GetAtt"]
            res = template.get("Resources", {}).get(logical_id, {})
            if attr == "Arn":
                res_type = res.get("Type", "")
                if res_type == "AWS::DynamoDB::Table":
                    table_name = _resolve(
                        res.get("Properties", {}).get("TableName", logical_id), template
                    )
                    return (
                        f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{table_name}"
                    )
            return f"{{GetAtt:{logical_id}.{attr}}}"
        if "Fn::GetAtt" in node:
            return f"{{GetAtt:{node['Fn::GetAtt'][0]}.{node['Fn::GetAtt'][1]}}}"
        return str(node)
    if isinstance(node, list):
        return [_resolve(p, template) for p in node]
    return node


def _all_iam_statements(t: dict) -> list[dict]:
    """Return every IAM statement in the template, from all three channels:
    AWS::IAM::Policy documents, Role inline policies (Properties.Policies[*]),
    and AWS::IAM::RolePolicy resources.
    """
    stmts: list[dict] = []
    for res in _of_type(t, "AWS::IAM::Policy").values():
        doc = res.get("Properties", {}).get("PolicyDocument", {})
        stmts.extend(doc.get("Statement", []))
    for res in _of_type(t, "AWS::IAM::Role").values():
        for pol in res.get("Properties", {}).get("Policies", []):
            doc = pol.get("PolicyDocument", {})
            stmts.extend(doc.get("Statement", []))
    for res in _of_type(t, "AWS::IAM::RolePolicy").values():
        doc = res.get("Properties", {}).get("PolicyDocument", {})
        stmts.extend(doc.get("Statement", []))
    return stmts


def _resources_as_strings(stmt: dict, template: dict | None = None) -> list[str]:
    raw = stmt.get("Resource", [])
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, dict):
        return [_resolve(raw, template)]
    return [_resolve(r, template) if isinstance(r, dict) else r for r in raw]


def _actions_as_set(stmt: dict) -> frozenset[str]:
    a = stmt.get("Action", [])
    if isinstance(a, str):
        a = [a]
    return frozenset(a)


def _events_rules(t: dict) -> dict[str, dict]:
    return _of_type(t, "AWS::Events::Rule")


# ---------------------------------------------------------------------------
# 1 – DynamoDB table properties
# ---------------------------------------------------------------------------

class TestSnapshotTable:

    def _table_props(self, t: dict) -> dict:
        tables = _of_type(t, "AWS::DynamoDB::Table")
        assert tables, "No DynamoDB table found in template"
        # Find the snapshot table by name
        for props in tables.values():
            p = props.get("Properties", {})
            name = _resolve(p.get("TableName", ""))
            if "vehicle-snapshot" in str(name):
                return p
        pytest.fail("No vehicle-snapshot DynamoDB table found")

    def test_billing_mode_is_pay_per_request(self, template: dict) -> None:
        props = self._table_props(template)
        assert props.get("BillingMode") == "PAY_PER_REQUEST"

    def test_pitr_is_enabled(self, template: dict) -> None:
        props = self._table_props(template)
        pitr = props.get("PointInTimeRecoverySpecification", {})
        assert pitr.get("PointInTimeRecoveryEnabled") is True

    def test_encryption_is_aws_managed(self, template: dict) -> None:
        props = self._table_props(template)
        sse = props.get("SSESpecification", {})
        # CDK TableEncryption.AWS_MANAGED emits SSEEnabled=true without SSEType
        # (SSEType defaults to KMS per AWS docs)
        assert sse.get("SSEEnabled") is True
        assert "KMSMasterKeyId" not in sse, "Expected AWS-managed key, not a CMK"

    def test_removal_policy_is_retain(self, template: dict) -> None:
        # CDK emits DeletionPolicy and UpdateReplacePolicy = Retain
        tables = _of_type(template, "AWS::DynamoDB::Table")
        for logical, resource in tables.items():
            if "vehicle-snapshot" in str(_resolve(
                resource.get("Properties", {}).get("TableName", "")
            )):
                assert resource.get("DeletionPolicy") == "Retain", (
                    f"Expected DeletionPolicy=Retain on {logical}"
                )
                break

    def test_no_stream_specification(self, template: dict) -> None:
        props = self._table_props(template)
        assert "StreamSpecification" not in props, (
            "Snapshot table must have no DynamoDB stream"
        )

    def test_partition_key_is_vehicle_id_string(self, template: dict) -> None:
        props = self._table_props(template)
        key_schema = props.get("KeySchema", [])
        attrs = {a["AttributeName"]: a["AttributeType"]
                 for a in props.get("AttributeDefinitions", [])}
        hash_key = next((k for k in key_schema if k["KeyType"] == "HASH"), None)
        assert hash_key is not None, "No HASH key found"
        assert hash_key["AttributeName"] == "vehicleId"
        assert attrs.get("vehicleId") == "S"


# ---------------------------------------------------------------------------
# 2 – Schedule state
# ---------------------------------------------------------------------------

class TestRuleState:

    def test_exactly_one_events_rule(self, template: dict) -> None:
        rules = _events_rules(template)
        assert len(rules) == 1, f"Expected 1 Events::Rule, got {len(rules)}"

    def test_disabled_by_default(self, template: dict) -> None:
        rule_props = next(iter(_events_rules(template).values()))["Properties"]
        assert rule_props.get("State") == "DISABLED", (
            "Schedule must be DISABLED when vehicle_snapshot_schedule_enabled is not set"
        )

    def test_enabled_with_flag(self, template_enabled: dict) -> None:
        rule_props = next(iter(_events_rules(template_enabled).values()))["Properties"]
        assert rule_props.get("State") == "ENABLED"

    def test_cron_is_0730_utc(self, template: dict) -> None:
        rule_props = next(iter(_events_rules(template).values()))["Properties"]
        assert rule_props.get("ScheduleExpression") == _EXPECTED_CRON, (
            f"Expected {_EXPECTED_CRON!r}, got {rule_props.get('ScheduleExpression')!r}"
        )

    def test_cron_unchanged_when_enabled(self, template_enabled: dict) -> None:
        rule_props = next(iter(_events_rules(template_enabled).values()))["Properties"]
        assert rule_props.get("ScheduleExpression") == _EXPECTED_CRON


# ---------------------------------------------------------------------------
# 3 – Alarm actions
# ---------------------------------------------------------------------------

class TestAlarmActions:

    def _alarm_props(self, t: dict, name_fragment: str) -> dict:
        for res in _of_type(t, "AWS::CloudWatch::Alarm").values():
            p = res.get("Properties", {})
            if name_fragment in str(p.get("AlarmName", "")):
                return p
        pytest.fail(f"No CloudWatch alarm containing {name_fragment!r}")

    def _resolved_actions(self, props: dict, key: str) -> list[str]:
        return [_resolve(a) for a in props.get(key, [])]

    def test_errors_alarm_action(self, template: dict) -> None:
        p = self._alarm_props(template, "-errors")
        actions = self._resolved_actions(p, "AlarmActions")
        assert actions == [_TOPIC_ARN], (
            f"errors alarm AlarmActions: expected [{_TOPIC_ARN!r}], got {actions!r}"
        )

    def test_errors_ok_action(self, template: dict) -> None:
        p = self._alarm_props(template, "-errors")
        ok_actions = self._resolved_actions(p, "OKActions")
        assert ok_actions == [_TOPIC_ARN], (
            f"errors alarm OKActions: expected [{_TOPIC_ARN!r}], got {ok_actions!r}"
        )

    def test_invocations_alarm_action(self, template: dict) -> None:
        p = self._alarm_props(template, "-invocations")
        actions = self._resolved_actions(p, "AlarmActions")
        assert actions == [_TOPIC_ARN]

    def test_invocations_ok_action(self, template: dict) -> None:
        p = self._alarm_props(template, "-invocations")
        ok_actions = self._resolved_actions(p, "OKActions")
        assert ok_actions == [_TOPIC_ARN]

    def test_errors_alarm_treat_missing_not_breaching(self, template: dict) -> None:
        p = self._alarm_props(template, "-errors")
        assert p.get("TreatMissingData") == "notBreaching"

    def test_invocations_alarm_treat_missing_breaching(self, template: dict) -> None:
        p = self._alarm_props(template, "-invocations")
        assert p.get("TreatMissingData") == "breaching"


# ---------------------------------------------------------------------------
# 4 – Env key set (exactly 11 keys from the brief)
# ---------------------------------------------------------------------------

class TestEnvKeys:

    def _lambda_env(self, t: dict) -> dict:
        fns = _of_type(t, "AWS::Lambda::Function")
        for props in fns.values():
            p = props.get("Properties", {})
            if "vehicle_snapshot" in str(p.get("Handler", "")):
                env = p.get("Environment", {}).get("Variables", {})
                return env
        pytest.fail("No vehicle-snapshot Lambda function found")

    def test_env_key_set_is_exact(self, template: dict) -> None:
        env = self._lambda_env(template)
        actual_keys = frozenset(env.keys())
        assert actual_keys == _ENV_KEYS, (
            f"Env key mismatch.\n"
            f"  Expected: {sorted(_ENV_KEYS)}\n"
            f"  Actual:   {sorted(actual_keys)}\n"
            f"  Extra:    {sorted(actual_keys - _ENV_KEYS)}\n"
            f"  Missing:  {sorted(_ENV_KEYS - actual_keys)}"
        )

    def test_all_11_env_keys_present(self, template: dict) -> None:
        env = self._lambda_env(template)
        missing = _ENV_KEYS - frozenset(env.keys())
        assert not missing, f"Missing env keys: {sorted(missing)}"


# ---------------------------------------------------------------------------
# 5 – Role statements: no wildcard (except GetDataAccess), no DDB write except
#     BatchWriteItem on snapshot, no action on vehicles except Scan
# ---------------------------------------------------------------------------

class TestRoleStatements:

    def test_no_wildcard_resource_on_ddb_glue_s3(self, template: dict) -> None:
        for stmt in _all_iam_statements(template):
            actions = _actions_as_set(stmt)
            is_ddb = any(a.lower().startswith("dynamodb:") for a in actions)
            is_glue = any(a.lower().startswith("glue:") for a in actions)
            is_s3 = any(a.lower().startswith("s3:") for a in actions)
            if not (is_ddb or is_glue or is_s3):
                continue
            for r in _resources_as_strings(stmt):
                assert r != "*" and not r.endswith(":*"), (
                    f"Wildcard resource on DDB/Glue/S3 statement: {r!r}, "
                    f"actions={sorted(actions)}"
                )

    def test_no_ddb_write_except_batch_write_on_snapshot(self, template: dict) -> None:
        _ALLOWED_WRITES = {"dynamodb:BatchWriteItem"}
        for stmt in _all_iam_statements(template):
            actions = _actions_as_set(stmt)
            write_actions = {
                a for a in actions
                if a.lower().startswith("dynamodb:") and a not in _ALLOWED_WRITES
                and any(verb in a.lower() for verb in ("put", "write", "update", "delete", "create"))
            }
            if not write_actions:
                continue
            for r in _resources_as_strings(stmt):
                pytest.fail(
                    f"DynamoDB write action {write_actions!r} on resource {r!r} — "
                    "only BatchWriteItem on the snapshot table is allowed"
                )

    def test_batch_write_only_on_snapshot_table(self, template: dict) -> None:
        for stmt in _all_iam_statements(template):
            if "dynamodb:BatchWriteItem" not in _actions_as_set(stmt):
                continue
            for r in _resources_as_strings(stmt, template):
                assert "vehicle-snapshot" in r, (
                    f"BatchWriteItem resource {r!r} is not the snapshot table"
                )

    def test_vehicles_table_only_scan(self, template: dict) -> None:
        """No action on the vehicles source table except Scan."""
        for stmt in _all_iam_statements(template):
            actions = _actions_as_set(stmt)
            for r in _resources_as_strings(stmt, template):
                # Match the vehicles SOURCE table (not vehicle-snapshot)
                if "storage-vehicles" in r and "index" not in r and "snapshot" not in r:
                    non_scan = actions - {"dynamodb:Scan"}
                    assert not non_scan, (
                        f"Actions {sorted(non_scan)!r} found on vehicles table {r!r}; "
                        "only dynamodb:Scan is allowed"
                    )

    def test_lake_formation_get_data_access_on_star(self, template: dict) -> None:
        found = False
        for stmt in _all_iam_statements(template):
            if "lakeformation:GetDataAccess" in _actions_as_set(stmt):
                resources = _resources_as_strings(stmt)
                assert resources == ["*"], (
                    f"lakeformation:GetDataAccess resource must be ['*'], got {resources!r}"
                )
                found = True
        assert found, "No lakeformation:GetDataAccess statement found"

    def test_no_role_name(self, template: dict) -> None:
        """CDK should generate the role name; never pin it."""
        for res in _of_type(template, "AWS::IAM::Role").values():
            p = res.get("Properties", {})
            assert "RoleName" not in p, (
                f"IAM role has a RoleName={p['RoleName']!r}; must be CDK-generated"
            )


# ---------------------------------------------------------------------------
# 6 – Glue resources = catalog + 7 databases + 14 tables by ADP_READ_OBJECTS
# ---------------------------------------------------------------------------

class TestGlueResources:

    def _glue_resources(self, t: dict) -> list[str]:
        resources: list[str] = []
        for stmt in _all_iam_statements(t):
            if any(a.lower().startswith("glue:") for a in _actions_as_set(stmt)):
                resources.extend(_resources_as_strings(stmt))
        return resources

    def test_glue_resources_no_wildcard(self, template: dict) -> None:
        for r in self._glue_resources(template):
            assert "*" not in r, f"Wildcard in Glue resource: {r!r}"

    def test_glue_contains_catalog(self, template: dict) -> None:
        catalog_arn = f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:catalog"
        assert catalog_arn in self._glue_resources(template), (
            f"Catalog ARN {catalog_arn!r} not in Glue resources"
        )

    def test_glue_databases_are_exact_set(self, template: dict) -> None:
        expected_dbs = {
            f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:database/adp_{_STAGE}_{db}"
            for db in _ADP_READ_DATABASES
        }
        actual_dbs = {r for r in self._glue_resources(template) if ":database/" in r}
        assert actual_dbs == expected_dbs, (
            f"Glue database set mismatch.\n"
            f"  Extra: {sorted(actual_dbs - expected_dbs)}\n"
            f"  Missing: {sorted(expected_dbs - actual_dbs)}"
        )

    def test_glue_tables_are_exact_set(self, template: dict) -> None:
        expected_tables = {
            f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:table/adp_{_STAGE}_{db}/{tbl}"
            for obj in _ADP_READ_OBJECTS
            for db, tbl in [obj.split(".", 1)]
        }
        actual_tables = {r for r in self._glue_resources(template) if ":table/" in r}
        assert actual_tables == expected_tables, (
            f"Glue table set mismatch.\n"
            f"  Extra: {sorted(actual_tables - expected_tables)}\n"
            f"  Missing: {sorted(expected_tables - actual_tables)}"
        )

    def test_glue_has_16_tables(self, template: dict) -> None:
        actual_tables = [r for r in self._glue_resources(template) if ":table/" in r]
        assert len(actual_tables) == 14, (
            f"Expected 14 Glue table ARNs, got {len(actual_tables)}"
        )

    def test_glue_has_7_databases(self, template: dict) -> None:
        actual_dbs = [r for r in self._glue_resources(template) if ":database/" in r]
        assert len(actual_dbs) == 7, (
            f"Expected 7 Glue database ARNs, got {len(actual_dbs)}"
        )


# ---------------------------------------------------------------------------
# 7 – Bundle: exactly 4 files, handler path exists
# ---------------------------------------------------------------------------

class TestBundle:

    def _bundle_root(self) -> Path:
        """Return the .build/vehicle_snapshot directory, building it if needed.

        S6: does NOT rely on the template fixture having already run synth.
        """
        try:
            from stacks.vehicle_snapshot_stack import _bundle_lambda
        except ImportError as exc:
            pytest.skip(f"aws_cdk unavailable: {exc}")
        return Path(_bundle_lambda())

    def test_bundle_has_exactly_four_source_files(self) -> None:
        root = self._bundle_root()
        # Collect all .py files in the bundle, excluding __pycache__
        py_files = [
            f.relative_to(root).as_posix()
            for f in root.rglob("*.py")
            if "__pycache__" not in f.parts
        ]
        expected = {
            "services/vehicle_snapshot/__init__.py",
            "services/vehicle_snapshot/derive.py",
            "services/vehicle_snapshot/job.py",
            "fi_action_queue.py",
        }
        actual = set(py_files)
        assert actual == expected, (
            f"Bundle .py files mismatch.\n"
            f"  Expected: {sorted(expected)}\n"
            f"  Actual:   {sorted(actual)}"
        )

    def test_handler_file_exists_in_bundle(self) -> None:
        root = self._bundle_root()
        handler_file = root / "services" / "vehicle_snapshot" / "job.py"
        assert handler_file.is_file(), (
            f"Handler file {handler_file} not found in bundle"
        )

    def test_fi_action_queue_at_root(self) -> None:
        root = self._bundle_root()
        assert (root / "fi_action_queue.py").is_file(), (
            "fi_action_queue.py must be at the bundle root (importable as 'fi_action_queue')"
        )


# ---------------------------------------------------------------------------
# 9 – Lockstep: ADP SNAPSHOT_GRANT_OBJECTS == ADP_READ_OBJECTS
# ---------------------------------------------------------------------------

def test_adp_lockstep_snapshot_grant_objects() -> None:
    """If the ADP checkout is reachable, its SNAPSHOT_GRANT_OBJECTS == ADP_READ_OBJECTS.

    The ADP checkout is at ADP_REPO_ROOT (default ~/automotive-data-platform-on-aws).
    If the grants stack file is absent, pytest.skip so the test is not required in a
    CMS-only checkout.

    Mutation guard: adding an entry to ADP_READ_OBJECTS without updating
    SNAPSHOT_GRANT_OBJECTS fails here, and vice versa.
    """
    import importlib.util

    adp_root = Path(os.environ.get("ADP_REPO_ROOT", Path.home() / "automotive-data-platform-on-aws"))
    grants_file = adp_root / "platform-foundation" / "stacks" / "optional" / "cms_vehicle_snapshot_grants_stack.py"

    if not grants_file.is_file():
        pytest.skip(
            f"ADP grants stack not found at {grants_file}. "
            "Set ADP_REPO_ROOT or build lane G first."
        )

    # Read the constant from the source with ast, not by importing it: the ADP module
    # imports ADP's own `stacks` package, which collides with CMS's `stacks` here.
    import ast
    tree = ast.parse(grants_file.read_text())
    adp_objects = None
    for node in tree.body:
        targets = (node.targets if isinstance(node, ast.Assign)
                   else [node.target] if isinstance(node, ast.AnnAssign) else [])
        if any(isinstance(t, ast.Name) and t.id == "SNAPSHOT_GRANT_OBJECTS" for t in targets):
            adp_objects = ast.literal_eval(node.value)
    assert adp_objects is not None, (
        f"cms_vehicle_snapshot_grants_stack.py has no SNAPSHOT_GRANT_OBJECTS constant"
    )

    from stacks.vehicle_snapshot_stack import ADP_READ_OBJECTS as cms_objects
    assert tuple(sorted(adp_objects)) == cms_objects, (
        f"ADP SNAPSHOT_GRANT_OBJECTS and CMS ADP_READ_OBJECTS are out of sync.\n"
        f"  ADP: {sorted(adp_objects)}\n"
        f"  CMS: {list(cms_objects)}"
    )

# ===========================================================================
# Fix Group 1 additions (review cycle 1)
# ===========================================================================

# ---------------------------------------------------------------------------
# Helpers for C2 (comprehensive IAM statement comparison)
# ---------------------------------------------------------------------------

def _normalize_cond(cond: dict, template: dict | None = None) -> dict:
    """Normalize a Condition dict for order-independent comparison.

    Sorts list values; resolves any CloudFormation intrinsic dict values.
    """
    out: dict = {}
    for op, kv in cond.items():
        out[op] = {}
        for k, v in kv.items():
            if isinstance(v, list):
                out[op][k] = sorted(
                    _resolve(item, template) if isinstance(item, dict) else item
                    for item in v
                )
            elif isinstance(v, dict):
                out[op][k] = _resolve(v, template)
            else:
                out[op][k] = v
    return out


def _stmt_map(t: dict) -> dict[str, dict]:
    """Sid → {actions: frozenset, resources: sorted list, conditions: normalized}.
    Reads all statements from AWS::IAM::Policy resources, Role inline policies
    (Properties.Policies[*]), and AWS::IAM::RolePolicy resources."""
    result: dict[str, dict] = {}
    for stmt in _all_iam_statements(t):
        sid = stmt.get("Sid")
        if not sid:
            continue
        result[sid] = {
            "actions": _actions_as_set(stmt),
            "resources": sorted(_resources_as_strings(stmt, t)),
            "conditions": _normalize_cond(stmt.get("Condition", {}), t),
        }
    return result


# C2: independent restatement of every expected IAM statement.  Covers all three
# channels: AWS::IAM::Policy, Role inline policies (Properties.Policies[*]), and
# AWS::IAM::RolePolicy.  Sid → exact Action set, exact resolved Resource list,
# exact Condition.  Any added statement, widened resource, dropped condition, or
# extra action fails.
_EXPECTED_STMTS: dict[str, dict] = {
    "DDBScanSources": {
        "actions": frozenset({"dynamodb:Scan"}),
        "resources": sorted([
            f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-storage-vehicles",
            f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-storage-service-history",
            f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/dms-{_STAGE}-repair-orders",
        ]),
        "conditions": {},
    },
    "DDBQueryAvxByFleet": {
        "actions": frozenset({"dynamodb:Query"}),
        "resources": sorted([
            f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/vsa-{_STAGE}-avx-findings/index/by_fleet",
            f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/vsa-{_STAGE}-avx-actions/index/by_fleet",
        ]),
        "conditions": {},
    },
    "DDBBatchWriteSnapshot": {
        "actions": frozenset({"dynamodb:BatchWriteItem"}),
        "resources": [
            f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-storage-vehicle-snapshot"
        ],
        "conditions": {},
    },
    "AthenaQueryExecution": {
        "actions": frozenset({
            "athena:StartQueryExecution",
            "athena:GetQueryExecution",
            "athena:GetQueryResults",
            "athena:StopQueryExecution",
        }),
        "resources": [f"arn:aws:athena:{_ADP_REGION}:{_ACCOUNT}:workgroup/{_WORKGROUP}"],
        "conditions": {},
    },
    "AthenaResultsS3RW": {
        "actions": frozenset({"s3:PutObject", "s3:GetObject"}),
        "resources": [f"arn:aws:s3:::{_RESULTS_BUCKET}/{_RESULTS_PREFIX}*"],
        "conditions": {},
    },
    "AthenaResultsBucketLocation": {
        "actions": frozenset({"s3:GetBucketLocation"}),
        "resources": [f"arn:aws:s3:::{_RESULTS_BUCKET}"],
        "conditions": {},
    },
    "AthenaResultsBucketList": {
        "actions": frozenset({"s3:ListBucket"}),
        "resources": [f"arn:aws:s3:::{_RESULTS_BUCKET}"],
        "conditions": {"StringLike": {"s3:prefix": sorted([
            _RESULTS_PREFIX, f"{_RESULTS_PREFIX}*",
        ])}},
    },
    "AdpLakeGetObject": {
        "actions": frozenset({"s3:GetObject"}),
        "resources": sorted([
            f"arn:aws:s3:::{_LAKE_BUCKET}/{loc}/*" for loc in _ADP_DATA_LOCATIONS
        ]),
        "conditions": {},
    },
    "AdpLakeListBucket": {
        "actions": frozenset({"s3:ListBucket"}),
        "resources": [f"arn:aws:s3:::{_LAKE_BUCKET}"],
        "conditions": {"StringLike": {"s3:prefix": sorted([
            p
            for loc in _ADP_DATA_LOCATIONS
            for p in (loc, f"{loc}/*")
        ])}},
    },
    "AdpLakeBucketLocation": {
        "actions": frozenset({"s3:GetBucketLocation"}),
        "resources": [f"arn:aws:s3:::{_LAKE_BUCKET}"],
        "conditions": {},
    },
    "AdpLakeKmsDecrypt": {
        "actions": frozenset({"kms:Decrypt", "kms:DescribeKey"}),
        "resources": [f"arn:aws:kms:{_ADP_REGION}:{_ACCOUNT}:key/*"],
        "conditions": {"StringEquals": {
            "kms:ViaService": f"s3.{_ADP_REGION}.amazonaws.com",
        }},
    },
    "GlueAdpMetadata": {
        "actions": frozenset({"glue:GetDatabase", "glue:GetTable", "glue:GetPartitions"}),
        "resources": sorted([
            f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:catalog",
            *[
                f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:database/adp_{_STAGE}_{db}"
                for db in _ADP_READ_DATABASES
            ],
            *[
                f"arn:aws:glue:{_ADP_REGION}:{_ACCOUNT}:table/adp_{_STAGE}_{db}/{tbl}"
                for obj in _ADP_READ_OBJECTS
                for db, tbl in [obj.split(".", 1)]
            ],
        ]),
        "conditions": {},
    },
    "LakeFormationGetDataAccess": {
        "actions": frozenset({"lakeformation:GetDataAccess"}),
        "resources": ["*"],
        "conditions": {},
    },
    # C1: KMS decrypt for DMS CMK, scoped to DynamoDB ViaService + CMK alias.
    # Fixes: dms-{stage}-repair-orders is CMK-encrypted; deployed runs fail
    # with AccessDeniedException on every Scan without this statement.
    "DmsTableKmsDecrypt": {
        "actions": frozenset({"kms:Decrypt", "kms:DescribeKey"}),
        "resources": [f"arn:aws:kms:{_REGION}:{_ACCOUNT}:key/*"],
        "conditions": {
            "StringEquals": {
                "kms:ViaService": f"dynamodb.{_REGION}.amazonaws.com",
            },
            "ForAnyValue:StringEquals": {
                "kms:ResourceAliases": [f"alias/dms-{_STAGE}-storage"],
            },
        },
    },
}


# ---------------------------------------------------------------------------
# 10 – Comprehensive IAM inline policy set (C2)
# ---------------------------------------------------------------------------

class TestRoleStatementsFull:
    """Pins the complete IAM surface: Sid set, action set, resolved resources,
    conditions across all three channels (AWS::IAM::Policy, Role inline policies,
    AWS::IAM::RolePolicy).  Any added statement, widened resource, dropped
    condition, or extra action fails.  Catches review-cycle-1 survivors S1–S5
    and C1 (drop-DmsTableKmsDecrypt); S15c, S15c2, S15f via the extended
    statement collector and the type allowlist.
    """

    def test_role_statements_equal_expected_set(self, template: dict) -> None:
        actual = _stmt_map(template)

        # Sid sets must match exactly.
        assert set(actual.keys()) == set(_EXPECTED_STMTS.keys()), (
            f"IAM Sid set mismatch.\n"
            f"  Extra:   {sorted(set(actual) - set(_EXPECTED_STMTS))}\n"
            f"  Missing: {sorted(set(_EXPECTED_STMTS) - set(actual))}"
        )

        # Per-Sid: actions, resources, conditions must all match exactly.
        failures: list[str] = []
        for sid, exp in _EXPECTED_STMTS.items():
            act = actual[sid]
            if act["actions"] != exp["actions"]:
                failures.append(
                    f"  [{sid}] actions: expected {sorted(exp['actions'])!r}, "
                    f"got {sorted(act['actions'])!r}"
                )
            if act["resources"] != exp["resources"]:
                failures.append(
                    f"  [{sid}] resources:\n"
                    f"    expected {exp['resources']!r}\n"
                    f"    got      {act['resources']!r}"
                )
            if act["conditions"] != exp["conditions"]:
                failures.append(
                    f"  [{sid}] conditions:\n"
                    f"    expected {exp['conditions']!r}\n"
                    f"    got      {act['conditions']!r}"
                )
        assert not failures, "IAM statement mismatches:\n" + "\n".join(failures)

    def test_managed_policy_attachment(self, template: dict) -> None:
        """Exactly AWSLambdaBasicExecutionRole attached; no other managed policies."""
        actual_mpas: set[str] = set()
        for res in _of_type(template, "AWS::IAM::Role").values():
            for arn in res.get("Properties", {}).get("ManagedPolicyArns", []):
                actual_mpas.add(_resolve(arn, template))
        expected = {"arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"}
        assert actual_mpas == expected, (
            f"Managed policies: expected {expected!r}, got {actual_mpas!r}"
        )

    def test_no_sid_less_statements(self, template: dict) -> None:
        """Every statement in every IAM channel must have a Sid.

        Channels: AWS::IAM::Policy resources, Role inline policies
        (Properties.Policies[*]), and AWS::IAM::RolePolicy resources.
        CDK grant helpers (e.g. table.grant_read_data, bucket.grant_read) and
        iam.PolicyStatement without sid= add Sid-less statements that bypass
        test_role_statements_equal_expected_set.  Any such statement is an
        untested, unreviewed addition to the role.
        Catches S15 (Sid-less s3:GetObject on lake PII prefix), S15b
        (snapshot_table.grant_read_data(role)), and S15c2 (Role inline policy,
        no Sid).
        """
        sid_less = [
            stmt for stmt in _all_iam_statements(template)
            if not stmt.get("Sid")
        ]
        assert not sid_less, (
            f"Found {len(sid_less)} statement(s) without a Sid in IAM resources "
            f"(AWS::IAM::Policy, Role inline policies, AWS::IAM::RolePolicy) — "
            f"every statement must have a Sid so the full-pin test covers it:\n"
            + "\n".join(f"  {s}" for s in sid_less)
        )

    def test_exactly_14_statements(self, template: dict) -> None:
        """Exactly 14 inline policy statements on the role.

        Any added statement (even with a Sid) shifts the count and fails here,
        prompting a review of what was added.
        """
        stmts = _all_iam_statements(template)
        assert len(stmts) == 14, (
            f"Expected 14 IAM Policy statements, got {len(stmts)}.  "
            f"Sids present: {sorted(s.get('Sid', '<no-sid>') for s in stmts)}"
        )

    def test_iam_resource_type_allowlist(self, template: dict) -> None:
        """Template's AWS::IAM::* resource types must be exactly one Role and one Policy;
        the Role must have no Policies key.

        Allowlist replaces the previous ManagedPolicy denylist.  Catches:
        - AWS::IAM::ManagedPolicy (S15e: iam.ManagedPolicy(roles=[role]))
        - AWS::IAM::RolePolicy   (S15f: iam.CfnRolePolicy on the role)
        - any other unexpected IAM resource type
        - Role inline policies   (S15c, S15c2: iam.Role(inline_policies={...}))
          via the Policies-key check.
        """
        iam_resources: dict[str, list[str]] = {}
        for name, res in template.get("Resources", {}).items():
            rtype = res.get("Type", "")
            if rtype.startswith("AWS::IAM::"):
                iam_resources.setdefault(rtype, []).append(name)
        expected_types = {"AWS::IAM::Role", "AWS::IAM::Policy"}
        assert set(iam_resources.keys()) == expected_types, (
            f"AWS::IAM::* resource types must be exactly {expected_types}.\n"
            f"  Extra:   {sorted(set(iam_resources) - expected_types)}\n"
            f"  Missing: {sorted(expected_types - set(iam_resources))}"
        )
        assert len(iam_resources["AWS::IAM::Role"]) == 1, (
            f"Expected exactly 1 AWS::IAM::Role, got {iam_resources['AWS::IAM::Role']}"
        )
        assert len(iam_resources["AWS::IAM::Policy"]) == 1, (
            f"Expected exactly 1 AWS::IAM::Policy, got {iam_resources['AWS::IAM::Policy']}"
        )
        role_name = iam_resources["AWS::IAM::Role"][0]
        role_props = template["Resources"][role_name].get("Properties", {})
        assert "Policies" not in role_props, (
            f"AWS::IAM::Role {role_name!r} has a Policies key (inline policies); "
            f"all statements must go through the AWS::IAM::Policy resource."
        )

# ---------------------------------------------------------------------------
# 11 – Alarm trigger properties (W8)
# ---------------------------------------------------------------------------

class TestAlarmTrigger:
    """Pins the metric, statistic, period, comparison, threshold and
    evaluation config for both alarms — catching S13 (threshold 1→100).
    """

    def _alarm_props(self, t: dict, name_fragment: str) -> dict:
        for res in _of_type(t, "AWS::CloudWatch::Alarm").values():
            p = res.get("Properties", {})
            if name_fragment in str(p.get("AlarmName", "")):
                return p
        pytest.fail(f"No CloudWatch alarm containing {name_fragment!r}")

    # errors alarm
    def test_errors_alarm_metric_name(self, template: dict) -> None:
        p = self._alarm_props(template, "-errors")
        assert p.get("MetricName") == "Errors"

    def test_errors_alarm_statistic(self, template: dict) -> None:
        p = self._alarm_props(template, "-errors")
        assert p.get("Statistic") == "Sum"

    def test_errors_alarm_period(self, template: dict) -> None:
        p = self._alarm_props(template, "-errors")
        assert p.get("Period") == 3600, (
            f"errors alarm Period: expected 3600, got {p.get('Period')!r}"
        )

    def test_errors_alarm_comparison_operator(self, template: dict) -> None:
        p = self._alarm_props(template, "-errors")
        assert p.get("ComparisonOperator") == "GreaterThanOrEqualToThreshold"

    def test_errors_alarm_threshold(self, template: dict) -> None:
        """S13: threshold 1 → 100 must fail here."""
        p = self._alarm_props(template, "-errors")
        assert p.get("Threshold") == 1, (
            f"errors alarm Threshold: expected 1, got {p.get('Threshold')!r}"
        )

    def test_errors_alarm_evaluation_periods(self, template: dict) -> None:
        p = self._alarm_props(template, "-errors")
        assert p.get("EvaluationPeriods") == 1

    def test_errors_alarm_datapoints_to_alarm(self, template: dict) -> None:
        p = self._alarm_props(template, "-errors")
        assert p.get("DatapointsToAlarm") == 1

    # invocations alarm
    def test_invocations_alarm_comparison_operator(self, template: dict) -> None:
        p = self._alarm_props(template, "-invocations")
        assert p.get("ComparisonOperator") == "LessThanThreshold"

    def test_invocations_alarm_threshold(self, template: dict) -> None:
        p = self._alarm_props(template, "-invocations")
        assert p.get("Threshold") == 1

    def test_invocations_alarm_fill_expression(self, template: dict) -> None:
        """FILL(m, 0) expression present; underlying metric Period == 90000 s (25 h)."""
        p = self._alarm_props(template, "-invocations")
        metrics = p.get("Metrics", [])
        assert metrics, "invocations alarm must use Metrics (MathExpression)"
        exprs = [m["Expression"] for m in metrics if "Expression" in m]
        assert "FILL(m, 0)" in exprs, (
            f"Expected Expression='FILL(m, 0)' in Metrics, got {exprs!r}"
        )
        # CDK emits Period on MetricStat entries (not on the Expression entry).
        periods = [
            m["MetricStat"]["Period"]
            for m in metrics
            if "MetricStat" in m
        ]
        assert periods and all(period == 90000 for period in periods), (
            f"invocations metric Period: expected [90000], got {periods!r}"
        )

    def test_invocations_alarm_metric_stat(self, template: dict) -> None:
        """S17: pin Namespace, MetricName, Stat and FunctionName dimension.

        S17 mutation (fn.metric_invocations → fn.metric_errors) changes
        MetricName from 'Invocations' to 'Errors' — caught here.
        """
        p = self._alarm_props(template, "-invocations")
        metrics = p.get("Metrics", [])
        metric_stat_entries = [m for m in metrics if "MetricStat" in m]
        assert metric_stat_entries, (
            "invocations alarm must contain a MetricStat entry in Metrics"
        )
        ms = metric_stat_entries[0]["MetricStat"]
        metric = ms.get("Metric", {})

        assert metric.get("Namespace") == "AWS/Lambda", (
            f"invocations MetricStat Namespace: expected 'AWS/Lambda', "
            f"got {metric.get('Namespace')!r}"
        )
        assert metric.get("MetricName") == "Invocations", (
            f"invocations MetricStat MetricName: expected 'Invocations', "
            f"got {metric.get('MetricName')!r}"
        )
        assert ms.get("Stat") == "Sum", (
            f"invocations MetricStat Stat: expected 'Sum', got {ms.get('Stat')!r}"
        )
        # FunctionName dimension must reference a Lambda function.
        dims = metric.get("Dimensions", [])
        fn_dims = [d for d in dims if d.get("Name") == "FunctionName"]
        assert fn_dims, (
            f"invocations MetricStat must have a FunctionName dimension, "
            f"got {dims!r}"
        )
        # The Value should be a Ref pointing to an AWS::Lambda::Function resource.
        value = fn_dims[0].get("Value", {})
        assert isinstance(value, dict) and "Ref" in value, (
            f"FunctionName dimension Value should be a Ref, got {value!r}"
        )
        logical_id = value["Ref"]
        res_type = template.get("Resources", {}).get(logical_id, {}).get("Type")
        assert res_type == "AWS::Lambda::Function", (
            f"FunctionName dimension Ref {logical_id!r} points at {res_type!r}, "
            f"not AWS::Lambda::Function"
        )

# ---------------------------------------------------------------------------
# 12 – CfnOutput SnapshotRoleArn (S4)
# ---------------------------------------------------------------------------

def test_snapshot_role_arn_output(template: dict) -> None:
    """SnapshotRoleArn output exists and its Value is a GetAtt on an IAM::Role.

    ADP's cms_vehicle_snapshot_grants_stack reads this as cmsSnapshotRoleArn.
    """
    outputs = template.get("Outputs", {})
    assert "SnapshotRoleArn" in outputs, (
        f"CfnOutput 'SnapshotRoleArn' not found. Outputs: {sorted(outputs)}"
    )
    value_node = outputs["SnapshotRoleArn"].get("Value", {})
    # Value is Fn::GetAtt pointing at an IAM::Role resource.
    assert isinstance(value_node, dict) and "Fn::GetAtt" in value_node, (
        f"SnapshotRoleArn Value is not a Fn::GetAtt: {value_node!r}"
    )
    logical_id, attr = value_node["Fn::GetAtt"]
    assert attr == "Arn"
    res = template.get("Resources", {}).get(logical_id, {})
    assert res.get("Type") == "AWS::IAM::Role", (
        f"SnapshotRoleArn GetAtt targets {res.get('Type')!r}, not AWS::IAM::Role"
    )

# ---------------------------------------------------------------------------
# 13 – add_vehicle_snapshot_stack function + AST gate (W6)
# ---------------------------------------------------------------------------

class TestAppContextGateFunction:
    """Tests for the add_vehicle_snapshot_stack() module-level function.

    Replaces the inline if-block in app.py with a function that reads
    the vehicle_snapshot context key itself.  Calling the function directly
    means S11 (rename context key in function) fails test_returns_stack_with_flag,
    and S12 (remove gate from function) fails test_returns_none_without_flag.
    """

    def test_returns_none_without_flag(self) -> None:
        try:
            from aws_cdk import App, Environment
            from stacks.vehicle_snapshot_stack import add_vehicle_snapshot_stack
        except ImportError as exc:
            pytest.skip(f"aws_cdk or add_vehicle_snapshot_stack unavailable: {exc}")
        app = App()  # no vehicle_snapshot context key
        result = add_vehicle_snapshot_stack(
            app, "cms-staging", "staging",
            Environment(account=_ACCOUNT, region=_REGION),
        )
        assert result is None, (
            f"Expected None without vehicle_snapshot context, "
            f"got {type(result).__name__!r}"
        )

    def test_returns_stack_with_flag_true(self) -> None:
        try:
            from aws_cdk import App, Environment
            from stacks.vehicle_snapshot_stack import (
                add_vehicle_snapshot_stack, VehicleSnapshotStack,
            )
        except ImportError as exc:
            pytest.skip(f"aws_cdk or add_vehicle_snapshot_stack unavailable: {exc}")
        app = App(context={"vehicle_snapshot": "true"})
        result = add_vehicle_snapshot_stack(
            app, "cms-staging", "staging",
            Environment(account=_ACCOUNT, region=_REGION),
        )
        assert isinstance(result, VehicleSnapshotStack), (
            f"Expected VehicleSnapshotStack with vehicle_snapshot=true, "
            f"got {type(result).__name__!r}"
        )

    def test_app_py_calls_fn_once_at_module_level(self) -> None:
        """AST: app.py calls add_vehicle_snapshot_stack exactly once at module
        level, and the call appears before app.synth().

        S16: moving the call after app.synth() means the stack is synthesized
        before being registered — caught by the before-synth assertion below.
        The gate lives inside the function, so S11/S12 are caught by the other
        tests in this class.
        """
        import ast as _ast
        app_py = _DEPLOYMENT / "app.py"
        tree = _ast.parse(app_py.read_text())

        snapshot_lines: list[int] = []
        synth_lines: list[int] = []

        for node in tree.body:
            for call_node in _ast.walk(node):
                if not isinstance(call_node, _ast.Call):
                    continue
                func = call_node.func
                name = (
                    func.id if isinstance(func, _ast.Name) else
                    func.attr if isinstance(func, _ast.Attribute) else ""
                )
                if name == "add_vehicle_snapshot_stack":
                    if isinstance(node, (_ast.Assign, _ast.AugAssign, _ast.Expr)):
                        snapshot_lines.append(node.lineno)
                # Detect app.synth() — an Attr call "synth" on any name
                if name == "synth":
                    if isinstance(node, (_ast.Assign, _ast.AugAssign, _ast.Expr)):
                        synth_lines.append(node.lineno)

        assert len(snapshot_lines) == 1, (
            f"Expected exactly 1 module-level call to add_vehicle_snapshot_stack "
            f"in app.py, found {len(snapshot_lines)}.  The gate must be inside the function."
        )
        assert synth_lines, (
            "app.synth() call not found at module level in app.py"
        )
        synth_line = min(synth_lines)  # first synth call
        snapshot_line = snapshot_lines[0]
        assert snapshot_line < synth_line, (
            f"add_vehicle_snapshot_stack (line {snapshot_line}) must be called "
            f"before app.synth() (line {synth_line}) so the stack is registered "
            f"before synthesis — S16 (call moved after synth) must fail here."
        )

# ---------------------------------------------------------------------------
# 14 – Subprocess bundle isolation test (S6)
# ---------------------------------------------------------------------------

def test_bundle_imports_bundled_fi_action_queue() -> None:
    """S6: with only the bundle root on sys.path, job._fiq.__file__ is the
    bundled copy of fi_action_queue.py (not the repo module at
    modules/cms_ui/source/handlers/main_api/fi_action_queue.py).

    Uses python -I (isolated mode) so site-packages are excluded, and sets
    PYTHONPATH to the bundle root only.  The test catches the case where the
    repo-path fallback in job.py fires in a deployed context.
    """
    import subprocess as _subprocess

    try:
        from stacks.vehicle_snapshot_stack import _bundle_lambda
    except ImportError as exc:
        pytest.skip(f"aws_cdk unavailable: {exc}")

    bundle_root = Path(_bundle_lambda())

    code = (
        "import sys; "
        "sys.path.insert(0, sys.argv[1]); "
        "from services.vehicle_snapshot import job; "
        "fiq_file = job._fiq.__file__; "
        "assert fiq_file.startswith(sys.argv[1]), "
        "f'_fiq.__file__ {fiq_file!r} is not inside bundle root {sys.argv[1]!r}'"
    )
    result = _subprocess.run(
        [sys.executable, "-I", "-c", code, str(bundle_root)],
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert result.returncode == 0, (
        f"Bundle import check failed:\n"
        f"  stdout: {result.stdout!r}\n"
        f"  stderr: {result.stderr[-800:]!r}"
    )
