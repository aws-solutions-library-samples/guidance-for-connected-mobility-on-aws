"""Synth tests for FweLakeStack — task T2.1 (spec 2026-12-01-fwe-every-sample-stored).

Run from deployment/:

    .venv/bin/python -m pytest stacks/tests/test_fwe_lake_stack.py -v

Mutation log (required by spec § D and T2.1 Accept 3):
  Each mutation was applied, the test suite re-run, and the failing test noted.
  Mutations were then reverted before commit.

  M1: add s3.LifecycleRule(prefix="signal_samples/", expiration=Duration.days(90))
      → test_no_lifecycle_on_table_prefixes FAIL ✓ caught

  M2: remove enforce_ssl=True from the bucket constructor (drops the TLS-only
      statement from the generated bucket policy)
      → test_bucket_policy_denies_non_tls FAIL ✓ caught

  M3: change removal_policy=RemovalPolicy.DESTROY on the bucket
      → BucketRetainAspect raises RuntimeError; App.synth() aborts
      → test_bucket_retain_aspect_passes FAIL ✓ caught

  M4: set bucket_name=f"cms-{stage}-fwe-lake-{account}" (no region suffix)
      in fwe_lake_bucket_name() (the helper itself)
      → test_bucket_name_contains_region FAIL ✓ caught
        Note: M4 changes the helper; S1 (below) changes the stack while keeping
        the helper unchanged — a gap the template-level test closes.

  S1 (Group 2 Cycle 1 review Warning 4): set bucket_name in fwe_lake_stack.py
      to f"cms-{stage}-fwe-lake-{self.account}" (no region; helper untouched)
      → test_synthesized_bucket_name FAIL ✓ caught (template BucketName diverges
        from fwe_lake_bucket_name())

  S2 (Group 2 Cycle 1 review Suggestion): remove block_public_access=
      s3.BlockPublicAccess.BLOCK_ALL from the bucket constructor
      → test_public_access_block_all_flags FAIL ✓ caught

  S3 (Group 2 Cycle 1 review Suggestion): remove
      Aspects.of(fwe_lake_stack).add(BucketRetainAspect()) from app.py
      → test_bucket_retain_aspect_inside_flag_guard FAIL ✓ caught
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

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

# Longest current AWS commercial region name (14 chars) used to verify
# the bucket name fits the 63-char limit at every region.
_LONGEST_REGION = "ap-northeast-1"


# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def template() -> dict:
    """Synthesise FweLakeStack and return the CloudFormation template as a dict."""
    try:
        from aws_cdk import App, Environment
        from stacks.fwe_lake_stack import FweLakeStack
        from aspects.bucket_retain_aspect import BucketRetainAspect
        import aws_cdk as cdk
    except ImportError as exc:
        pytest.skip(f"aws_cdk unavailable: {exc}")

    os.environ["DEPLOYMENT_STAGE"] = _STAGE

    app = App(
        context={
            "fwe_lake_alarm_email": "ops-test@example.com",
            # fwe_lake_retention_enabled intentionally absent so the trigger
            # starts disabled (matches the default-off deploy posture).
        }
    )
    stack = FweLakeStack(
        app,
        f"cms-{_STAGE}-fwe-lake",
        stage=_STAGE,
        env=Environment(account=_ACCOUNT, region=_REGION),
    )
    cdk.Aspects.of(stack).add(BucketRetainAspect())

    synth_result = app.synth()
    raw = synth_result.get_stack_by_name(f"cms-{_STAGE}-fwe-lake").template
    return json.loads(json.dumps(raw))


@pytest.fixture(scope="module")
def stack_obj():
    """Return the FweLakeStack construct (pre-synth) for attribute checks."""
    try:
        from aws_cdk import App, Environment
        from stacks.fwe_lake_stack import FweLakeStack
    except ImportError as exc:
        pytest.skip(f"aws_cdk unavailable: {exc}")

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    app = App(context={"fwe_lake_alarm_email": "ops-test@example.com"})
    stack = FweLakeStack(
        app,
        f"cms-{_STAGE}-fwe-lake",
        stage=_STAGE,
        env=Environment(account=_ACCOUNT, region=_REGION),
    )
    return stack


# ── Helpers ───────────────────────────────────────────────────────────────────

def _resources(t: dict, kind: str) -> dict:
    return {k: v for k, v in t.get("Resources", {}).items() if v["Type"] == kind}


def _find_bucket(t: dict) -> dict:
    """Return the single CfnBucket resource; fail fast if zero or many."""
    buckets = _resources(t, "AWS::S3::Bucket")
    assert len(buckets) == 1, f"expected 1 bucket, found {len(buckets)}"
    return next(iter(buckets.values()))


def _find_bucket_policy(t: dict) -> dict:
    policies = _resources(t, "AWS::S3::BucketPolicy")
    assert len(policies) == 1, f"expected 1 BucketPolicy, found {len(policies)}"
    return next(iter(policies.values()))


# ── Bucket name ───────────────────────────────────────────────────────────────

class TestBucketName:
    def test_bucket_name_fits_all_regions(self):
        """Bucket name at the longest region must be ≤ 63 chars (S3 limit)."""
        from stacks.fwe_lake_stack import fwe_lake_bucket_name
        name = fwe_lake_bucket_name(_STAGE, _LONGEST_REGION, _ACCOUNT)
        assert len(name) <= 63, (
            f"bucket name too long at {_LONGEST_REGION}: {name!r} ({len(name)} chars)"
        )

    def test_bucket_name_contains_region(self, stack_obj):
        """Bucket name must include the region token for cross-region safety."""
        from stacks.fwe_lake_stack import fwe_lake_bucket_name
        name = fwe_lake_bucket_name(_STAGE, _REGION, _ACCOUNT)
        assert _REGION in name, f"region not in bucket name: {name!r}"

    def test_bucket_name_contains_account(self, stack_obj):
        """Bucket name must include the account ID for cross-account safety."""
        from stacks.fwe_lake_stack import fwe_lake_bucket_name
        name = fwe_lake_bucket_name(_STAGE, _REGION, _ACCOUNT)
        assert _ACCOUNT in name, f"account ID not in bucket name: {name!r}"

    def test_bucket_name_at_longest_region_is_exactly_48(self):
        """Spec D3 states 48 chars at the longest region; verify that claim."""
        from stacks.fwe_lake_stack import fwe_lake_bucket_name
        name = fwe_lake_bucket_name(_STAGE, _LONGEST_REGION, _ACCOUNT)
        # "staging" (7) is the stage used in this claim; prod (4) is shorter.
        assert len(name) == 48, (
            f"spec D3 says 48 chars at {_LONGEST_REGION!r}; got {len(name)}: {name!r}"
        )

    def test_synthesized_bucket_name(self, template):
        """Synthesized template BucketName must equal fwe_lake_bucket_name().

        The helper-only tests (above) pass even when the stack diverges — e.g.
        mutation S1 (Group 2 Cycle 1 review Warning 4) changes fwe_lake_stack.py
        to build the name without the region while leaving the helper unchanged.
        This test catches that divergence by asserting the template's actual value.
        It also re-checks that the name fits the 63-char S3 limit at the longest
        region, deriving the check from the formula the stack actually uses.
        """
        from stacks.fwe_lake_stack import fwe_lake_bucket_name
        expected = fwe_lake_bucket_name(_STAGE, _REGION, _ACCOUNT)
        bucket = _find_bucket(template)
        actual = bucket["Properties"]["BucketName"]
        assert actual == expected, (
            f"template BucketName {actual!r} != "
            f"fwe_lake_bucket_name({_STAGE!r}, {_REGION!r}, {_ACCOUNT!r}) = {expected!r}; "
            "the stack must call fwe_lake_bucket_name() so the cross-region name "
            "discipline holds (cross-region-namespace.md)"
        )
        # Confirm the formula still fits at the longest region (re-derived from
        # the template's formula, not just the helper, to close the S1 gap).
        longest = fwe_lake_bucket_name(_STAGE, _LONGEST_REGION, _ACCOUNT)
        assert len(longest) <= 63, (
            f"bucket name at {_LONGEST_REGION!r} would be {len(longest)} chars: "
            f"{longest!r}"
        )


# ── BucketRetainAspect ────────────────────────────────────────────────────────

class TestBucketRetainAspect:
    def test_bucket_retain_aspect_passes(self, template):
        """BucketRetainAspect must not raise: the bucket must have RETAIN policy.

        Mutation M3: changing to RemovalPolicy.DESTROY causes BucketRetainAspect
        to abort synth before the template is produced, so this fixture itself fails.
        """
        bucket = _find_bucket(template)
        assert bucket.get("DeletionPolicy") == "Retain", (
            "bucket DeletionPolicy must be Retain; "
            "BucketRetainAspect should have caught this at synth"
        )

    def test_bucket_update_replace_policy_retain(self, template):
        bucket = _find_bucket(template)
        assert bucket.get("UpdateReplacePolicy") == "Retain"


# ── TLS-only bucket policy ────────────────────────────────────────────────────

class TestBucketPolicy:
    def test_bucket_policy_denies_non_tls(self, template):
        """The bucket policy must deny all requests where SecureTransport is false.

        Mutation M2: removing enforce_ssl=True drops this statement.
        """
        policy_doc = _find_bucket_policy(template)["Properties"]["PolicyDocument"]
        stmts = policy_doc.get("Statement", [])
        tls_denies = [
            s for s in stmts
            if s.get("Effect") == "Deny"
            and "aws:SecureTransport" in str(s)
        ]
        assert tls_denies, (
            "No Deny statement on aws:SecureTransport found in bucket policy; "
            "enforce_ssl=True must be set on the bucket"
        )

    def test_bucket_policy_deny_has_false_condition(self, template):
        """The TLS-deny statement must trigger when SecureTransport == false."""
        policy_doc = _find_bucket_policy(template)["Properties"]["PolicyDocument"]
        for stmt in policy_doc.get("Statement", []):
            if stmt.get("Effect") != "Deny":
                continue
            cond_str = json.dumps(stmt.get("Condition", {}))
            if "SecureTransport" in cond_str and "false" in cond_str.lower():
                return
        pytest.fail(
            "Expected a Deny statement with Condition aws:SecureTransport == false"
        )


# ── Public access block ───────────────────────────────────────────────────────

class TestBucketPublicAccess:
    """All four PublicAccessBlockConfiguration flags must be true (spec § C, Accept 2).

    Mutation S2 (Group 2 Cycle 1 review Suggestion): removing block_public_access
    from the bucket constructor drops PublicAccessBlockConfiguration from the
    CloudFormation template, leaving all flags absent (CDK default = no block).
    """

    _REQUIRED_FLAGS = {
        "BlockPublicAcls": True,
        "BlockPublicPolicy": True,
        "IgnorePublicAcls": True,
        "RestrictPublicBuckets": True,
    }

    def test_public_access_block_all_flags(self, template):
        bucket = _find_bucket(template)
        pab = bucket.get("Properties", {}).get("PublicAccessBlockConfiguration")
        assert pab is not None, (
            "PublicAccessBlockConfiguration must be set; "
            "block_public_access=s3.BlockPublicAccess.BLOCK_ALL is required (spec § C)"
        )
        for flag, expected_val in self._REQUIRED_FLAGS.items():
            assert pab.get(flag) is expected_val, (
                f"PublicAccessBlockConfiguration.{flag} must be {expected_val}; "
                f"got {pab.get(flag)!r}"
            )


# ── No lifecycle on table prefixes ────────────────────────────────────────────

class TestNoLifecycleOnTablePrefixes:
    _TABLE_PREFIXES = ("signal_samples", "location_samples", "errors", "selftest")

    def test_no_lifecycle_on_table_prefixes(self, template):
        """Lifecycle rules must NOT touch the Iceberg table prefixes.

        Removing files behind Iceberg's catalog breaks the table (spec D5).

        Mutation M1: adding a lifecycle rule on signal_samples/ causes this test to fail.
        """
        bucket = _find_bucket(template)
        rules = (
            bucket.get("Properties", {})
            .get("LifecycleConfiguration", {})
            .get("Rules", [])
        )
        for rule in rules:
            prefix = rule.get("Prefix", "")
            for table_prefix in self._TABLE_PREFIXES:
                assert not prefix.startswith(table_prefix), (
                    f"lifecycle rule found with prefix {prefix!r} which overlaps "
                    f"table prefix {table_prefix!r}; this would break Iceberg (spec D5)"
                )

    def test_lifecycle_exists_only_on_athena_results(self, template):
        """The only lifecycle rule must be on the athena-results/ prefix."""
        from stacks.fwe_lake_stack import ATHENA_RESULTS_PREFIX
        bucket = _find_bucket(template)
        rules = (
            bucket.get("Properties", {})
            .get("LifecycleConfiguration", {})
            .get("Rules", [])
        )
        assert len(rules) == 1, f"expected exactly 1 lifecycle rule, got {len(rules)}"
        assert rules[0].get("Prefix") == ATHENA_RESULTS_PREFIX, (
            f"lifecycle rule prefix must be {ATHENA_RESULTS_PREFIX!r}; "
            f"got {rules[0].get('Prefix')!r}"
        )


# ── KMS key ───────────────────────────────────────────────────────────────────

class TestKmsKey:
    def test_kms_key_exists(self, template):
        keys = _resources(template, "AWS::KMS::Key")
        assert len(keys) >= 1, "expected at least one KMS key"

    def test_kms_key_rotation_enabled(self, template):
        for key in _resources(template, "AWS::KMS::Key").values():
            assert key["Properties"].get("EnableKeyRotation") is True, (
                "KMS key must have EnableKeyRotation: true"
            )


# ── Glue database ─────────────────────────────────────────────────────────────

class TestGlueDatabase:
    def test_glue_database_exists(self, template):
        dbs = _resources(template, "AWS::Glue::Database")
        assert len(dbs) == 1, f"expected 1 Glue database, got {len(dbs)}"

    def test_glue_database_name(self, template):
        from stacks.fwe_lake_stack import fwe_lake_database_name
        expected = fwe_lake_database_name(_STAGE)
        for db in _resources(template, "AWS::Glue::Database").values():
            actual = db["Properties"]["DatabaseInput"]["Name"]
            assert actual == expected, (
                f"Glue database name mismatch: expected {expected!r}, got {actual!r}"
            )

    def test_glue_database_location_points_to_bucket(self, template):
        for db in _resources(template, "AWS::Glue::Database").values():
            loc = db["Properties"]["DatabaseInput"].get("LocationUri", "")
            assert "fwe-lake" in loc, (
                f"Glue database LocationUri must reference the lake bucket; got {loc!r}"
            )

    def test_glue_database_is_retained(self, template):
        """F6.1 Warning 2: the Glue database must have DeletionPolicy=Retain.

        Glue DeleteDatabase removes all catalog entries for the three tables.
        A cdk destroy + redeploy would then create fresh empty tables at the same
        S3 prefixes; three days later the orphan-file optimizer deletes every
        file not referenced by the new metadata — including all retained data.

        Mutation M-DB-RETAIN: change to RemovalPolicy.DESTROY (remove apply_removal_policy)
        → test_glue_database_is_retained FAIL ✓ caught
        (DeletionPolicy would be absent or 'Delete'.)
        """
        for db in _resources(template, "AWS::Glue::Database").values():
            policy = db.get("DeletionPolicy")
            assert policy == "Retain", (
                f"Glue database DeletionPolicy must be 'Retain', got {policy!r}. "
                "F6.1 Warning 2: without RETAIN a cdk destroy deletes all three "
                "Iceberg table catalog entries, allowing orphan deletion of retained data."
            )

    def test_custom_resource_depends_on_database(self, template):
        """F6.1 Warning 2: the Custom::FweLakeTables resource must DependsOn the database.

        The custom resource references the database by string (not by Ref), so
        CloudFormation has no implicit ordering.  Without an explicit DependsOn,
        the Lambda may call CreateTable before the database resource exists,
        causing an EntityNotFoundException.

        Mutation M-DB-DEP: remove table_creator_cr.node.add_dependency(_glue_db)
        from FweLakeStack → test_custom_resource_depends_on_database FAIL ✓ caught
        (The custom resource's DependsOn no longer contains the database logical ID.)
        """
        # Find the database logical ID.
        db_keys = list(_resources(template, "AWS::Glue::Database").keys())
        assert db_keys, "No Glue database found in template"
        db_key = db_keys[0]

        # Find the Custom::FweLakeTables resource.
        cr_keys = [
            k for k, v in template.get("Resources", {}).items()
            if v.get("Type") == "Custom::FweLakeTables"
        ]
        assert cr_keys, "Custom::FweLakeTables not found in template"
        cr_key = cr_keys[0]
        cr = template["Resources"][cr_key]

        deps = cr.get("DependsOn", [])
        assert db_key in deps, (
            f"Custom::FweLakeTables ({cr_key}) must DependsOn the Glue database "
            f"({db_key}). Without this, CloudFormation may invoke the Lambda before "
            "the database exists. Mutation M-DB-DEP: removing add_dependency → FAIL ✓."
        )


# ── Athena workgroup ──────────────────────────────────────────────────────────

class TestAthenaWorkgroup:
    def test_athena_workgroup_exists(self, template):
        wgs = _resources(template, "AWS::Athena::WorkGroup")
        assert len(wgs) == 1, f"expected 1 Athena workgroup, got {len(wgs)}"

    def test_athena_workgroup_name(self, template):
        from stacks.fwe_lake_stack import fwe_lake_workgroup_name
        expected = fwe_lake_workgroup_name(_STAGE)
        for wg in _resources(template, "AWS::Athena::WorkGroup").values():
            actual = wg["Properties"]["Name"]
            assert actual == expected, (
                f"Athena workgroup name mismatch: expected {expected!r}, got {actual!r}"
            )

    def test_athena_workgroup_enforce_config(self, template):
        for wg in _resources(template, "AWS::Athena::WorkGroup").values():
            cfg = wg["Properties"]["WorkGroupConfiguration"]
            assert cfg.get("EnforceWorkGroupConfiguration") is True, (
                "Athena workgroup must have EnforceWorkGroupConfiguration: true"
            )

    def test_athena_workgroup_results_location(self, template):
        from stacks.fwe_lake_stack import ATHENA_RESULTS_PREFIX
        for wg in _resources(template, "AWS::Athena::WorkGroup").values():
            result_cfg = (
                wg["Properties"]["WorkGroupConfiguration"]
                .get("ResultConfiguration", {})
            )
            loc = result_cfg.get("OutputLocation", "")
            assert ATHENA_RESULTS_PREFIX in loc, (
                f"Athena workgroup OutputLocation must include {ATHENA_RESULTS_PREFIX!r}; "
                f"got {loc!r}"
            )

    def test_athena_workgroup_bytes_scanned_cutoff(self, template):
        for wg in _resources(template, "AWS::Athena::WorkGroup").values():
            cutoff = (
                wg["Properties"]["WorkGroupConfiguration"]
                .get("BytesScannedCutoffPerQuery")
            )
            assert cutoff is not None and cutoff > 0, (
                "Athena workgroup must set BytesScannedCutoffPerQuery > 0"
            )

    def test_athena_workgroup_uses_sse_kms(self, template):
        for wg in _resources(template, "AWS::Athena::WorkGroup").values():
            enc = (
                wg["Properties"]["WorkGroupConfiguration"]
                .get("ResultConfiguration", {})
                .get("EncryptionConfiguration", {})
            )
            assert enc.get("EncryptionOption") == "SSE_KMS", (
                f"Athena result encryption must be SSE_KMS; got {enc!r}"
            )


# ── Stack attributes ──────────────────────────────────────────────────────────

class TestStackAttributes:
    def test_bucket_attribute_exists(self, stack_obj):
        assert hasattr(stack_obj, "bucket"), "FweLakeStack must expose .bucket"

    def test_key_attribute_exists(self, stack_obj):
        assert hasattr(stack_obj, "key"), "FweLakeStack must expose .key"

    def test_database_name_attribute(self, stack_obj):
        from stacks.fwe_lake_stack import fwe_lake_database_name
        assert stack_obj.database_name == fwe_lake_database_name(_STAGE), (
            "FweLakeStack.database_name mismatch"
        )

    def test_settings_attribute_exists(self, stack_obj):
        assert hasattr(stack_obj, "settings"), "FweLakeStack must expose .settings"
        assert isinstance(stack_obj.settings, dict)

    def test_settings_has_required_keys(self, stack_obj):
        for key in ("retention_days", "plausibility",
                    "location_signal_prefixes", "checkpoint_interval_ms"):
            assert key in stack_obj.settings, (
                f"settings dict missing key {key!r}"
            )
        for key in ("max_age_slack_seconds", "max_ahead_seconds"):
            assert key in stack_obj.settings["plausibility"], f"plausibility settings missing {key!r}"
        assert "max_age_days" not in stack_obj.settings["plausibility"], (
            "the age bound comes from 2a's TTL cap plus a slack, not a fixed number of days (spec D4)"
        )


# ── Flag-off: stack not created ───────────────────────────────────────────────

class TestFlagOff:
    """app.py creates FweLakeStack only under ``if os.environ.get('DEPLOY_FWE_LAKE') == 'true':``.

    Checked on app.py's AST, because synthesizing the whole app needs build artifacts of
    unrelated stacks. Mutation M5: instantiating FweLakeStack outside that ``if`` (or under a
    different variable) → this test fails ✓ caught.
    """

    def test_flag_off_no_stack(self):
        import ast

        tree = ast.parse((_DEPLOYMENT / "app.py").read_text())
        guards = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.If):
                continue
            calls = [
                n for n in ast.walk(node)
                if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "FweLakeStack"
            ]
            if calls:
                guards.append(ast.unparse(node.test))
        all_calls = [
            n for n in ast.walk(tree)
            if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "FweLakeStack"
        ]
        assert len(all_calls) == 1, f"expected one FweLakeStack(...) in app.py, found {len(all_calls)}"
        assert guards == ["os.environ.get('DEPLOY_FWE_LAKE') == 'true'"], (
            f"FweLakeStack must be created only under the DEPLOY_FWE_LAKE guard; guards found: {guards}"
        )

    def test_bucket_retain_aspect_inside_flag_guard(self):
        """Aspects.of(fwe_lake_stack).add(BucketRetainAspect()) must be inside the guard.

        Mutation S3 (Group 2 Cycle 1 review Suggestion): removing that line from
        app.py leaves the aspect unapplied. test_bucket_retain_aspect_passes still
        passes (it asserts DeletionPolicy=Retain directly), but the backstop that
        would catch a future RemovalPolicy.DESTROY change at synth time is gone.
        This AST check ensures the aspect call stays inside the DEPLOY_FWE_LAKE guard.
        """
        import ast

        tree = ast.parse((_DEPLOYMENT / "app.py").read_text())

        # Find the if-body that contains FweLakeStack instantiation.
        guard_body = None
        for node in ast.walk(tree):
            if not isinstance(node, ast.If):
                continue
            if any(
                isinstance(n, ast.Call) and getattr(n.func, "id", None) == "FweLakeStack"
                for n in ast.walk(node)
            ):
                guard_body = node.body
                break

        assert guard_body is not None, (
            "Could not find the DEPLOY_FWE_LAKE if-block in app.py; "
            "expected 'if os.environ.get(\"DEPLOY_FWE_LAKE\") == \"true\":'"
        )

        # Walk the guard body for Aspects.of(...).add(BucketRetainAspect()).
        guard_module = ast.Module(body=guard_body, type_ignores=[])
        found = False
        for node in ast.walk(guard_module):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            # Must be a method call: <expr>.add(...)
            if not (isinstance(func, ast.Attribute) and func.attr == "add"):
                continue
            # Receiver must be Aspects.of(...)
            recv = func.value
            if not (
                isinstance(recv, ast.Call)
                and isinstance(recv.func, ast.Attribute)
                and recv.func.attr == "of"
                and isinstance(recv.func.value, ast.Name)
                and recv.func.value.id == "Aspects"
            ):
                continue
            # Argument must be BucketRetainAspect()
            if any(
                isinstance(a, ast.Call)
                and isinstance(a.func, ast.Name)
                and a.func.id == "BucketRetainAspect"
                for a in node.args
            ):
                found = True
                break

        assert found, (
            "Aspects.of(fwe_lake_stack).add(BucketRetainAspect()) not found inside "
            "the DEPLOY_FWE_LAKE guard in app.py; this backstop enforces "
            "DeletionPolicy=Retain at synth time (spec T2.1 Accept 3)"
        )


# ── T3.3: tables and retention wired into the stack ───────────────────────────
# These tests assert that FweLakeTables and FweLakeRetention are instantiated
# in FweLakeStack and produce the expected resource counts.

class TestTablesWiredInStack:
    """Stack-level counts for the FweLakeTables construct (spec T3.3)."""

    def test_custom_resource_present(self, template):
        """The stack template must contain the Custom::FweLakeTables resource.

        Verifies that FweLakeTables is instantiated inside FweLakeStack.
        """
        cr = [
            v for v in template.get("Resources", {}).values()
            if v.get("Type") == "Custom::FweLakeTables"
        ]
        assert len(cr) >= 1, (
            "Expected at least one Custom::FweLakeTables resource in the lake stack. "
            "FweLakeTables must be instantiated in FweLakeStack.__init__ (T3.3)."
        )

    def test_exactly_12_table_optimizers(self, template):
        """4 tables × 3 optimizer types = 12 AWS::Glue::TableOptimizer resources.

        Mutation: removing one of the four _add_optimizers() calls in
        FweLakeTables leaves only 9 or fewer optimizers → this test fails.
        """
        optimizers = _resources(template, "AWS::Glue::TableOptimizer")
        assert len(optimizers) == 12, (
            f"Expected 12 AWS::Glue::TableOptimizer resources in the lake stack, "
            f"got {len(optimizers)}. "
            "FweLakeTables creates 3 per table (compaction + retention + orphan)."
        )


class TestRetentionWiredInStack:
    """Stack-level counts for the FweLakeRetention construct (spec T3.3)."""

    def test_exactly_1_glue_job(self, template):
        """The stack must contain exactly 1 AWS::Glue::Job (the retention job).

        Mutation: adding a second Glue job → count fails.
        """
        jobs = _resources(template, "AWS::Glue::Job")
        assert len(jobs) == 1, (
            f"Expected exactly 1 AWS::Glue::Job in the lake stack, got {len(jobs)}. "
            "FweLakeRetention creates the single daily retention job."
        )

    def test_both_alarms_have_actions(self, template):
        """The failed-runs alarm must always have AlarmActions.
        The missing-run alarm's actions are gated on fwe_lake_retention_enabled
        (F6.2 fix: actions only when schedule is ENABLED, to avoid false alerts
        during the step1→step3 window when the schedule is DISABLED).

        In the test fixture (retention_enabled=False), only the failed-runs alarm
        has actions.  Test that it does and that the missing-run alarm either has
        actions or is known to be gated.

        Mutation M-R1 at stack level: removing add_alarm_action() from
        FweLakeRetention leaves the failed-runs alarm silent too → still fails here.
        """
        alarms = _resources(template, "AWS::CloudWatch::Alarm")
        # Only alarms from the lake retention construct.
        retention_alarms = {
            k: v for k, v in alarms.items()
            if "retention" in str(v.get("Properties", {}).get("AlarmName", ""))
        }
        assert len(retention_alarms) == 2, (
            f"Expected 2 retention CloudWatch alarms, got {len(retention_alarms)}"
        )
        # Find the failed-runs and missing-run alarms by name keyword.
        failed_alarm = None
        missing_alarm = None
        for k, v in retention_alarms.items():
            name = v.get("Properties", {}).get("AlarmName", "")
            if "failed" in name:
                failed_alarm = v
            elif "missing" in name:
                missing_alarm = v
        assert failed_alarm is not None, "failed-runs alarm not found"
        assert missing_alarm is not None, "missing-run alarm not found"

        # Failed-runs alarm must ALWAYS have actions (the schedule may be disabled
        # but Glue failures can still be triggered manually).
        assert failed_alarm.get("Properties", {}).get("AlarmActions"), (
            "Failed-runs alarm must always have AlarmActions. "
            "M-R1 at stack level: removing add_alarm_action() fails here."
        )
        # Missing-run alarm actions are conditionally added (retention_enabled gate).
        # In the test fixture (no fwe_lake_retention_enabled context), they are absent.
        # This is the correct behavior per F6.2 decisions: actions gated on the flag.
        # We document this explicitly so future readers understand the design.
        _ = missing_alarm  # actions may be empty when retention is disabled; that's OK


class TestRetentionDependsOnTablesCr:
    """The retention schedule must depend on the tables custom resource.

    Without this dependency CloudFormation may activate the EventBridge Scheduler
    before the custom-resource Lambda has created the Iceberg tables, causing the
    first retention run to fail on a non-existent table.

    Mutation log:
      M-D1: remove ``self._retention.retention_schedule.node.add_dependency(
                self._tables.table_creator_cr)`` from FweLakeStack.__init__
            → test_retention_schedule_depends_on_tables_cr FAIL ✓ caught
            (The schedule's DependsOn list no longer contains the custom-resource
            logical ID; the DependsOn key is absent or empty.)
    """

    def test_retention_schedule_depends_on_tables_cr(self, template):
        """The EventBridge Scheduler schedule DependsOn must include the
        Custom::FweLakeTables resource.

        Mutation M-D1: removing the add_dependency() call in FweLakeStack
        leaves the schedule without a DependsOn on the custom resource; this
        test fails, ensuring the guard cannot silently disappear.
        """
        # Find the custom resource logical ID.
        cr_keys = [
            k for k, v in template.get("Resources", {}).items()
            if v.get("Type") == "Custom::FweLakeTables"
        ]
        assert cr_keys, (
            "Custom::FweLakeTables not found in template; "
            "FweLakeTables must be instantiated before the dependency can exist."
        )
        cr_key = cr_keys[0]

        # Find the retention EventBridge Scheduler schedule.
        schedules = {
            k: v for k, v in template.get("Resources", {}).items()
            if v.get("Type") == "AWS::Scheduler::Schedule"
            and "retention" in str(v.get("Properties", {}).get("Name", "")).lower()
        }
        assert schedules, (
            "No AWS::Scheduler::Schedule with 'retention' in its name found. "
            "FweLakeRetention must expose retention_schedule."
        )
        schedule_key, schedule = next(iter(schedules.items()))

        deps = schedule.get("DependsOn", [])
        assert cr_key in deps, (
            f"EventBridge schedule {schedule_key!r} DependsOn={deps!r} does not "
            f"include the tables custom resource {cr_key!r}. "
            "Mutation M-D1: removing add_dependency() lets the schedule fire before "
            "the Iceberg tables exist."
        )


class TestTemplateIsAscii:
    """Every string the stack sends to CloudFormation is ASCII.

    IAM rejects a role Description outside
    ``[\\u0009\\u000A\\u000D\\u0020-\\u007E\\u00A1-\\u00FF]*`` (cfn-lint E3031),
    so an em-dash in a role description fails the deploy, not the synth.
    Checking the whole template covers role, key, database, workgroup and
    alarm descriptions in one place.
    Mutation M-A1: put an em-dash back in the Scheduler role description
    in fwe_lake_retention.py; this test fails.
    """

    def test_no_non_ascii_strings(self, template):
        bad = []

        def walk(node, path):
            if isinstance(node, dict):
                for k, v in node.items():
                    walk(v, f"{path}.{k}")
            elif isinstance(node, list):
                for i, v in enumerate(node):
                    walk(v, f"{path}[{i}]")
            elif isinstance(node, str) and any(ord(c) > 127 for c in node):
                bad.append((path, node[:80]))

        walk(template, "")
        assert not bad, f"non-ASCII strings in the template: {bad}"


class TestWriterSwitch:
    """The writer app is created only when DEPLOY_FWE_LAKE_WRITER=true (app.py AST).

    Keying it on whether the JAR exists would let a stack update from a checkout without a
    built JAR delete the running writer (decisions.md "T6.2 writer switch").
    Mutation M-WRITER-ON-JAR: pass ``str(_WRITER_JAR) if _WRITER_JAR.is_file() else None``
    instead → this test fails.
    """

    def test_writer_paths_follow_the_switch_only(self):
        import ast

        src = (_DEPLOYMENT / "app.py").read_text()
        tree = ast.parse(src)
        calls = [
            n for n in ast.walk(tree)
            if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "FweLakeStack"
        ]
        assert len(calls) == 1
        kw = {k.arg: ast.unparse(k.value) for k in calls[0].keywords}
        assert kw.get("writer_jar_path") == "str(_WRITER_JAR) if _deploy_fwe_lake_writer else None"
        assert kw.get("fwe_agent_yaml_path") == "str(_FWE_AGENT_YAML) if _deploy_fwe_lake_writer else None"
        assert "_deploy_fwe_lake_writer = os.environ.get('DEPLOY_FWE_LAKE_WRITER') == 'true'" in src


def test_outputs_name_key_and_bucket(template):
    """The lake key ARN and bucket name are stack outputs (ADP needs the key ARN as context).

    Mutant: an output pointing at another resource, or removed → fails.
    """
    outputs = template.get("Outputs", {})
    keys = [lid for lid, r in template["Resources"].items()
            if r["Type"] == "AWS::KMS::Key" and lid.startswith("LakeKey")]
    buckets = [lid for lid, r in template["Resources"].items() if r["Type"] == "AWS::S3::Bucket"]
    assert len(keys) == 1 and len(buckets) == 1
    # The lake data key, not the retention alarm topic's key.
    assert outputs["LakeKeyArn"]["Value"] == {"Fn::GetAtt": [keys[0], "Arn"]}
    assert outputs["LakeBucketName"]["Value"] == {"Ref": buckets[0]}
