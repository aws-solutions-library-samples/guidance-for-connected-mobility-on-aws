"""FweLakeTables CDK construct — task T2.3 (spec 2026-12-01-fwe-every-sample-stored).

Creates the Glue Iceberg tables and table optimizers for the FWE sample lake.

Tables (each with OpenTableFormatInput + CreateIcebergTableInput at deploy time):
  signal_samples        — partition day(sample_time), prefix signal_samples/
  location_samples      — partition day(sample_time), prefix location_samples/
  sample_errors         — partition day(received_time), prefix errors/
  active_dtc_snapshots  — partition day(snapshot_time), prefix active_dtc_snapshots/

Optimizers (3 per table, 12 total):
  compaction  — strategy "sort" (uses table's WriteOrder; set via property override
                because CfnTableOptimizer.IcebergCompactionConfigurationProperty is
                not in CDK 2.257.0; added in 2.262.0 per docs/tech.md (d))
                Key name: "Strategy" (PascalCase per AWS::Glue::TableOptimizer CFN schema)
  retention   — 7 days, keep ≥1 snapshot, clean expired files
  orphan      — 3-day orphan file retention

Optimizer IAM role permissions (docs/tech.md § (d); F6.1 Critical 2 corrections):
  S3: Get/Put/Delete on four table prefixes; ListBucket on the bucket
  Glue: GetTable, UpdateTable, GetDatabase on table+database+catalog ARNs (all three
        hierarchy levels required — Glue authorises table actions against table, its
        database and the catalog; granting on table ARN alone is not enough)
  CloudWatch Logs: Create/PutLogEvents on /aws-glue/iceberg-compaction/logs,
                   /aws-glue/iceberg-retention/logs,
                   /aws-glue/iceberg-orphan-file-deletion/logs
  KMS: Decrypt, GenerateDataKey on the lake key
  LakeFormation: NOT included — us-west-2 runs in IAM mode, not Lake Formation mode;
                 lakeformation:GetDataAccess requires "*" as resource (no scope) so
                 omitting it removes an unnecessary permission.

Custom-resource Lambda:
  Python 3.12, bundled with boto3==1.43.105 (the runtime's boto3 predates
  CreateIcebergTableInput; precedent: iot_lifecycle_events/requirements.txt).
  The Lambda itself lives in services/fwe_lake/table_creator/handler.py.

  F5.1 Fix 1: The custom resource goes through custom_resources.Provider
  (on_event_handler=handler_fn).  The service token is the Provider's framework
  Lambda, not the handler Lambda directly.  Without Provider, CloudFormation
  invokes the handler directly but waits for a callback to its pre-signed URL
  that never arrives — the deployment times out after one hour.

  F5.1 Fix 4: All manually constructed ARNs use stack.partition (not "arn:aws")
  so the construct works in GovCloud and China partitions.

Construct takes the stack's bucket, key, and database_name (see FweLakeStack).
Tables and optimizers depend on the custom resource (via node.add_dependency).
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from aws_cdk import (
    CustomResource,
    Duration,
    RemovalPolicy,
    Stack,
    aws_glue as glue,
    aws_iam as iam,
    aws_kms as kms,
    aws_lambda as lambda_,
    aws_s3 as s3,
    custom_resources as cr,
)
from constructs import Construct

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
_THIS = Path(__file__).resolve()
_DEPLOYMENT = _THIS.parent.parent             # deployment/
_HANDLER_SRC = (
    _DEPLOYMENT.parent
    / "services"
    / "fwe_lake"
    / "table_creator"
)
_BUILD_DIR = _DEPLOYMENT / "stacks" / ".build" / "fwe_lake_table_creator"

# Lambda platform / runtime — must match the Function's runtime below.
_LAMBDA_RUNTIME = lambda_.Runtime.PYTHON_3_12
_PIP_PLATFORM = "manylinux2014_x86_64"
_PIP_PYTHON_VERSION = "3.12"


# ---------------------------------------------------------------------------
# Lambda asset bundling
# ---------------------------------------------------------------------------

def _bundle_table_creator_lambda() -> str:
    """Stage handler.py + pinned boto3 into a build directory.

    Returns the absolute path to the staged asset directory.

    Platform targeting keeps the same discipline as _bundle_lifecycle_lambda()
    in iot_stack.py: install wheels for the Lambda's target platform, not the
    developer's machine, so compiled extensions work in production.

    Re-staged on every synth so source edits are picked up.
    """
    if not _HANDLER_SRC.is_dir():
        raise FileNotFoundError(
            f"table_creator Lambda source dir not found: {_HANDLER_SRC}"
        )

    dst = str(_BUILD_DIR)
    if os.path.isdir(dst):
        shutil.rmtree(dst)
    os.makedirs(dst, exist_ok=True)

    # Copy handler source files only (no __pycache__, no tests).
    for f in _HANDLER_SRC.iterdir():
        if f.suffix == ".py" or f.name == "requirements.txt":
            shutil.copy2(str(f), dst)

    requirements_path = os.path.join(dst, "requirements.txt")
    if os.path.isfile(requirements_path):
        subprocess.run(
            [
                sys.executable, "-m", "pip", "install",
                "-r", requirements_path,
                "-t", dst,
                "--platform", _PIP_PLATFORM,
                "--implementation", "cp",
                "--python-version", _PIP_PYTHON_VERSION,
                "--only-binary=:all:",
                # No .pyc: pip compiles with the synthesizing interpreter (not the Lambda's 3.12) and the
                # bytes differ on every run, so the asset hash changed on every synth (issue
                # 2026-12-06-fwe-lake-table-creator-bundle-not-deterministic).
                "--no-compile",
                "-q",
                "--upgrade",
            ],
            check=True,
        )

    # pip writes console scripts (jmespath's bin/jp.py) with a shebang naming the synthesizing interpreter's
    # path, and records that file's hash in its *.dist-info/RECORD, so the asset would still differ between
    # venvs or machines. The Lambda never runs them: drop bin/ and its RECORD lines (review p34 cycles 1-2).
    shutil.rmtree(os.path.join(dst, "bin"), ignore_errors=True)
    for record in Path(dst).glob("*.dist-info/RECORD"):
        lines = record.read_text().splitlines(keepends=True)
        kept = [ln for ln in lines if not ln.startswith("../../bin/")]
        if kept != lines:
            record.write_text("".join(kept))

    # Sanity check: the deployment's boto3 ships.
    if not any(
        d.startswith("boto3") for d in os.listdir(dst)
    ):
        raise RuntimeError(
            f"boto3 missing from staged asset {dst} after pip install; "
            "check requirements.txt in services/fwe_lake/table_creator/"
        )

    return dst


def _handler_digest() -> str:
    """First 16 hex chars of SHA-256 of the table-creator handler source.

    Adding this as a custom-resource property ensures CloudFormation sends
    an Update event whenever the handler changes, even on an existing lake
    where DatabaseName and BucketName are unchanged.
    """
    return hashlib.sha256((_HANDLER_SRC / "handler.py").read_bytes()).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Table definitions (column sets, partition specs, sort orders)
# These parallel handler.py constants; both must stay in sync.
# ---------------------------------------------------------------------------

# Four table names and their S3 prefixes.
_TABLES = [
    ("signal_samples",        "signal_samples"),
    ("location_samples",      "location_samples"),
    ("sample_errors",         "errors"),
    ("active_dtc_snapshots",  "active_dtc_snapshots"),
]

# Partition field names expected by the retention job's .partitions count.
#   signal_samples / location_samples  → "sample_time_day"
#   sample_errors                      → "received_time_day"
#   active_dtc_snapshots               → "snapshot_time_day"
#
# Mutation T5.2-M-PART (partition on received_time): changing
# "snapshot_time_day" to "received_time_day" fails
# test_active_dtc_snapshots_partition_field_is_snapshot_time_day in
# test_fwe_lake_tables.py ✓ caught.
_PARTITION_FIELD_BY_TABLE = {
    "signal_samples":       "sample_time_day",
    "location_samples":     "sample_time_day",
    "sample_errors":        "received_time_day",
    "active_dtc_snapshots": "snapshot_time_day",
}


# ---------------------------------------------------------------------------
# Construct
# ---------------------------------------------------------------------------

class FweLakeTables(Construct):
    """Construct that creates Glue Iceberg tables and optimizers for the FWE lake.

    Parameters
    ----------
    scope:         CDK scope (the FweLakeStack).
    id:            Construct ID.
    bucket:        The lake S3 bucket (output of FweLakeStack.bucket).
    key:           The lake KMS key (output of FweLakeStack.key).
    database_name: The Glue database name (output of FweLakeStack.database_name).
    """

    def __init__(
        self,
        scope: Construct,
        id: str,
        *,
        bucket: s3.Bucket,
        key: kms.Key,
        database_name: str,
    ) -> None:
        super().__init__(scope, id)

        # F6.1 Suggestion: use Stack.of(self) so the construct is not tied to its
        # immediate parent being a Stack (consistent with FweLakeRetention).
        stack = Stack.of(self)  # type: Any

        # ── Optimizer IAM role ───────────────────────────────────────────────
        # Scoped to the bucket prefixes, the lake key, and the four tables.
        # Permissions from docs/tech.md § FWE sample lake (d).
        self.optimizer_role = self._make_optimizer_role(
            stack, bucket, key, database_name
        )

        # ── Custom-resource Lambda ───────────────────────────────────────────
        handler_role = self._make_handler_role(stack, bucket, key, database_name)

        handler_fn = lambda_.Function(
            self,
            "TableCreatorFn",
            runtime=_LAMBDA_RUNTIME,
            handler="handler.handler",
            code=lambda_.Code.from_asset(_bundle_table_creator_lambda()),
            role=handler_role,
            timeout=Duration.minutes(5),
            environment={
                "DATABASE_NAME": database_name,
                "BUCKET_NAME": bucket.bucket_name,
                "CATALOG_ID": stack.account,
            },
            description=(
                "FWE sample lake: creates Glue Iceberg tables via "
                "CreateIcebergTableInput (spec 2026-12-01-fwe-every-sample-stored T2.3)"
            ),
        )

        # F5.1 Fix 1: Use custom_resources.Provider so CloudFormation gets a
        # proper callback response.  With a bare CustomResource(service_token=
        # handler_fn.function_arn), CloudFormation invokes the Lambda and waits
        # for it to POST to a pre-signed S3 URL — the Lambda just returns a dict
        # to its invoker, the callback never arrives, and the deployment times out
        # after one hour.  The Provider's framework Lambda wraps the handler,
        # calls it, and forwards the response to CloudFormation's URL.
        provider = cr.Provider(
            self,
            "TableCreatorProvider",
            on_event_handler=handler_fn,
        )

        # CustomResource backed by the Provider.  The service token is the
        # Provider's framework Lambda, not the handler Lambda directly.
        self.table_creator_cr = CustomResource(
            self,
            "TableCreator",
            service_token=provider.service_token,
            resource_type="Custom::FweLakeTables",
            properties={
                "DatabaseName": database_name,
                "BucketName": bucket.bucket_name,
                # Tables triggers an Update when the table set changes.
                "Tables": ",".join(t for t, _ in _TABLES),
                # HandlerDigest triggers an Update when the handler source changes.
                "HandlerDigest": _handler_digest(),
            },
            removal_policy=RemovalPolicy.RETAIN,
        )

        # ── CfnTableOptimizer × 12 (3 per table) ────────────────────────────
        for table_name, _prefix in _TABLES:
            self._add_optimizers(table_name, database_name, stack)

    # -------------------------------------------------------------------------
    # Private helpers
    # -------------------------------------------------------------------------

    def _add_optimizers(
        self,
        table_name: str,
        database_name: str,
        stack: Any,
    ) -> None:
        """Create the three CfnTableOptimizer resources for one table (compaction, retention, orphan)."""
        safe = table_name.replace("_", "")  # used in CDK logical IDs

        # 1. Compaction — strategy "sort"
        # IcebergCompactionConfigurationProperty is not in CDK 2.257.0 (added
        # in 2.262.0); inject via add_property_override (verified in test suite).
        # F5.1 Fix 2: "Strategy" is PascalCase per the CloudFormation schema for
        # AWS::Glue::TableOptimizer IcebergCompactionConfiguration (see
        # https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/
        # aws-properties-glue-tableoptimizer-icebergcompactionconfiguration.md).
        compaction = glue.CfnTableOptimizer(
            self,
            f"Compaction{safe}",
            catalog_id=stack.account,
            database_name=database_name,
            table_name=table_name,
            type="compaction",
            table_optimizer_configuration=(
                glue.CfnTableOptimizer.TableOptimizerConfigurationProperty(
                    role_arn=self.optimizer_role.role_arn,
                    enabled=True,
                )
            ),
        )
        # Inject the sort strategy directly into the CloudFormation resource
        # property (CDK 2.257 does not expose CompactionConfiguration).
        # Key: "Strategy" — PascalCase per CloudFormation schema (F5.1 Fix 2).
        compaction.add_property_override(
            "TableOptimizerConfiguration.CompactionConfiguration"
            ".IcebergConfiguration.Strategy",
            "sort",
        )
        compaction.node.add_dependency(self.table_creator_cr)
        # F6.1 Suggestion: depend on the role itself (not just the GetAtt on role_arn)
        # so CloudFormation waits for the DefaultPolicy document before the optimizer.
        compaction.node.add_dependency(self.optimizer_role)

        # 2. Snapshot retention — 7 days, keep ≥1, clean expired files
        retention = glue.CfnTableOptimizer(
            self,
            f"Retention{safe}",
            catalog_id=stack.account,
            database_name=database_name,
            table_name=table_name,
            type="retention",
            table_optimizer_configuration=(
                glue.CfnTableOptimizer.TableOptimizerConfigurationProperty(
                    role_arn=self.optimizer_role.role_arn,
                    enabled=True,
                    retention_configuration=(
                        glue.CfnTableOptimizer.RetentionConfigurationProperty(
                            iceberg_configuration=(
                                glue.CfnTableOptimizer.IcebergRetentionConfigurationProperty(
                                    snapshot_retention_period_in_days=7,
                                    number_of_snapshots_to_retain=1,
                                    clean_expired_files=True,
                                )
                            )
                        )
                    ),
                )
            ),
        )
        retention.node.add_dependency(self.table_creator_cr)
        # F6.1 Suggestion: include role DefaultPolicy in ordering.
        retention.node.add_dependency(self.optimizer_role)

        # 3. Orphan-file deletion — 3-day retention
        orphan = glue.CfnTableOptimizer(
            self,
            f"Orphan{safe}",
            catalog_id=stack.account,
            database_name=database_name,
            table_name=table_name,
            type="orphan_file_deletion",
            table_optimizer_configuration=(
                glue.CfnTableOptimizer.TableOptimizerConfigurationProperty(
                    role_arn=self.optimizer_role.role_arn,
                    enabled=True,
                    orphan_file_deletion_configuration=(
                        glue.CfnTableOptimizer.OrphanFileDeletionConfigurationProperty(
                            iceberg_configuration=(
                                glue.CfnTableOptimizer.IcebergConfigurationProperty(
                                    orphan_file_retention_period_in_days=3,
                                )
                            )
                        )
                    ),
                )
            ),
        )
        orphan.node.add_dependency(self.table_creator_cr)
        # F6.1 Suggestion: include role DefaultPolicy in ordering.
        orphan.node.add_dependency(self.optimizer_role)

    def _make_optimizer_role(
        self,
        stack: Any,
        bucket: s3.Bucket,
        key: kms.Key,
        database_name: str,
    ) -> iam.Role:
        """Create the IAM role for all three Glue table optimizers.

        Permissions follow the Glue optimization prerequisites doc:
          https://docs.aws.amazon.com/glue/latest/dg/optimization-prerequisites.html

        F6.1 Critical 2: Glue table actions (GetTable, UpdateTable) must be granted
        on the table ARN AND the database ARN AND the catalog ARN — Glue authorises
        against all three levels of the resource hierarchy.  Granting on table ARNs
        alone causes every optimizer run to fail with AccessDenied.

        F6.1 Critical 2 (log paths): The correct log group paths are:
          /aws-glue/iceberg-compaction/logs
          /aws-glue/iceberg-retention/logs
          /aws-glue/iceberg-orphan-file-deletion/logs
        (not /aws-lakeformation-acceleration/compaction/logs, which is the LakeFormation
        path, not the Glue optimizer path).

        F6.1 Suggestion (LakeFormation): lakeformation:GetDataAccess requires "*" as
        resource (no scope allowed); us-west-2 is in IAM mode, not Lake Formation mode.
        Removing it eliminates an unnecessary permission.

        F5.1 Fix 4: ARNs use stack.partition (not hardcoded "arn:aws") so the
        construct works in GovCloud (aws-us-gov) and China (aws-cn) partitions.
        """
        partition = stack.partition
        region = stack.region
        account = stack.account
        bucket_arn = bucket.bucket_arn

        table_names = [t for t, _ in _TABLES]
        table_arns = [
            f"arn:{partition}:glue:{region}:{account}:table/{database_name}/{n}"
            for n in table_names
        ]
        database_arn = f"arn:{partition}:glue:{region}:{account}:database/{database_name}"
        catalog_arn  = f"arn:{partition}:glue:{region}:{account}:catalog"

        role = iam.Role(
            self,
            "OptimizerRole",
            assumed_by=iam.ServicePrincipal("glue.amazonaws.com"),
            description=(
                "Glue table optimizer role for FWE sample lake tables "
                "(spec 2026-12-01-fwe-every-sample-stored T2.3)"
            ),
        )

        # S3: data-file access on the three table prefixes
        table_prefixes = [p for _, p in _TABLES]
        role.add_to_policy(
            iam.PolicyStatement(
                sid="S3TableObjectAccess",
                actions=[
                    "s3:GetObject",
                    "s3:PutObject",
                    "s3:DeleteObject",
                ],
                resources=[
                    f"{bucket_arn}/{prefix}/*"
                    for prefix in table_prefixes
                ],
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="S3BucketList",
                actions=["s3:ListBucket"],
                resources=[bucket_arn],
            )
        )

        # Glue: table and database metadata.
        # F6.1 Critical 2: Glue authorises GetTable/UpdateTable against the table,
        # its database AND the catalog.  All three levels must be in the resources
        # list; using only table_arns causes every optimizer run to be denied.
        # Sources:
        #   https://docs.aws.amazon.com/glue/latest/dg/glue-specifying-resource-arns.html
        #   https://docs.aws.amazon.com/glue/latest/dg/optimization-prerequisites.html
        role.add_to_policy(
            iam.PolicyStatement(
                sid="GlueTableAndDatabaseAccess",
                actions=[
                    "glue:GetTable",
                    "glue:UpdateTable",
                    "glue:GetDatabase",
                ],
                resources=table_arns + [database_arn, catalog_arn],
            )
        )

        # CloudWatch Logs: optimizer log groups.
        # F6.1 Critical 2: correct Glue log paths (not LakeFormation paths).
        # Sources: optimization-prerequisites.html lists three separate log groups:
        #   /aws-glue/iceberg-compaction/logs
        #   /aws-glue/iceberg-retention/logs
        #   /aws-glue/iceberg-orphan-file-deletion/logs
        _OPTIMIZER_LOG_GROUPS = [
            "/aws-glue/iceberg-compaction/logs",
            "/aws-glue/iceberg-retention/logs",
            "/aws-glue/iceberg-orphan-file-deletion/logs",
        ]
        role.add_to_policy(
            iam.PolicyStatement(
                sid="OptimizerLogs",
                actions=[
                    "logs:CreateLogGroup",
                    "logs:CreateLogStream",
                    "logs:PutLogEvents",
                ],
                resources=[
                    f"arn:{partition}:logs:{region}:{account}:"
                    f"log-group:{lg}:*"
                    for lg in _OPTIMIZER_LOG_GROUPS
                ],
            )
        )

        # KMS: decrypt and re-encrypt data-at-rest.
        # Resources: exactly [key.key_arn] — not "*".
        role.add_to_policy(
            iam.PolicyStatement(
                sid="KmsAccess",
                actions=[
                    "kms:Decrypt",
                    "kms:GenerateDataKey",
                ],
                resources=[key.key_arn],
            )
        )

        return role

    def _make_handler_role(
        self,
        stack: Any,
        bucket: s3.Bucket,
        key: kms.Key,
        database_name: str,
    ) -> iam.Role:
        """Create the execution role for the table-creator custom-resource Lambda.

        Permissions: Glue CreateTable + GetTable on the database and tables;
        S3 PutObject / GetObject on table prefixes (CreateIcebergTableInput
        writes the initial metadata file); KMS for the SSE-KMS bucket.

        F5.1 Fix 4: ARNs use stack.partition (not hardcoded "arn:aws").
        """
        partition = stack.partition
        region = stack.region
        account = stack.account
        bucket_arn = bucket.bucket_arn

        table_names = [t for t, _ in _TABLES]
        table_arns = [
            f"arn:{partition}:glue:{region}:{account}:table/{database_name}/{n}"
            for n in table_names
        ]
        database_arn = f"arn:{partition}:glue:{region}:{account}:database/{database_name}"
        catalog_arn  = f"arn:{partition}:glue:{region}:{account}:catalog"

        role = iam.Role(
            self,
            "HandlerRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaBasicExecutionRole"
                )
            ],
            description=(
                "FWE lake table-creator Lambda execution role "
                "(spec 2026-12-01-fwe-every-sample-stored T2.3)"
            ),
        )

        # Glue: create and inspect tables
        role.add_to_policy(
            iam.PolicyStatement(
                sid="GlueCreateTable",
                actions=["glue:CreateTable"],
                resources=table_arns + [database_arn, catalog_arn],
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="GlueGetTable",
                actions=["glue:GetTable"],
                resources=table_arns + [database_arn, catalog_arn],
            )
        )

        # S3: CreateIcebergTableInput writes the initial metadata.json
        table_prefixes = [p for _, p in _TABLES]
        role.add_to_policy(
            iam.PolicyStatement(
                sid="S3TableMetadata",
                actions=[
                    "s3:PutObject",
                    "s3:GetObject",
                    "s3:ListBucket",
                ],
                resources=(
                    [bucket_arn]
                    + [f"{bucket_arn}/{prefix}/*" for prefix in table_prefixes]
                ),
            )
        )

        # S3 delete on the three table prefixes only: Glue's Iceberg CreateTable runs with the
        # caller's permissions, and populate-otf.html § Prerequisites lists s3:DeleteObject with
        # PutObject/GetObject for the table creator (review-fix-tc-cycle1 W2: no documented
        # prerequisite is omitted; this role's grants are still first exercised by the deploy).
        # Separate statement so the bucket ARN never carries an object action. Scoped to each
        # table's metadata/ (where CreateTable writes), never the data files beside it
        # (security-review-fix-tc-cycle1 W1).
        role.add_to_policy(
            iam.PolicyStatement(
                sid="S3TableMetadataDelete",
                actions=["s3:DeleteObject"],
                resources=[f"{bucket_arn}/{prefix}/metadata/*" for prefix in table_prefixes],
            )
        )

        # KMS: encrypt/decrypt the metadata objects
        role.add_to_policy(
            iam.PolicyStatement(
                sid="KmsTableMetadata",
                actions=[
                    "kms:Decrypt",
                    "kms:GenerateDataKey",
                ],
                resources=[key.key_arn],
            )
        )

        return role
