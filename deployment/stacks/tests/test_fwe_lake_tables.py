"""Synth tests for FweLakeTables construct — task T2.3 (spec 2026-12-01-fwe-every-sample-stored).

Run from deployment/:
  ~/connected-mobility-guidance-on-aws/deployment/.venv/bin/python -m pytest \
      stacks/tests/test_fwe_lake_tables.py -q

Mutation log — original T2.3 mutations:

  M-T1 (OpenTableFormatInput inside TableInput):
    In fwe_lake_tables.py, change how the custom resource is configured — no
    constructor-level change here, but mutating handler.py to nest
    OpenTableFormatInput inside TableInput causes the ParamValidator test in
    test_handler.py to fail. This test file asserts the CloudFormation template
    for the CustomResource and 9 optimizers, which are distinct; the handler-
    level mutation is recorded in test_handler.py.

  M-T2 (optimizer role resource widened to "*"):
    In _make_optimizer_role(), replace scoped S3 resources with ["*"].
    → test_optimizer_role_s3_resources_are_scoped FAIL ✓ caught

  M-T3 (wrong partition field name in a CloudFormation property check):
    In _make_errors_table() inside handler.py, change partition field name
    "received_time_day" to "received_day".
    → test_handler.py::TestTableDefinitions::test_errors_table_partition_field_name
      FAIL ✓ caught (guard lives in handler tests, referenced here for completeness)

  M-T4 (optimizer role action set widened):
    Remove "glue:GetDatabase" from the optimizer role policy.
    → test_optimizer_role_glue_actions_scoped FAIL ✓ caught

  M-T5 (compaction strategy not set via override):
    Remove the add_property_override() call for CompactionConfiguration.Strategy.
    → test_compaction_strategy_is_sort FAIL ✓ caught

  M-T6 (retention days set to 90 instead of 7):
    Change snapshot_retention_period_in_days=90.
    → test_retention_optimizer_7_days FAIL ✓ caught

  M-T7 (orphan days set to 30 instead of 3):
    Change orphan_file_retention_period_in_days=30.
    → test_orphan_optimizer_3_days FAIL ✓ caught

Mutation log — F5.1 mutations (new):

  F5.1-M1 (bare CustomResource instead of Provider):
    In fwe_lake_tables.py, replace provider.service_token with
    handler_fn.function_arn (remove cr.Provider, go back to bare CustomResource).
    → test_service_token_is_provider_not_handler FAIL ✓ caught
    Explanation: with the bare service token, the ServiceToken in the template is
    a Fn::GetAtt of the handler Lambda, not the Provider framework Lambda.

  F5.1-M2 (lowercase "strategy" instead of PascalCase "Strategy"):
    In fwe_lake_tables.py, change ".IcebergConfiguration.Strategy" back to
    ".IcebergConfiguration.strategy" (lowercase).
    → test_compaction_strategy_key_is_pascalcase FAIL ✓ caught
    (The original test_compaction_strategy_is_sort checks the value "sort";
    the new test checks the key casing.)

  F5.1-M4 (hardcoded "arn:aws" partition):
    In _make_optimizer_role()/_make_handler_role(), change stack.partition back
    to the literal "aws" (or just drop the variable and use "arn:aws:glue:...").
    → test_no_hardcoded_arn_partition FAIL ✓ caught
    Explanation: stack.partition produces {"Ref": "AWS::Partition"} in the
    template (a Fn::Join token); "arn:aws" hardcoded appears as a plain string.

Mutation log — F6.1 mutations (new):

  OPT-GLUE-STAR (optimizer Glue table statement widened to "*"):
    In _make_optimizer_role(), change resources=table_arns + [database_arn, catalog_arn]
    back to resources=["*"].
    → test_optimizer_role_glue_resources_exact FAIL ✓ caught
    Explanation: resources=["*"] makes the Glue actions global; exact-set assertion
    fails because "*" is not in the expected set.

  OPT-KMS-STAR (optimizer KMS statement widened to "*"):
    In _make_optimizer_role(), change resources=[key.key_arn] back to resources=["*"].
    → test_optimizer_role_kms_resource_not_star FAIL ✓ caught
    Explanation: the template has a plain "*" instead of a Fn::Join token;
    the test checks for "*" explicitly.

  LF-REMOVED (lakeformation:GetDataAccess removed — now expected):
    Confirmed removed.  The old test_optimizer_role_lakeformation_action_present is
    replaced with test_optimizer_role_has_no_lakeformation_action to enforce absence.
    → test_optimizer_role_has_no_lakeformation_action FAIL ✓ if LF is re-added.

  OPT-ROLE-DEP (optimizer dependency on role removed):
    In _add_optimizers(), remove optimizer.node.add_dependency(self.optimizer_role).
    → test_all_optimizers_depend_on_role FAIL ✓ caught
    Explanation: optimizers no longer carry the role logical ID in DependsOn.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

# ── Path bootstrap ────────────────────────────────────────────────────────────
_HERE = Path(__file__).resolve().parent    # deployment/stacks/tests/
_STACKS = _HERE.parent                     # deployment/stacks/
_DEPLOYMENT = _STACKS.parent               # deployment/

for _p in (str(_DEPLOYMENT), str(_STACKS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"

_TABLE_NAMES = {"signal_samples", "location_samples", "sample_errors", "active_dtc_snapshots"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _resources(t: dict, kind: str) -> dict:
    return {k: v for k, v in t.get("Resources", {}).items() if v["Type"] == kind}


def _find_all(t: dict, kind: str) -> list[dict]:
    return list(_resources(t, kind).values())


def _get_statements_for_role(template: dict, role_key: str) -> list[dict]:
    """Return all IAM PolicyStatement dicts for the named logical role resource.

    Looks at the role's inline policies as rendered by CDK (aws-iam PolicyStatements
    appear in the role resource's Properties.Policies list).
    """
    roles = _resources(template, "AWS::IAM::Role")
    if role_key not in roles:
        return []
    policies = roles[role_key].get("Properties", {}).get("Policies", [])
    stmts = []
    for pol in policies:
        for stmt in pol.get("PolicyDocument", {}).get("Statement", []):
            stmts.append(stmt)
    return stmts


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def template() -> dict:
    """Synthesise a minimal test stack containing FweLakeTables and return CFN template."""
    try:
        from aws_cdk import App, Environment, Stack, aws_kms as kms, aws_s3 as s3
        from stacks.fwe_lake_tables import FweLakeTables
        from aspects.bucket_retain_aspect import BucketRetainAspect
        import aws_cdk as cdk
    except ImportError as exc:
        pytest.skip(f"aws_cdk unavailable: {exc}")

    os.environ["DEPLOYMENT_STAGE"] = _STAGE

    app = App()
    stack = Stack(
        app,
        f"cms-{_STAGE}-fwe-lake",
        env=Environment(account=_ACCOUNT, region=_REGION),
    )

    lake_key = kms.Key(stack, "LakeKey", enable_key_rotation=True)
    lake_bucket = s3.Bucket(
        stack,
        "LakeBucket",
        bucket_name=f"cms-{_STAGE}-fwe-lake-{_REGION}-{_ACCOUNT}",
        encryption=s3.BucketEncryption.KMS,
        encryption_key=lake_key,
        enforce_ssl=True,
        removal_policy=cdk.RemovalPolicy.RETAIN,
        block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
    )

    cdk.Aspects.of(stack).add(BucketRetainAspect())

    FweLakeTables(
        stack,
        "FweLakeTables",
        bucket=lake_bucket,
        key=lake_key,
        database_name=f"cms_{_STAGE}_fwe_lake",
    )

    result = app.synth()
    raw = result.get_stack_by_name(f"cms-{_STAGE}-fwe-lake").template
    return json.loads(json.dumps(raw))


@pytest.fixture(scope="function")
def construct_obj():
    """Return a FweLakeTables construct instance for attribute checks.

    Uses function scope (not module) to avoid jsii subprocess exhaustion:
    the module-scoped 'template' fixture synthesises a large CDK App over ~18s;
    starting a second module-scoped App afterwards causes the jsii process to
    crash on teardown.  Function scope creates a fresh jsii session.
    """
    try:
        from aws_cdk import App, Environment, Stack, aws_kms as kms, aws_s3 as s3
        from stacks.fwe_lake_tables import FweLakeTables
        import aws_cdk as cdk
    except ImportError as exc:
        pytest.skip(f"aws_cdk unavailable: {exc}")

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    app = App()
    stack = Stack(
        app, f"cms-{_STAGE}-fwe-lake-attr",   # distinct name avoids CDK context collision
        env=Environment(account=_ACCOUNT, region=_REGION),
    )
    lake_key = kms.Key(stack, "LakeKey", enable_key_rotation=True)
    lake_bucket = s3.Bucket(
        stack, "LakeBucketObj",
        removal_policy=cdk.RemovalPolicy.DESTROY,
    )
    return FweLakeTables(
        stack,
        "FweLakeTablesObj",
        bucket=lake_bucket,
        key=lake_key,
        database_name=f"cms_{_STAGE}_fwe_lake",
    )


# ---------------------------------------------------------------------------
# 1. Custom resource and Provider
# ---------------------------------------------------------------------------

class TestCustomResource:
    def test_custom_resource_exists(self, template):
        """The CloudFormation template must contain a Custom::FweLakeTables resource."""
        custom = [
            v for v in template.get("Resources", {}).values()
            if v.get("Type") == "Custom::FweLakeTables"
        ]
        assert len(custom) >= 1, (
            "Expected a Custom::FweLakeTables resource; "
            "FweLakeTables construct must create a CloudFormation CustomResource"
        )

    def test_lambda_function_exists(self, template):
        fns = _find_all(template, "AWS::Lambda::Function")
        assert len(fns) >= 1, "Expected at least one Lambda::Function in the template"

    def test_lambda_runtime_is_python_312(self, template):
        for fn in _find_all(template, "AWS::Lambda::Function"):
            runtime = fn.get("Properties", {}).get("Runtime", "")
            if runtime.startswith("python"):
                assert runtime == "python3.12", (
                    f"Custom-resource Lambda must use python3.12, got {runtime!r}"
                )

    def test_service_token_is_provider_not_handler(self, template):
        """Mutation F5.1-M1: service token must be Provider's framework function.

        With a bare CustomResource(service_token=handler_fn.function_arn),
        CloudFormation invokes the handler Lambda directly and waits for a
        response to its pre-signed URL — which never arrives because the handler
        returns a dict to its invoker, not to CloudFormation.  The deployment
        hangs for one hour.

        With custom_resources.Provider, the framework Lambda wraps the handler,
        invokes it, and POSTs the return dict to CloudFormation's URL.
        The ServiceToken in the template is the framework Lambda's ARN, not the
        handler Lambda's ARN.

        Mutation F5.1-M1 test: if service_token = handler_fn.function_arn (bare CR),
        the service token references the handler Lambda's logical ID, which is found
        by locating the Lambda with Handler='handler.handler'.
        """
        # Find our on_event_handler Lambda by its handler property
        lambdas = _resources(template, "AWS::Lambda::Function")
        handler_lambda_keys = {
            lk for lk, lv in lambdas.items()
            if lv.get("Properties", {}).get("Handler") == "handler.handler"
        }
        assert handler_lambda_keys, (
            "on_event_handler Lambda (Handler='handler.handler') not found in template"
        )

        # Find the Custom::FweLakeTables CustomResource
        cr_items = [
            (k, v) for k, v in template.get("Resources", {}).items()
            if v.get("Type") == "Custom::FweLakeTables"
        ]
        assert cr_items, "Custom::FweLakeTables not found in template"
        _, cr_res = cr_items[0]

        service_token = cr_res["Properties"].get("ServiceToken")
        assert service_token is not None, "CustomResource must have a ServiceToken"
        service_token_str = json.dumps(service_token)

        # The service token must NOT reference the handler Lambda's logical ID.
        # With Provider, it references the framework Lambda instead.
        for handler_key in handler_lambda_keys:
            assert handler_key not in service_token_str, (
                f"ServiceToken references the on_event_handler Lambda ({handler_key}) directly. "
                "Use custom_resources.Provider — without it, the deployment hangs for 1 hour "
                "because CloudFormation waits for a callback URL response that never arrives "
                "(the Lambda returns to its invoker, not to CloudFormation's pre-signed URL). "
                "Mutation F5.1-M1: reverting to bare CustomResource + handler ARN fails here."
            )

    def test_custom_resource_tables_property(self, template):
        """Custom::FweLakeTables properties must include Tables with all four names in order.

        Without Tables, the properties are identical before and after adding
        active_dtc_snapshots (DatabaseName and BucketName do not change), so
        CloudFormation never sends Update on an existing lake and the new table
        is never created.

        Mutant M-TABLES-DROP: remove Tables from properties → this test FAIL ✓.
        """
        cr_items = [
            (k, v) for k, v in template.get("Resources", {}).items()
            if v.get("Type") == "Custom::FweLakeTables"
        ]
        assert cr_items, "Custom::FweLakeTables not found in template"
        _, cr_res = cr_items[0]
        tables_prop = cr_res.get("Properties", {}).get("Tables")
        assert tables_prop == "signal_samples,location_samples,sample_errors,active_dtc_snapshots", (
            f"Custom::FweLakeTables 'Tables' property must be exactly "
            f"'signal_samples,location_samples,sample_errors,active_dtc_snapshots' "
            f"(the _TABLES names joined by ','); got {tables_prop!r}. "
            "Mutant M-TABLES-DROP: without this property CloudFormation never sends "
            "Update on an existing lake, so active_dtc_snapshots is never created."
        )

    def test_custom_resource_handler_digest_property(self, template):
        """Custom::FweLakeTables properties must include HandlerDigest: first 16 hex of sha256(handler.py).

        Any handler change then sends Update, and the idempotent create-or-verify
        runs for all four tables even on an existing lake.

        Mutant M-HANDLER-DIGEST-DROP: remove HandlerDigest from properties →
        this test FAIL ✓.
        """
        import hashlib as _hashlib
        from stacks.fwe_lake_tables import _HANDLER_SRC
        expected = _hashlib.sha256((_HANDLER_SRC / "handler.py").read_bytes()).hexdigest()[:16]

        cr_items = [
            (k, v) for k, v in template.get("Resources", {}).items()
            if v.get("Type") == "Custom::FweLakeTables"
        ]
        assert cr_items, "Custom::FweLakeTables not found in template"
        _, cr_res = cr_items[0]
        digest_prop = cr_res.get("Properties", {}).get("HandlerDigest")
        assert digest_prop == expected, (
            f"Custom::FweLakeTables 'HandlerDigest' must be {expected!r} "
            f"(first 16 hex chars of sha256(handler.py)); got {digest_prop!r}. "
            "Mutant M-HANDLER-DIGEST-DROP: without this property, handler changes "
            "do not trigger Update on an existing lake."
        )


# ---------------------------------------------------------------------------
# 2. Table optimizers
# ---------------------------------------------------------------------------

class TestTableOptimizers:
    def test_exactly_12_table_optimizers(self, template):
        """4 tables × 3 optimizer types = 12 CfnTableOptimizer resources.

        Originally 9 (3 tables); T5.2 adds active_dtc_snapshots → 12.
        """
        optimizers = _find_all(template, "AWS::Glue::TableOptimizer")
        assert len(optimizers) == 12, (
            f"Expected 12 AWS::Glue::TableOptimizer resources, got {len(optimizers)}. "
            "4 tables × (compaction + retention + orphan) = 12 required."
        )

    def test_one_compaction_per_table(self, template):
        """Each of the 4 tables must have exactly 1 compaction optimizer."""
        optimizers = _find_all(template, "AWS::Glue::TableOptimizer")
        compaction = [o for o in optimizers if o["Properties"]["Type"] == "compaction"]
        assert len(compaction) == 4, (
            f"Expected 4 compaction optimizers, got {len(compaction)}"
        )

    def test_one_retention_per_table(self, template):
        optimizers = _find_all(template, "AWS::Glue::TableOptimizer")
        retention = [o for o in optimizers if o["Properties"]["Type"] == "retention"]
        assert len(retention) == 4, (
            f"Expected 4 retention optimizers, got {len(retention)}"
        )

    def test_one_orphan_per_table(self, template):
        optimizers = _find_all(template, "AWS::Glue::TableOptimizer")
        orphan = [o for o in optimizers if o["Properties"]["Type"] == "orphan_file_deletion"]
        assert len(orphan) == 4, (
            f"Expected 4 orphan_file_deletion optimizers, got {len(orphan)}"
        )

    def test_exact_optimizer_pair_set(self, template):
        """The 12 (table, type) pairs must be exactly the expected set.

        Pinning the exact pair set removes the last gap left by count checks alone.

        Mutant M-OPT-PAIR-SWAP: swap one optimizer's TableName or Type
        → actual_pairs != expected_pairs → this test FAIL ✓.
        """
        optimizers = _find_all(template, "AWS::Glue::TableOptimizer")
        actual_pairs = {
            (o["Properties"]["TableName"], o["Properties"]["Type"])
            for o in optimizers
        }
        expected_pairs = {
            ("signal_samples",       "compaction"),
            ("signal_samples",       "retention"),
            ("signal_samples",       "orphan_file_deletion"),
            ("location_samples",     "compaction"),
            ("location_samples",     "retention"),
            ("location_samples",     "orphan_file_deletion"),
            ("sample_errors",        "compaction"),
            ("sample_errors",        "retention"),
            ("sample_errors",        "orphan_file_deletion"),
            ("active_dtc_snapshots", "compaction"),
            ("active_dtc_snapshots", "retention"),
            ("active_dtc_snapshots", "orphan_file_deletion"),
        }
        assert actual_pairs == expected_pairs, (
            f"Optimizer (table, type) pairs must be exactly the 12 expected pairs. "
            f"Extra:   {actual_pairs - expected_pairs!r}. "
            f"Missing: {expected_pairs - actual_pairs!r}."
        )

    def test_compaction_strategy_is_sort(self, template):
        """Compaction optimizer must have Strategy='sort' (PascalCase key).

        CDK 2.257 does not expose CompactionConfiguration directly; the strategy
        is set with add_property_override().
        """
        optimizers = _find_all(template, "AWS::Glue::TableOptimizer")
        compaction = [o for o in optimizers if o["Properties"]["Type"] == "compaction"]
        assert compaction, "No compaction optimizers found"
        for opt in compaction:
            # Path: TableOptimizerConfiguration.CompactionConfiguration.IcebergConfiguration.Strategy
            strategy = (
                opt["Properties"]
                .get("TableOptimizerConfiguration", {})
                .get("CompactionConfiguration", {})
                .get("IcebergConfiguration", {})
                .get("Strategy")   # PascalCase (F5.1 Fix 2)
            )
            assert strategy == "sort", (
                f"Compaction strategy must be 'sort', got {strategy!r}. "
                "Mutation M-T5: removing add_property_override() leaves no "
                "CompactionConfiguration in the template."
            )

    def test_compaction_strategy_key_is_pascalcase(self, template):
        """Mutation F5.1-M2: compaction strategy key must be 'Strategy' (PascalCase).

        CloudFormation schema for AWS::Glue::TableOptimizer
        IcebergCompactionConfiguration uses 'Strategy' (PascalCase).
        Using lowercase 'strategy' means CloudFormation silently ignores the key
        and no sort strategy is applied.

        Mutation F5.1-M2: change add_property_override key back to lowercase
        'strategy' — this test asserts 'Strategy' is present and 'strategy' is not.
        """
        optimizers = _find_all(template, "AWS::Glue::TableOptimizer")
        compaction = [o for o in optimizers if o["Properties"]["Type"] == "compaction"]
        assert compaction, "No compaction optimizers found"
        for opt in compaction:
            iceberg_cfg = (
                opt["Properties"]
                .get("TableOptimizerConfiguration", {})
                .get("CompactionConfiguration", {})
                .get("IcebergConfiguration", {})
            )
            # PascalCase key must be present
            assert "Strategy" in iceberg_cfg, (
                f"'Strategy' (PascalCase) must be in IcebergConfiguration; "
                f"got keys: {list(iceberg_cfg.keys())}. "
                "Mutation F5.1-M2: lowercase 'strategy' would not be in iceberg_cfg "
                "because CloudFormation property names are PascalCase."
            )
            # Lowercase key must NOT be present (catches mutation F5.1-M2)
            assert "strategy" not in iceberg_cfg, (
                "Lowercase 'strategy' must NOT be in IcebergConfiguration; "
                "CloudFormation property is PascalCase 'Strategy'. "
                "Mutation F5.1-M2: add_property_override with 'strategy' writes the "
                "wrong key and silently disables the sort strategy."
            )

    def test_retention_optimizer_7_days(self, template):
        """Mutation M-T6: retention must be 7 days."""
        optimizers = _find_all(template, "AWS::Glue::TableOptimizer")
        retention = [o for o in optimizers if o["Properties"]["Type"] == "retention"]
        assert retention, "No retention optimizers found"
        for opt in retention:
            days = (
                opt["Properties"]
                .get("TableOptimizerConfiguration", {})
                .get("RetentionConfiguration", {})
                .get("IcebergConfiguration", {})
                .get("SnapshotRetentionPeriodInDays")
            )
            assert days == 7, (
                f"Retention must be 7 days (spec D5), got {days!r}. "
                "Mutation M-T6: changing to 90 fails this test."
            )

    def test_retention_keeps_at_least_1_snapshot(self, template):
        optimizers = _find_all(template, "AWS::Glue::TableOptimizer")
        retention = [o for o in optimizers if o["Properties"]["Type"] == "retention"]
        for opt in retention:
            n = (
                opt["Properties"]
                .get("TableOptimizerConfiguration", {})
                .get("RetentionConfiguration", {})
                .get("IcebergConfiguration", {})
                .get("NumberOfSnapshotsToRetain")
            )
            assert n is not None and n >= 1, (
                f"Must keep at least 1 snapshot, got {n!r}"
            )

    def test_retention_clean_expired_files(self, template):
        optimizers = _find_all(template, "AWS::Glue::TableOptimizer")
        retention = [o for o in optimizers if o["Properties"]["Type"] == "retention"]
        for opt in retention:
            clean = (
                opt["Properties"]
                .get("TableOptimizerConfiguration", {})
                .get("RetentionConfiguration", {})
                .get("IcebergConfiguration", {})
                .get("CleanExpiredFiles")
            )
            assert clean is True, (
                f"clean_expired_files must be True (spec D5), got {clean!r}"
            )

    def test_orphan_optimizer_3_days(self, template):
        """Mutation M-T7: orphan file retention must be 3 days."""
        optimizers = _find_all(template, "AWS::Glue::TableOptimizer")
        orphan = [o for o in optimizers if o["Properties"]["Type"] == "orphan_file_deletion"]
        assert orphan, "No orphan_file_deletion optimizers found"
        for opt in orphan:
            days = (
                opt["Properties"]
                .get("TableOptimizerConfiguration", {})
                .get("OrphanFileDeletionConfiguration", {})
                .get("IcebergConfiguration", {})
                .get("OrphanFileRetentionPeriodInDays")
            )
            assert days == 3, (
                f"Orphan file retention must be 3 days (spec D5), got {days!r}. "
                "Mutation M-T7: changing to 30 fails this test."
            )

    def test_all_optimizers_have_role_arn(self, template):
        """Every optimizer must reference the optimizer role ARN."""
        optimizers = _find_all(template, "AWS::Glue::TableOptimizer")
        for opt in optimizers:
            role = (
                opt["Properties"]
                .get("TableOptimizerConfiguration", {})
                .get("RoleArn")
            )
            assert role is not None, (
                "Every optimizer must have a RoleArn set"
            )

    def test_all_optimizers_enabled(self, template):
        optimizers = _find_all(template, "AWS::Glue::TableOptimizer")
        for opt in optimizers:
            enabled = (
                opt["Properties"]
                .get("TableOptimizerConfiguration", {})
                .get("Enabled")
            )
            assert enabled is True, (
                f"All optimizers must be Enabled=true, got {enabled!r}"
            )

    def test_all_optimizers_reference_database(self, template):
        optimizers = _find_all(template, "AWS::Glue::TableOptimizer")
        for opt in optimizers:
            db = opt["Properties"].get("DatabaseName")
            assert db is not None, "Optimizer must have DatabaseName"
            assert "fwe_lake" in str(db), (
                f"DatabaseName should contain 'fwe_lake', got {db!r}"
            )

    def test_all_optimizers_depend_on_custom_resource(self, template):
        """All 9 optimizers must depend on the custom resource (tables must exist first)."""
        # Find the custom resource logical ID
        cr_keys = [
            k for k, v in template.get("Resources", {}).items()
            if v.get("Type") == "Custom::FweLakeTables"
        ]
        assert cr_keys, "Custom resource not found in template"
        cr_key = cr_keys[0]

        optimizers = {
            k: v for k, v in template.get("Resources", {}).items()
            if v.get("Type") == "AWS::Glue::TableOptimizer"
        }
        for opt_key, opt in optimizers.items():
            deps = opt.get("DependsOn", [])
            assert cr_key in deps, (
                f"Optimizer {opt_key} must DependsOn {cr_key} "
                "(tables must be created before optimizers attach)"
            )


# ---------------------------------------------------------------------------
# 3. Optimizer IAM role
# ---------------------------------------------------------------------------

class TestOptimizerRole:
    def _get_optimizer_role_key(self, template: dict) -> str | None:
        """Return the logical ID of the optimizer role (the one trusted by glue.amazonaws.com)."""
        for k, v in _resources(template, "AWS::IAM::Role").items():
            trust = v.get("Properties", {}).get("AssumeRolePolicyDocument", {})
            stmts = trust.get("Statement", [])
            for s in stmts:
                principal = s.get("Principal", {})
                if principal.get("Service") == "glue.amazonaws.com":
                    return k
        return None

    def _get_all_policy_actions_and_resources(
        self, template: dict, role_key: str
    ) -> list[tuple[str, str]]:
        """Extract (action, resource_str) pairs from all inline policies of a role."""
        # CDK puts inline policies on a separate AWS::IAM::Policy resource
        pairs = []
        for pol_v in _find_all(template, "AWS::IAM::Policy"):
            # Check if this policy is attached to the role
            roles = pol_v["Properties"].get("Roles", [])
            if not any(role_key in str(r) for r in roles):
                continue
            for stmt in pol_v["Properties"].get("PolicyDocument", {}).get("Statement", []):
                actions = stmt.get("Action", [])
                resources = stmt.get("Resource", [])
                if isinstance(actions, str):
                    actions = [actions]
                if isinstance(resources, str):
                    resources = [resources]
                for a in actions:
                    for r in resources:
                        pairs.append((a, str(r)))
        return pairs

    def _all_actions_for_role(self, template: dict, role_key: str) -> set[str]:
        return {a for a, _ in self._get_all_policy_actions_and_resources(template, role_key)}

    def test_optimizer_role_exists(self, template):
        key = self._get_optimizer_role_key(template)
        assert key is not None, (
            "No IAM role trusted by glue.amazonaws.com found; "
            "FweLakeTables must create an optimizer role"
        )

    def test_optimizer_role_trusted_by_glue(self, template):
        key = self._get_optimizer_role_key(template)
        assert key is not None
        role = _resources(template, "AWS::IAM::Role")[key]
        trust_stmts = role["Properties"]["AssumeRolePolicyDocument"]["Statement"]
        services = [
            s["Principal"].get("Service")
            for s in trust_stmts
            if "Service" in s.get("Principal", {})
        ]
        assert "glue.amazonaws.com" in services

    def test_optimizer_role_s3_actions_present(self, template):
        """Mutation M-T2: role must have scoped S3 access."""
        key = self._get_optimizer_role_key(template)
        assert key is not None
        actions = self._all_actions_for_role(template, key)
        required_s3 = {"s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:ListBucket"}
        assert required_s3.issubset(actions), (
            f"Optimizer role missing S3 actions. Have: {actions & required_s3}, "
            f"need: {required_s3 - actions}"
        )

    def test_optimizer_role_s3_resources_are_scoped(self, template):
        """Mutation M-T2: S3 object actions must be scoped to table prefixes, not '*'.

        If the resources are set to '*', a resource widening mutation slips
        through the action-presence check.
        CDK emits Fn::Join/Fn::GetAtt tokens; check the prefix portion instead.
        """
        key = self._get_optimizer_role_key(template)
        assert key is not None
        pairs = self._get_all_policy_actions_and_resources(template, key)
        # The table prefix names the resource narrowing enforces
        _TABLE_PREFIXES = {"signal_samples", "location_samples", "errors", "active_dtc_snapshots"}
        for action, resource in pairs:
            if action in ("s3:GetObject", "s3:PutObject", "s3:DeleteObject"):
                assert resource != "*", (
                    f"Optimizer role {action} must NOT use '*' as resource; "
                    "scope it to the table prefixes (mutation M-T2 catches widening)"
                )
                # CDK emits Fn::Join tokens; the prefix name should appear in the
                # serialized form (e.g. '/signal_samples/*' in a Fn::Join array)
                resource_str = str(resource)
                assert any(p in resource_str for p in _TABLE_PREFIXES), (
                    f"S3 resource for {action} must reference a table prefix "
                    f"({_TABLE_PREFIXES}); got {resource!r}. "
                    "If this is a bucket ARN without a path, the resource is too broad."
                )

    def test_optimizer_role_glue_actions_scoped(self, template):
        """Mutation M-T4: role must include glue:GetDatabase."""
        key = self._get_optimizer_role_key(template)
        assert key is not None
        actions = self._all_actions_for_role(template, key)
        required_glue = {"glue:GetTable", "glue:UpdateTable", "glue:GetDatabase"}
        assert required_glue.issubset(actions), (
            f"Optimizer role missing Glue actions. Have: {actions & required_glue}, "
            f"need: {required_glue - actions}. Mutation M-T4: removing GetDatabase fails here."
        )

    def test_optimizer_role_kms_actions_present(self, template):
        key = self._get_optimizer_role_key(template)
        assert key is not None
        actions = self._all_actions_for_role(template, key)
        required_kms = {"kms:Decrypt", "kms:GenerateDataKey"}
        assert required_kms.issubset(actions), (
            f"Optimizer role must have KMS actions: {required_kms - actions}"
        )

    def test_optimizer_role_logs_actions_present(self, template):
        key = self._get_optimizer_role_key(template)
        assert key is not None
        actions = self._all_actions_for_role(template, key)
        required_logs = {"logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"}
        assert required_logs.issubset(actions), (
            f"Optimizer role must have CloudWatch Logs actions: {required_logs - actions}"
        )

    def test_optimizer_role_has_no_lakeformation_action(self, template):
        """F6.1 Suggestion: lakeformation:GetDataAccess must NOT be in the role.

        us-west-2 is in IAM mode, not Lake Formation mode.
        lakeformation:GetDataAccess requires '*' as resource (no scope), making it
        an unnecessary over-permission on the lake data key.

        Mutation OPT-LF-ADDED: re-add the LF statement → this test FAILS ✓ caught.
        """
        key = self._get_optimizer_role_key(template)
        assert key is not None
        actions = self._all_actions_for_role(template, key)
        assert "lakeformation:GetDataAccess" not in actions, (
            "Optimizer role must NOT have lakeformation:GetDataAccess "
            "(us-west-2 is in IAM mode; LF permission requires '*' resource, "
            "which widens scope unnecessarily). "
            "F6.1 Suggestion: removed from the role."
        )

    def test_optimizer_role_glue_resources_exact(self, template):
        """F6.1 Critical 2 (OPT-GLUE-STAR caught): Glue actions must be on exact ARN sets.

        Glue authorises GetTable/UpdateTable against the TABLE, its DATABASE, and
        the CATALOG — all three resource hierarchy levels must be in the policy.
        Using table_arns alone causes every optimizer run to be AccessDenied.
        Using '*' would be too broad.

        Mutation OPT-GLUE-STAR: replace resources with ["*"]
        → this test fails because "*" is not in the expected Fn::Join set.
        → test_optimizer_role_glue_actions_scoped still passes (actions are present)
        → only this exact-resources test catches the widening.
        """
        key = self._get_optimizer_role_key(template)
        assert key is not None
        pairs = self._get_all_policy_actions_and_resources(template, key)
        # Collect the resources that GetTable and UpdateTable are granted on.
        glue_table_resources = {
            r for a, r in pairs
            if a in ("glue:GetTable", "glue:UpdateTable")
        }
        # Must NOT contain a bare wildcard
        assert "*" not in glue_table_resources, (
            "Optimizer role GetTable/UpdateTable must NOT use '*' as resource. "
            "Mutation OPT-GLUE-STAR: widening to '*' fails here ✓ caught. "
            f"Resources found: {glue_table_resources}"
        )
        # Must reference all three table names (table ARNs)
        _TABLE_NAMES_STR = ["signal_samples", "location_samples", "sample_errors",
                            "active_dtc_snapshots"]
        for table_name in _TABLE_NAMES_STR:
            assert any(table_name in r for r in glue_table_resources), (
                f"Optimizer role must have GetTable/UpdateTable on table ARN for "
                f"'{table_name}'; not found. Mutation OPT-GLUE-STAR catches widening."
            )
        # Must reference the database (Glue requires all three hierarchy levels)
        assert any("database" in r for r in glue_table_resources), (
            "Optimizer role GetTable/UpdateTable must include the database ARN "
            "(Glue requires permission on table, database AND catalog). "
            "F6.1 Critical 2: table-only was insufficient. "
            f"Resources: {glue_table_resources}"
        )
        # Must reference the catalog
        assert any("catalog" in r for r in glue_table_resources), (
            "Optimizer role GetTable/UpdateTable must include the catalog ARN. "
            f"Resources: {glue_table_resources}"
        )

    def test_optimizer_role_kms_resource_not_star(self, template):
        """F6.1 (OPT-KMS-STAR caught): KMS actions must NOT use '*' as resource.

        The KMS resource must be scoped to the lake key ARN, not '*'.
        Mutation OPT-KMS-STAR: replace resources=[key.key_arn] with resources=["*"]
        → this test FAILS ✓ caught (action-only test test_optimizer_role_kms_actions_present
          still passes; only the resource check catches OPT-KMS-STAR).
        """
        key = self._get_optimizer_role_key(template)
        assert key is not None
        pairs = self._get_all_policy_actions_and_resources(template, key)
        kms_resources = {
            r for a, r in pairs
            if a in ("kms:Decrypt", "kms:GenerateDataKey")
        }
        assert "*" not in kms_resources, (
            "Optimizer role KMS actions must NOT use '*' as resource. "
            "Mutation OPT-KMS-STAR: widening to '*' fails here ✓ caught. "
            f"KMS resources: {kms_resources}"
        )
        # Must have at least one resource (action-presence already checked elsewhere)
        assert kms_resources, (
            "Optimizer role must have at least one KMS resource in the policy"
        )

    def test_optimizer_role_logs_resource_uses_glue_paths(self, template):
        """F6.1 Critical 2: log group paths must be /aws-glue/iceberg-*, not LakeFormation paths.

        The correct Glue optimizer log groups are:
          /aws-glue/iceberg-compaction/logs
          /aws-glue/iceberg-retention/logs
          /aws-glue/iceberg-orphan-file-deletion/logs

        Before F6.1 the path was /aws-lakeformation-acceleration/compaction/logs,
        which is the LakeFormation log path and does not match what Glue writes.
        """
        key = self._get_optimizer_role_key(template)
        assert key is not None
        pairs = self._get_all_policy_actions_and_resources(template, key)
        log_resources = {
            r for a, r in pairs
            if a == "logs:PutLogEvents"
        }
        # Must NOT contain the old LakeFormation path
        for r in log_resources:
            assert "lakeformation-acceleration" not in r, (
                f"Optimizer role log resource must not use the LakeFormation path "
                f"'/aws-lakeformation-acceleration/compaction/logs'; "
                f"use the Glue paths (/aws-glue/iceberg-{{compaction,retention,...}}/logs). "
                f"Got: {r!r}"
            )
        # Must reference at least one /aws-glue/iceberg- path
        glue_log_resources = [r for r in log_resources if "aws-glue/iceberg" in r]
        assert glue_log_resources, (
            "Optimizer role must have CloudWatch Logs access on /aws-glue/iceberg-* paths. "
            f"Log resources found: {log_resources}"
        )

    def test_no_hardcoded_arn_partition(self, template):
        """Mutation F5.1-M4: IAM ARNs must use stack.partition, not 'arn:aws'.

        stack.partition produces {"Ref": "AWS::Partition"} in the template, which
        CDK serialises as a Fn::Join token.  A hardcoded 'arn:aws:glue:...' or
        'arn:aws:logs:...' appears as a plain string in the template JSON.

        Mutation F5.1-M4: replace stack.partition with literal "aws" in
        _make_optimizer_role() / _make_handler_role() — the string 'arn:aws:glue'
        then appears as a literal in the template, and this test FAILS ✓ caught.

        Note: CDK managed-policy ARNs (e.g. arn:aws:iam::aws:policy/...) are
        handled by CDK itself using partition tokens; they don't appear as literal
        'arn:aws:iam' strings in the template.
        """
        template_str = json.dumps(template)
        assert "arn:aws:glue" not in template_str, (
            "IAM policy ARNs must not contain hardcoded 'arn:aws:glue'; "
            "use stack.partition so the construct works in all AWS partitions "
            "(GovCloud: 'aws-us-gov', China: 'aws-cn'). "
            "Mutation F5.1-M4: hardcoding partition inserts 'arn:aws:glue' as a "
            "plain string — caught here."
        )
        assert "arn:aws:logs" not in template_str, (
            "IAM policy ARNs must not contain hardcoded 'arn:aws:logs'; "
            "use stack.partition. Mutation F5.1-M4: hardcoded 'arn:aws:logs' caught here."
        )


# ---------------------------------------------------------------------------
# 4. Construct attributes
# ---------------------------------------------------------------------------

class TestConstructAttributes:
    def test_optimizer_role_attribute_exists(self, construct_obj):
        assert hasattr(construct_obj, "optimizer_role"), (
            "FweLakeTables must expose .optimizer_role"
        )

    def test_table_creator_cr_attribute_exists(self, construct_obj):
        assert hasattr(construct_obj, "table_creator_cr"), (
            "FweLakeTables must expose .table_creator_cr"
        )


# ---------------------------------------------------------------------------
# 5. Optimizer depends on role (F6.1 Suggestion)
# ---------------------------------------------------------------------------

class TestOptimizerDependsOnRole:
    """Every optimizer must DependsOn the optimizer role (not just the custom resource).

    F6.1 Suggestion: add optimizer.node.add_dependency(self.optimizer_role) so
    CloudFormation waits for the DefaultPolicy to be attached before attempting
    to create the optimizer.  Depending only on the custom resource (table creation)
    but not on the role's DefaultPolicy could cause the first optimizer run to fail
    with a permission error if the DefaultPolicy document is still being created.

    Mutation OPT-ROLE-DEP: remove optimizer.node.add_dependency(self.optimizer_role)
    → test_all_optimizers_depend_on_role FAIL ✓ caught
    (The DependsOn list no longer contains the role logical ID.)
    """

    def test_all_optimizers_depend_on_role(self, template):
        """All 9 optimizers must DependsOn the optimizer role.

        CDK emits a DependsOn entry for each node.add_dependency() call.
        The role's logical ID appears in every optimizer's DependsOn list.
        """
        # Find the optimizer role logical ID (trusted by glue.amazonaws.com).
        roles = {
            k: v for k, v in template.get("Resources", {}).items()
            if v["Type"] == "AWS::IAM::Role"
        }
        optimizer_role_key = None
        for k, v in roles.items():
            stmts = v["Properties"]["AssumeRolePolicyDocument"]["Statement"]
            if any(s.get("Principal", {}).get("Service") == "glue.amazonaws.com"
                   for s in stmts):
                optimizer_role_key = k
                break
        assert optimizer_role_key is not None, (
            "No glue.amazonaws.com trust role found; cannot check optimizer dependency"
        )

        # Find the optimizer role's DefaultPolicy (CDK emits a separate IAM::Policy).
        policy_keys = {
            k for k, v in template.get("Resources", {}).items()
            if v["Type"] == "AWS::IAM::Policy"
            and any(optimizer_role_key in str(r)
                    for r in v["Properties"].get("Roles", []))
        }

        optimizers = {
            k: v for k, v in template.get("Resources", {}).items()
            if v.get("Type") == "AWS::Glue::TableOptimizer"
        }
        assert len(optimizers) == 12, f"Expected 12 optimizers, found {len(optimizers)}"

        for opt_key, opt in optimizers.items():
            deps = set(opt.get("DependsOn", []))
            # The optimizer must depend on the role or its DefaultPolicy.
            role_in_deps = optimizer_role_key in deps
            policy_in_deps = bool(deps & policy_keys)
            assert role_in_deps or policy_in_deps, (
                f"Optimizer {opt_key!r} must DependsOn the optimizer role "
                f"({optimizer_role_key!r}) or its DefaultPolicy ({policy_keys!r}). "
                "Mutation OPT-ROLE-DEP: removing optimizer.node.add_dependency("
                "self.optimizer_role) drops this entry → FAIL ✓ caught. "
                f"Current DependsOn: {deps}"
            )


# ---------------------------------------------------------------------------
# 6. Template cycle detection (F6.1 Accept: template-cycle test)
# ---------------------------------------------------------------------------

class TestNoTemplateCycle:
    """Walk the synthesized template for circular Ref/GetAtt/DependsOn chains.

    F6.1 Accept criteria: "a template-cycle test walks Ref/GetAtt/DependsOn".
    CloudFormation rejects stacks with circular dependencies at change-set creation
    time; cdk synth does NOT detect cycles.  This test catches them before deploy.

    The reviewer's Critical 1 described a cycle between the lake key and alarm topic
    (alarm topic's KmsMasterKeyId uses GetAtt LakeKey; key policy uses Ref AlarmTopic).
    That cycle lives in fwe_lake_retention.py (F6.2).  This test guards the tables
    construct's own resources.
    """

    def _collect_deps(self, template: dict) -> dict[str, set[str]]:
        """Return {logical_id: {dependency logical IDs}} for every resource."""
        deps: dict[str, set[str]] = {}
        resources = template.get("Resources", {})
        for rid, rdef in resources.items():
            d: set[str] = set(rdef.get("DependsOn", []))
            # Walk Properties for Ref and Fn::GetAtt
            props_str = json.dumps(rdef.get("Properties", {}))
            import re
            refs = re.findall(r'"Ref"\s*:\s*"([^"]+)"', props_str)
            gatts = re.findall(r'"Fn::GetAtt"\s*:\s*\[\s*"([^"]+)"', props_str)
            for r in refs + gatts:
                if r in resources and r != rid:
                    d.add(r)
            deps[rid] = d
        return deps

    def _find_cycle(self, deps: dict[str, set[str]]) -> list[str] | None:
        """Return one cycle path, or None if the graph is acyclic."""
        WHITE, GRAY, BLACK = 0, 1, 2
        color = {n: WHITE for n in deps}
        parent: dict[str, str | None] = {n: None for n in deps}

        def dfs(node: str) -> list[str] | None:
            color[node] = GRAY
            for nb in deps.get(node, set()):
                if nb not in color:
                    continue
                if color[nb] == GRAY:
                    # Reconstruct cycle
                    cycle = [nb, node]
                    cur = node
                    while parent[cur] is not None and parent[cur] != nb:
                        cur = parent[cur]  # type: ignore[assignment]
                        cycle.append(cur)
                    return cycle
                if color[nb] == WHITE:
                    parent[nb] = node
                    result = dfs(nb)
                    if result:
                        return result
            color[node] = BLACK
            return None

        for node in list(deps.keys()):
            if color[node] == WHITE:
                result = dfs(node)
                if result:
                    return result
        return None

    def test_no_cycle_in_tables_template(self, template):
        """The tables construct's synthesized template must have no circular dependencies.

        Mutation: introduce a circular dependency (e.g. make LakeKey's policy
        reference AlarmTopic and AlarmTopic's KmsMasterKeyId reference LakeKey)
        → this test FAILS ✓ caught.

        (The actual retention cycle is F6.2's Critical 1; this test covers the
        tables construct's own resources and serves as a template-cycle guard.)
        """
        deps = self._collect_deps(template)
        cycle = self._find_cycle(deps)
        assert cycle is None, (
            f"Circular dependency detected in synthesized template: {cycle}. "
            "CloudFormation would reject this stack at change-set creation. "
            "cdk synth does NOT detect cycles — this test is the guard."
        )


# ===========================================================================
# F8.1 — Exact-set IAM statement tests (review-g3-cycle2.md Critical)
# ===========================================================================
# For each of the two roles owned by the tables construct (optimizer and
# table-creator handler) every inline policy statement is compared against a
# literal table of (Sid / stable-key, sorted Actions, sorted Resources
# resolved to strings, Condition).  An extra statement, action, or resource
# fails.
#
# Mutants caught here (review-g3-cycle2.md):
#   OPT-GLUE-EXTRA-ACTION — glue:DeleteTable added to optimizer's Glue stmt
#   OPT-GLUE-EXTRA-RES    — table/<db>/* wildcard added to Glue resources
#
# Token resolution:
#   <BucketArn>           — Fn::GetAtt [lake-bucket-lid, Arn]
#   <KeyArn>              — Fn::GetAtt [lake-key-lid, Arn]
#   ${AWS::Partition}     — Ref: AWS::Partition
#   ${AWS::Xxx}           — any other Ref pseudo-parameter
#
# Tables are built from the actual synthesized template (not guessed).
# If a resource appears wider than spec § C, it is noted in the test docstring
# and in the F8.1 hand-back.
# ===========================================================================


# ── Resolver helpers (F8.1) ───────────────────────────────────────────────────

def _f8_find_lake_bucket_lid(template: dict) -> str:
    """Return the logical ID of the lake S3 bucket (BucketName contains 'fwe-lake')."""
    for lid, res in template["Resources"].items():
        if res["Type"] == "AWS::S3::Bucket":
            bn = res.get("Properties", {}).get("BucketName", "")
            if isinstance(bn, str) and "fwe-lake" in bn:
                return lid
    raise LookupError(
        "Lake S3 bucket not found in template "
        "(expected AWS::S3::Bucket with BucketName containing 'fwe-lake')"
    )


def _f8_find_lake_key_lid(template: dict) -> str:
    """Return the logical ID of the lake KMS data key.

    Discovers it from the KmsMasterKeyID of the lake bucket's server-side
    encryption configuration — the first GetAtt to a KMS key found there.
    """
    bucket_lid = _f8_find_lake_bucket_lid(template)
    enc = template["Resources"][bucket_lid]["Properties"].get("BucketEncryption", {})
    for rule in enc.get("ServerSideEncryptionConfiguration", []):
        km = rule.get("ServerSideEncryptionByDefault", {}).get("KMSMasterKeyID", {})
        if isinstance(km, dict) and "Fn::GetAtt" in km:
            return km["Fn::GetAtt"][0]
    raise LookupError("Lake KMS data key not found via lake-bucket BucketEncryption")


def _f8_resolve(val: Any, bucket_lid: str, key_lid: str) -> str:
    """Resolve a CloudFormation intrinsic to a stable, human-readable string.

    Resolution rules (applied recursively):
      Fn::Join ["", parts]            → joined string of resolved parts
      Ref: AWS::Partition             → "${AWS::Partition}"
      Ref: AWS::Xxx                   → "${AWS::Xxx}"
      Fn::GetAtt [bucket_lid, Arn]    → "<BucketArn>"
      Fn::GetAtt [key_lid, Arn]       → "<KeyArn>"
      Fn::GetAtt [other, attr]        → "${GetAtt:other.attr}"
      plain string                    → unchanged
    """
    if isinstance(val, str):
        return val
    if isinstance(val, dict):
        if "Fn::Join" in val:
            sep, parts = val["Fn::Join"]
            return sep.join(_f8_resolve(p, bucket_lid, key_lid) for p in parts)
        if "Ref" in val:
            ref = val["Ref"]
            if ref.startswith("AWS::"):
                return "${" + ref + "}"
            return "${Ref:" + ref + "}"
        if "Fn::GetAtt" in val:
            lid, attr = val["Fn::GetAtt"]
            if lid == bucket_lid:
                return "<BucketArn>"
            if lid == key_lid:
                return "<KeyArn>"
            return "${GetAtt:" + lid + "." + attr + "}"
        # Unrecognised intrinsic — return a recognisable marker so the test fails loudly
        first_key = next(iter(val))
        return f"<cfn:{first_key}>"
    return str(val)


def _f8_resource_set(stmt: dict, bucket_lid: str, key_lid: str) -> set:
    """Return the resource set of a statement with all CFN tokens resolved."""
    r = stmt.get("Resource", [])
    if isinstance(r, (str, dict)):
        r = [r]
    return {_f8_resolve(x, bucket_lid, key_lid) for x in r}


def _f8_action_set(stmt: dict) -> set:
    """Return the action set of a statement."""
    a = stmt.get("Action", [])
    if isinstance(a, str):
        a = [a]
    return set(a)


def _f8_stmt_key(stmt: dict) -> str:
    """Return a stable key for a statement.

    Uses the Sid if present; otherwise generates a key from the first
    lexicographically-sorted action (prefixed with '~' to distinguish from
    real Sids).
    """
    sid = stmt.get("Sid")
    if sid:
        return sid
    actions = sorted(_f8_action_set(stmt))
    return "~" + actions[0] if actions else "~<no-action>"


def _f8_all_stmts(template: dict, role_lid: str) -> list:
    """Collect all IAM policy statements from AWS::IAM::Policy resources linked to role_lid."""
    stmts: list = []
    for res in template["Resources"].values():
        if res["Type"] != "AWS::IAM::Policy":
            continue
        for role_ref in res.get("Properties", {}).get("Roles", []):
            if isinstance(role_ref, dict) and role_ref.get("Ref") == role_lid:
                stmts.extend(res["Properties"]["PolicyDocument"]["Statement"])
    return stmts


def _f8_find_optimizer_role_lid(template: dict) -> str:
    """Return the logical ID of the Glue table optimizer role (trust: glue.amazonaws.com)."""
    for lid, res in template["Resources"].items():
        if res["Type"] != "AWS::IAM::Role":
            continue
        for stmt in res["Properties"]["AssumeRolePolicyDocument"]["Statement"]:
            if stmt.get("Principal", {}).get("Service") == "glue.amazonaws.com":
                return lid
    raise LookupError("No IAM role with glue.amazonaws.com trust found (optimizer role)")


def _f8_find_handler_role_lid(template: dict) -> str:
    """Return the logical ID of the table-creator handler Lambda's execution role.

    Finds the Lambda with Handler='handler.handler', then follows its
    Role: Fn::GetAtt [..., Arn] to the role's logical ID.
    """
    for res in template["Resources"].values():
        if res["Type"] != "AWS::Lambda::Function":
            continue
        if res.get("Properties", {}).get("Handler") == "handler.handler":
            role_ga = res["Properties"].get("Role", {})
            if isinstance(role_ga, dict) and "Fn::GetAtt" in role_ga:
                return role_ga["Fn::GetAtt"][0]
    raise LookupError("Table-creator Lambda (Handler='handler.handler') not found in template")


# ── F8.1: Optimizer role exact statements ─────────────────────────────────────

class TestOptimizerRoleExactIAMStatements:
    """F8.1: optimizer role IAM statements compared as exact sets.

    The optimizer role (trust: glue.amazonaws.com) must have EXACTLY the five
    statements below.  An extra statement, action, or resource fails.

    Mutation log:

      OPT-GLUE-EXTRA-ACTION: glue:DeleteTable added to GlueTableAndDatabaseAccess.
        → test_optimizer_exact_GlueTableAndDatabaseAccess FAIL ✓
          (action set grows from 3 to 4; == assertion fails)

      OPT-GLUE-EXTRA-RES: table/cms_staging_fwe_lake/* added to Glue resources.
        → test_optimizer_exact_GlueTableAndDatabaseAccess FAIL ✓
          (resource set grows from 5 to 6; == assertion fails)

    Prior-cycle mutations remain caught:
      OPT-GLUE-STAR → resources != expected set (no "*")
      OPT-KMS-STAR  → resources != expected set (no "*")
    """

    def _setup(self, template):
        role_lid = _f8_find_optimizer_role_lid(template)
        stmts = _f8_all_stmts(template, role_lid)
        bucket_lid = _f8_find_lake_bucket_lid(template)
        key_lid = _f8_find_lake_key_lid(template)
        idx = {_f8_stmt_key(s): s for s in stmts}
        return stmts, bucket_lid, key_lid, idx

    def test_optimizer_exact_statement_count(self, template):
        """Optimizer role must have EXACTLY 5 inline policy statements."""
        stmts, _, _, idx = self._setup(template)
        assert len(stmts) == 5, (
            f"Optimizer role must have exactly 5 statements; got {len(stmts)}. "
            f"Keys: {sorted(idx.keys())}"
        )

    def test_optimizer_exact_statement_sids(self, template):
        """Optimizer role statement keys must match the expected set exactly (no extra stmts)."""
        _, _, _, idx = self._setup(template)
        expected = {
            "S3TableObjectAccess", "S3BucketList",
            "GlueTableAndDatabaseAccess", "OptimizerLogs", "KmsAccess",
        }
        assert set(idx.keys()) == expected, (
            f"Optimizer role statement keys mismatch.\n"
            f"  Expected: {sorted(expected)}\n"
            f"  Got:      {sorted(idx.keys())}\n"
            "An extra statement or renamed Sid is a scope change that must be reviewed."
        )

    def test_optimizer_exact_S3TableObjectAccess(self, template):
        """S3TableObjectAccess: exactly {Delete/Get/PutObject} on 3 table prefix ARNs."""
        _, bucket_lid, key_lid, idx = self._setup(template)
        s = idx.get("S3TableObjectAccess")
        assert s is not None, "S3TableObjectAccess statement not found"
        assert _f8_action_set(s) == {"s3:DeleteObject", "s3:GetObject", "s3:PutObject"}, (
            f"S3TableObjectAccess actions mismatch: {_f8_action_set(s)!r}"
        )
        assert _f8_resource_set(s, bucket_lid, key_lid) == {
            "<BucketArn>/active_dtc_snapshots/*",
            "<BucketArn>/errors/*",
            "<BucketArn>/location_samples/*",
            "<BucketArn>/signal_samples/*",
        }, (
            f"S3TableObjectAccess resources mismatch: {_f8_resource_set(s, bucket_lid, key_lid)!r}"
        )

    def test_optimizer_exact_S3BucketList(self, template):
        """S3BucketList: exactly {s3:ListBucket} on the lake bucket ARN only."""
        _, bucket_lid, key_lid, idx = self._setup(template)
        s = idx.get("S3BucketList")
        assert s is not None, "S3BucketList statement not found"
        assert _f8_action_set(s) == {"s3:ListBucket"}, (
            f"S3BucketList actions mismatch: {_f8_action_set(s)!r}"
        )
        assert _f8_resource_set(s, bucket_lid, key_lid) == {"<BucketArn>"}, (
            f"S3BucketList resources mismatch: {_f8_resource_set(s, bucket_lid, key_lid)!r}"
        )

    def test_optimizer_exact_GlueTableAndDatabaseAccess(self, template):
        """GlueTableAndDatabaseAccess: exactly 3 actions and 5 resources.

        OPT-GLUE-EXTRA-ACTION caught: glue:DeleteTable → action set grows 3→4 → FAIL ✓.
        OPT-GLUE-EXTRA-RES    caught: table/<db>/*     → resource set grows 5→6 → FAIL ✓.
        """
        _, bucket_lid, key_lid, idx = self._setup(template)
        s = idx.get("GlueTableAndDatabaseAccess")
        assert s is not None, "GlueTableAndDatabaseAccess statement not found"

        exp_actions = {"glue:GetDatabase", "glue:GetTable", "glue:UpdateTable"}
        got_actions = _f8_action_set(s)
        assert got_actions == exp_actions, (
            f"GlueTableAndDatabaseAccess actions mismatch:\n"
            f"  expected: {sorted(exp_actions)}\n"
            f"  got:      {sorted(got_actions)}\n"
            "OPT-GLUE-EXTRA-ACTION: glue:DeleteTable added → got has 4 actions → FAIL ✓."
        )

        exp_resources = {
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:catalog",
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:database/cms_staging_fwe_lake",
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:table/cms_staging_fwe_lake/active_dtc_snapshots",
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:table/cms_staging_fwe_lake/location_samples",
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:table/cms_staging_fwe_lake/sample_errors",
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:table/cms_staging_fwe_lake/signal_samples",
        }
        got_resources = _f8_resource_set(s, bucket_lid, key_lid)
        assert got_resources == exp_resources, (
            f"GlueTableAndDatabaseAccess resources mismatch:\n"
            f"  expected: {sorted(exp_resources)}\n"
            f"  got:      {sorted(got_resources)}\n"
            "OPT-GLUE-EXTRA-RES: table/<db>/* wildcard adds a 6th element → FAIL ✓."
        )

    def test_optimizer_exact_OptimizerLogs(self, template):
        """OptimizerLogs: exactly 3 log actions on 3 Glue Iceberg log group ARNs."""
        _, bucket_lid, key_lid, idx = self._setup(template)
        s = idx.get("OptimizerLogs")
        assert s is not None, "OptimizerLogs statement not found"
        assert _f8_action_set(s) == {
            "logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"
        }, (
            f"OptimizerLogs actions mismatch: {_f8_action_set(s)!r}"
        )
        assert _f8_resource_set(s, bucket_lid, key_lid) == {
            "arn:${AWS::Partition}:logs:us-west-2:123456789012:log-group:/aws-glue/iceberg-compaction/logs:*",
            "arn:${AWS::Partition}:logs:us-west-2:123456789012:log-group:/aws-glue/iceberg-orphan-file-deletion/logs:*",
            "arn:${AWS::Partition}:logs:us-west-2:123456789012:log-group:/aws-glue/iceberg-retention/logs:*",
        }, (
            f"OptimizerLogs resources mismatch: {_f8_resource_set(s, bucket_lid, key_lid)!r}"
        )

    def test_optimizer_exact_KmsAccess(self, template):
        """KmsAccess: exactly {kms:Decrypt, kms:GenerateDataKey} on <KeyArn> only."""
        _, bucket_lid, key_lid, idx = self._setup(template)
        s = idx.get("KmsAccess")
        assert s is not None, "KmsAccess statement not found"
        assert _f8_action_set(s) == {"kms:Decrypt", "kms:GenerateDataKey"}, (
            f"KmsAccess actions mismatch: {_f8_action_set(s)!r}"
        )
        assert _f8_resource_set(s, bucket_lid, key_lid) == {"<KeyArn>"}, (
            f"KmsAccess resources mismatch: {_f8_resource_set(s, bucket_lid, key_lid)!r}"
        )


# ── F8.1: Handler role exact statements ───────────────────────────────────────

class TestHandlerRoleExactIAMStatements:
    """F8.1: table-creator handler role IAM statements compared as exact sets.

    The handler role (trust: lambda.amazonaws.com, linked to Handler='handler.handler')
    must have EXACTLY the four statements below.
    """

    def _setup(self, template):
        role_lid = _f8_find_handler_role_lid(template)
        stmts = _f8_all_stmts(template, role_lid)
        bucket_lid = _f8_find_lake_bucket_lid(template)
        key_lid = _f8_find_lake_key_lid(template)
        idx = {_f8_stmt_key(s): s for s in stmts}
        return stmts, bucket_lid, key_lid, idx

    def test_handler_exact_statement_count(self, template):
        """Handler role must have EXACTLY 5 inline policy statements (S3TableMetadataDelete added
        2026-12-05, review-fix-tc-cycle1 W2)."""
        stmts, _, _, idx = self._setup(template)
        assert len(stmts) == 5, (
            f"Handler role must have exactly 5 statements; got {len(stmts)}. "
            f"Keys: {sorted(idx.keys())}"
        )

    def test_handler_exact_statement_sids(self, template):
        """Handler role statement keys must match exactly."""
        _, _, _, idx = self._setup(template)
        expected = {"GlueCreateTable", "GlueGetTable", "S3TableMetadata", "S3TableMetadataDelete",
                    "KmsTableMetadata"}
        assert set(idx.keys()) == expected, (
            f"Handler role statement keys mismatch.\n"
            f"  Expected: {sorted(expected)}\n"
            f"  Got:      {sorted(idx.keys())}"
        )

    def test_handler_exact_GlueCreateTable(self, template):
        """GlueCreateTable: exactly {glue:CreateTable} on catalog + db + 3 table ARNs."""
        _, bucket_lid, key_lid, idx = self._setup(template)
        s = idx.get("GlueCreateTable")
        assert s is not None, "GlueCreateTable statement not found"
        assert _f8_action_set(s) == {"glue:CreateTable"}, (
            f"GlueCreateTable actions mismatch: {_f8_action_set(s)!r}"
        )
        assert _f8_resource_set(s, bucket_lid, key_lid) == {
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:catalog",
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:database/cms_staging_fwe_lake",
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:table/cms_staging_fwe_lake/active_dtc_snapshots",
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:table/cms_staging_fwe_lake/location_samples",
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:table/cms_staging_fwe_lake/sample_errors",
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:table/cms_staging_fwe_lake/signal_samples",
        }, (
            f"GlueCreateTable resources mismatch: "
            f"{sorted(_f8_resource_set(s, bucket_lid, key_lid))!r}"
        )

    def test_handler_exact_GlueGetTable(self, template):
        """GlueGetTable: exactly {glue:GetTable} on catalog + db + 3 table ARNs."""
        _, bucket_lid, key_lid, idx = self._setup(template)
        s = idx.get("GlueGetTable")
        assert s is not None, "GlueGetTable statement not found"
        assert _f8_action_set(s) == {"glue:GetTable"}, (
            f"GlueGetTable actions mismatch: {_f8_action_set(s)!r}"
        )
        assert _f8_resource_set(s, bucket_lid, key_lid) == {
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:catalog",
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:database/cms_staging_fwe_lake",
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:table/cms_staging_fwe_lake/active_dtc_snapshots",
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:table/cms_staging_fwe_lake/location_samples",
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:table/cms_staging_fwe_lake/sample_errors",
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:table/cms_staging_fwe_lake/signal_samples",
        }, (
            f"GlueGetTable resources mismatch: "
            f"{sorted(_f8_resource_set(s, bucket_lid, key_lid))!r}"
        )

    def test_handler_exact_S3TableMetadata(self, template):
        """S3TableMetadata: exactly {GetObject, ListBucket, PutObject} on bucket + 3 prefixes."""
        _, bucket_lid, key_lid, idx = self._setup(template)
        s = idx.get("S3TableMetadata")
        assert s is not None, "S3TableMetadata statement not found"
        assert _f8_action_set(s) == {"s3:GetObject", "s3:ListBucket", "s3:PutObject"}, (
            f"S3TableMetadata actions mismatch: {_f8_action_set(s)!r}"
        )
        assert _f8_resource_set(s, bucket_lid, key_lid) == {
            "<BucketArn>",
            "<BucketArn>/active_dtc_snapshots/*",
            "<BucketArn>/errors/*",
            "<BucketArn>/location_samples/*",
            "<BucketArn>/signal_samples/*",
        }, (
            f"S3TableMetadata resources mismatch: "
            f"{sorted(_f8_resource_set(s, bucket_lid, key_lid))!r}"
        )

    def test_handler_exact_S3TableMetadataDelete(self, template):
        """S3TableMetadataDelete: exactly {s3:DeleteObject} on the 4 tables' metadata/ prefixes, never
        the bucket ARN, the data files or a wider prefix (review-fix-tc-cycle1 W2;
        security-review-fix-tc-cycle1 W1; Glue's Iceberg CreateTable prerequisites). Stage 4 (spec
        2026-12-02-fwe-edge-interfaces D4) adds active_dtc_snapshots, which the same handler creates."""
        _, bucket_lid, key_lid, idx = self._setup(template)
        s = idx.get("S3TableMetadataDelete")
        assert s is not None, "S3TableMetadataDelete statement not found"
        assert _f8_action_set(s) == {"s3:DeleteObject"}, (
            f"S3TableMetadataDelete actions mismatch: {_f8_action_set(s)!r}"
        )
        assert _f8_resource_set(s, bucket_lid, key_lid) == {
            "<BucketArn>/active_dtc_snapshots/metadata/*",
            "<BucketArn>/errors/metadata/*",
            "<BucketArn>/location_samples/metadata/*",
            "<BucketArn>/signal_samples/metadata/*",
        }, (
            f"S3TableMetadataDelete resources mismatch: "
            f"{sorted(_f8_resource_set(s, bucket_lid, key_lid))!r}"
        )

    def test_handler_exact_KmsTableMetadata(self, template):
        """KmsTableMetadata: exactly {kms:Decrypt, kms:GenerateDataKey} on <KeyArn>."""
        _, bucket_lid, key_lid, idx = self._setup(template)
        s = idx.get("KmsTableMetadata")
        assert s is not None, "KmsTableMetadata statement not found"
        assert _f8_action_set(s) == {"kms:Decrypt", "kms:GenerateDataKey"}, (
            f"KmsTableMetadata actions mismatch: {_f8_action_set(s)!r}"
        )
        assert _f8_resource_set(s, bucket_lid, key_lid) == {"<KeyArn>"}, (
            f"KmsTableMetadata resources mismatch: "
            f"{_f8_resource_set(s, bucket_lid, key_lid)!r}"
        )


# ===========================================================================
# F9.1 — Full role grant channel tests (review-g3-cycle3.md Critical)
# ===========================================================================
# The two helpers above (_f8_all_stmts for tables,
# _get_all_role_policy_statements for retention) only read AWS::IAM::Policy
# resources.  They miss:
#   - the role's own Properties.Policies  (inline policies)
#   - the role's ManagedPolicyArns
#   - AWS::IAM::ManagedPolicy resources that name the role
# _iam_grants.get_role_grants covers all four channels.

# _HERE is defined near the top of this file (Path(__file__).resolve().parent).
# pytest's import mode without __init__.py adds _HERE to sys.path automatically,
# so the import below resolves without manual sys.path manipulation.
from _iam_grants import get_role_grants  # noqa: E402  (placed after helpers above)


class TestOptimizerRoleGrantChannels:
    """F9.1: optimizer role must have no extra grants beyond its AWS::IAM::Policy docs.

    Mutants caught:
      MP-OPT: AWSGlueConsoleFullAccess added to the optimizer role.
        → test_optimizer_no_managed_policy_arns FAIL ✓
          (managed_policy_arns grows from [] to 1 element → == assertion fails)
    """

    def test_optimizer_no_managed_policy_arns(self, template):
        """Optimizer role must have no ManagedPolicyArns.

        MP-OPT caught: AWSGlueConsoleFullAccess added →
        managed_policy_arns == ['arn:...:AWSGlueConsoleFullAccess'] → FAIL ✓.
        """
        role_lid = _f8_find_optimizer_role_lid(template)
        grants = get_role_grants(template, role_lid)
        assert grants["managed_policy_arns"] == [], (
            "Optimizer role must have no ManagedPolicyArns; "
            f"got {grants['managed_policy_arns']!r}.\n"
            "MP-OPT: adding AWSGlueConsoleFullAccess widens the optimizer's scope "
            "without adding a statement the existing statement-count test can see."
        )

    def test_optimizer_no_inline_policies(self, template):
        """Optimizer role must have no inline policies (Properties.Policies on the role).

        Catches mutants that add grants directly to the role resource rather than
        via a separate AWS::IAM::Policy construct.
        """
        role_lid = _f8_find_optimizer_role_lid(template)
        grants = get_role_grants(template, role_lid)
        assert grants["inline_statements"] == [], (
            "Optimizer role must have no inline policy statements "
            f"(Properties.Policies); got {len(grants['inline_statements'])} stmt(s). "
            "Inline policies bypass the AWS::IAM::Policy-only check."
        )

    def test_optimizer_no_managed_policy_resources(self, template):
        """No AWS::IAM::ManagedPolicy in the template must name the optimizer role.

        Catches mutants that use iam.ManagedPolicy(roles=[optimizer_role], ...).
        """
        role_lid = _f8_find_optimizer_role_lid(template)
        grants = get_role_grants(template, role_lid)
        assert grants["managed_policy_statements"] == [], (
            "No AWS::IAM::ManagedPolicy must name the optimizer role; "
            f"found {len(grants['managed_policy_statements'])} stmt(s)."
        )


class TestHandlerRoleGrantChannels:
    """F9.1: handler role must have exactly AWSLambdaBasicExecutionRole and no extras.

    Mutants caught:
      MP-HANDLER: AmazonS3FullAccess added alongside AWSLambdaBasicExecutionRole.
        → test_handler_exact_managed_policy_arns FAIL ✓
          (managed_policy_arns grows from 1 to 2 elements → len assertion fails)
    """

    def test_handler_exact_managed_policy_arns(self, template):
        """Handler role must have exactly one managed policy: AWSLambdaBasicExecutionRole.

        MP-HANDLER caught: AmazonS3FullAccess added alongside AWSLambdaBasicExecutionRole →
        len(managed_policy_arns) == 2 → FAIL ✓.
        """
        role_lid = _f8_find_handler_role_lid(template)
        grants = get_role_grants(template, role_lid)
        arns = grants["managed_policy_arns"]
        assert len(arns) == 1, (
            f"Handler role must have exactly 1 ManagedPolicyArn; got {arns!r}.\n"
            "MP-HANDLER: AmazonS3FullAccess added → len == 2 → FAIL ✓."
        )
        assert "AWSLambdaBasicExecutionRole" in arns[0], (
            "Handler role's single managed policy must be AWSLambdaBasicExecutionRole; "
            f"got {arns[0]!r}."
        )

    def test_handler_no_inline_policies(self, template):
        """Handler role must have no inline policies (Properties.Policies on the role)."""
        role_lid = _f8_find_handler_role_lid(template)
        grants = get_role_grants(template, role_lid)
        assert grants["inline_statements"] == [], (
            "Handler role must have no inline policy statements; "
            f"got {len(grants['inline_statements'])} stmt(s)."
        )

    def test_handler_no_managed_policy_resources(self, template):
        """No AWS::IAM::ManagedPolicy in the template must name the handler role."""
        role_lid = _f8_find_handler_role_lid(template)
        grants = get_role_grants(template, role_lid)
        assert grants["managed_policy_statements"] == [], (
            "No AWS::IAM::ManagedPolicy must name the handler role; "
            f"found {len(grants['managed_policy_statements'])} stmt(s)."
        )


# ===========================================================================
# T5.2 — active_dtc_snapshots table (spec 2026-12-02-fwe-edge-interfaces)
# ===========================================================================
# "schema, partition, RETAIN" tests for the new active_dtc_snapshots table.
#
# Mutation T5.2-M-PART (partition on received_time):
#   Change: _PARTITION_FIELD_BY_TABLE["active_dtc_snapshots"] = "received_time_day"
#   → test_active_dtc_snapshots_partition_field_is_snapshot_time_day FAIL ✓ caught


class TestActiveDtcSnapshotsTable:
    """CDK-level schema / partition / RETAIN tests for active_dtc_snapshots (T5.2)."""

    def test_active_dtc_snapshots_has_three_optimizers(self, template):
        """active_dtc_snapshots must have exactly 3 optimizers in the template.

        Schema test: the CDK construct knows about the DTC table (adds compaction,
        retention and orphan optimizers for it, just as for the other three tables).
        """
        optimizers = _find_all(template, "AWS::Glue::TableOptimizer")
        dtc_opts = [
            o for o in optimizers
            if o.get("Properties", {}).get("TableName") == "active_dtc_snapshots"
        ]
        assert len(dtc_opts) == 3, (
            f"active_dtc_snapshots must have 3 optimizers (compaction, retention, "
            f"orphan_file_deletion); found {len(dtc_opts)}. T5.2: add the table to "
            f"_TABLES in fwe_lake_tables.py."
        )

    def test_active_dtc_snapshots_partition_field_is_snapshot_time_day(self):
        """Partition test: active_dtc_snapshots must use snapshot_time_day.

        _PARTITION_FIELD_BY_TABLE is consumed by the retention job config.
        Mutation T5.2-M-PART: changing to 'received_time_day' fails here ✓.
        """
        # Import directly from the CDK construct module (not the CloudFormation template)
        # so that this test checks the constant used by the retention job.
        from stacks.fwe_lake_tables import _PARTITION_FIELD_BY_TABLE
        assert "active_dtc_snapshots" in _PARTITION_FIELD_BY_TABLE, (
            "active_dtc_snapshots must be present in _PARTITION_FIELD_BY_TABLE. "
            "T5.2: add it to fwe_lake_tables.py."
        )
        assert _PARTITION_FIELD_BY_TABLE["active_dtc_snapshots"] == "snapshot_time_day", (
            f"active_dtc_snapshots partition field must be 'snapshot_time_day' "
            f"(day(snapshot_time)); got "
            f"{_PARTITION_FIELD_BY_TABLE['active_dtc_snapshots']!r}. "
            "Mutation T5.2-M-PART: changing to 'received_time_day' fails here ✓ caught."
        )

    def test_active_dtc_snapshots_custom_resource_has_retain_policy(self, template):
        """RETAIN test: the FweLakeTables custom resource must carry DeletionPolicy: Retain.

        The custom resource creates all tables (including active_dtc_snapshots).
        RemovalPolicy.RETAIN in CDK maps to DeletionPolicy: Retain in CloudFormation.
        This prevents accidental table deletion on CDK stack destroy.
        """
        cr_items = [
            (k, v) for k, v in template.get("Resources", {}).items()
            if v.get("Type") == "Custom::FweLakeTables"
        ]
        assert cr_items, "Custom::FweLakeTables resource not found in template"
        _, cr_res = cr_items[0]
        deletion_policy = cr_res.get("DeletionPolicy")
        assert deletion_policy == "Retain", (
            f"Custom::FweLakeTables must have DeletionPolicy=Retain "
            f"(RemovalPolicy.RETAIN); got {deletion_policy!r}. "
            "RETAIN prevents the table-creator resource from running Delete on "
            "cdk destroy — without it, tables could be dropped."
        )

    def test_active_dtc_snapshots_in_optimizer_role_glue_arns(self, template):
        """The optimizer IAM role must include active_dtc_snapshots in its Glue resources.

        Without this, the Glue table optimizer cannot read/write the DTC table's
        metadata and will fail every optimization run with AccessDenied.
        """
        # Find the optimizer role (trusted by glue.amazonaws.com)
        optimizer_role_key = None
        for k, v in _resources(template, "AWS::IAM::Role").items():
            assumed_by = json.dumps(v.get("Properties", {}).get("AssumeRolePolicyDocument", {}))
            if "glue.amazonaws.com" in assumed_by:
                optimizer_role_key = k
                break
        assert optimizer_role_key is not None, "Optimizer role not found in template"
        # Collect all resources from the optimizer role's separate IAM::Policy resource
        resources = set()
        for pol_v in _find_all(template, "AWS::IAM::Policy"):
            roles = pol_v["Properties"].get("Roles", [])
            if not any(optimizer_role_key in str(r) for r in roles):
                continue
            for stmt in pol_v["Properties"].get("PolicyDocument", {}).get("Statement", []):
                res_list = stmt.get("Resource", [])
                if isinstance(res_list, str):
                    res_list = [res_list]
                for item in res_list:
                    resources.add(json.dumps(item) if isinstance(item, dict) else str(item))
        assert any(
            "active_dtc_snapshots" in r for r in resources
        ), (
            "Optimizer IAM role must include active_dtc_snapshots table ARN in its resources. "
            f"Resources found: {sorted(str(r) for r in resources)}"
        )
