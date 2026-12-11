"""FWE sample lake stack — tasks T2.1 and T3.3 (spec 2026-12-01-fwe-every-sample-stored).

Creates the durable infrastructure for the FWE sample lake:
  - KMS key (rotation on)
  - S3 bucket  ``cms-{stage}-fwe-lake-{region}-{account}``
    SSE-KMS with bucket key, block public, TLS-only policy,
    no versioning, RemovalPolicy.RETAIN (BucketRetainAspect enforces this),
    lifecycle expiry only on the ``athena-results/`` prefix.
  - Glue database ``cms_{stage}_fwe_lake``
  - Athena workgroup ``cms-{stage}-fwe-lake`` with enforced config,
    results at ``s3://{bucket}/athena-results/``, bytes-scanned cutoff.
  - ``FweLakeTables`` construct (T2.3): custom-resource Lambda that creates the
    three Glue Iceberg tables plus 9 ``CfnTableOptimizer`` resources.
  - ``FweLakeRetention`` construct (T3.1): daily Glue Spark retention job,
    EventBridge Scheduler schedule, SNS alarm topic, and two CloudWatch alarms.
    The EventBridge schedule depends on the tables' custom resource so that the
    job cannot fire before the tables have been created.

Exposed attributes for downstream constructs / stacks:
  ``bucket``        – aws_s3.Bucket
  ``key``           – aws_kms.Key
  ``database_name`` – str  (``cms_{stage}_fwe_lake``)
  ``settings``      – dict  (the parsed fwe_lake.yaml content)

The stack is only created when ``DEPLOY_FWE_LAKE=true`` is set for the cdk command (see
deployment/app.py; same pattern as the other optional stacks). ``deployment/config/fwe_lake.yaml``
holds all tunable settings.

Region-namespace discipline (cross-region-namespace.md):
  Bucket name ``cms-{stage}-fwe-lake-{region}-{account}``:
    At the longest AWS commercial region name (``ap-northeast-1``, 14 chars):
    ``cms-staging-fwe-lake-ap-northeast-1-123456789012`` = 48 chars  (≤ 63 ✓)
  No IAM roles in this task; IAM roles in § C live in T2.3 / T3.1.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml
from aws_cdk import (
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
    aws_athena as athena,
    aws_glue as glue,
    aws_iam as iam,
    aws_kms as kms,
    aws_s3 as s3,
)
from constructs import Construct

from stacks.fwe_lake_tables import FweLakeTables
from stacks.fwe_lake_retention import FweLakeRetention
from stacks.fwe_lake_writer import FweLakeWriter

# Stage names must be lowercase alphanumeric starting with a letter.
# Hyphens are forbidden: the Glue database name uses underscores (cms_{stage}_fwe_lake)
# but the job name uses hyphens (cms-{stage}-fwe-lake-retention), so a stage with a
# hyphen produces a database name like "cms_my-stage_fwe_lake" that Glue rejects on
# the first retention run.  Refuse at synth instead.
_STAGE_RE = re.compile(r"^[a-z][a-z0-9]*$")

# ── Config path ───────────────────────────────────────────────────────────────
_THIS = Path(__file__).resolve()
_DEPLOYMENT = _THIS.parent.parent             # deployment/
_CONFIG = _DEPLOYMENT / "config"              # deployment/config/
_LAKE_YAML = _CONFIG / "fwe_lake.yaml"


def _load_settings() -> dict[str, Any]:
    """Load and return the parsed fwe_lake.yaml."""
    with open(_LAKE_YAML) as fh:
        return yaml.safe_load(fh)


# ── Naming helpers ────────────────────────────────────────────────────────────

def fwe_lake_bucket_name(stage: str, region: str, account: str) -> str:
    """Return the globally-unique, region-suffixed bucket name.

    At the longest AWS commercial region name (``ap-northeast-1``, 14 chars) this
    produces ``cms-staging-fwe-lake-ap-northeast-1-123456789012`` = 48 chars ≤ 63.
    """
    return f"cms-{stage}-fwe-lake-{region}-{account}"


def fwe_lake_database_name(stage: str) -> str:
    """Return the Glue database name, e.g. ``cms_staging_fwe_lake``."""
    return f"cms_{stage}_fwe_lake"


def fwe_lake_workgroup_name(stage: str) -> str:
    """Return the Athena workgroup name, e.g. ``cms-staging-fwe-lake``."""
    return f"cms-{stage}-fwe-lake"


# ── Athena results prefix ─────────────────────────────────────────────────────
ATHENA_RESULTS_PREFIX = "athena-results/"

# ── Bytes-scanned cutoff: 10 GiB per query (cost guard) ──────────────────────
# Large enough for typical ad-hoc queries against a day partition and tight
# enough to catch runaway full-table scans.
_BYTES_SCANNED_CUTOFF = 10 * 1024 * 1024 * 1024  # 10 GiB


class FweLakeStack(Stack):
    """Core infrastructure for the FWE sample lake.

    Parameters
    ----------
    scope:    CDK app.
    id:       Construct ID, conventionally ``cms-{stage}-fwe-lake``.
    stage:    Deployment stage string (``"staging"``, ``"prod"``, …).
    writer_jar_path:
        Optional path to the lake-writer JAR
        ``modules/fwe-lake-writer/target/fwe-lake-writer-1.0.0.jar``.
        When supplied, ``FweLakeWriter`` is instantiated inside this stack.
        When ``None`` (default), the writer construct is omitted
        (deploy step 1 — lake without the writer; spec E).
        In ``app.py``, writer_jar_path is set when ``DEPLOY_FWE_LAKE_WRITER=true``
        (independent of whether the JAR is on disk — a missing JAR fails synth
        at the FileNotFoundError check inside FweLakeWriter).
    fwe_agent_yaml_path:
        Optional path to ``deployment/config/fwe_agent.yaml`` (stage 2a ships this).
        Forwarded to ``FweLakeWriter``.  Defaults to the real config path.
    **kwargs: Forwarded to ``Stack.__init__``.
    """

    def __init__(
        self,
        scope: Construct,
        id: str,
        *,
        stage: str,
        writer_jar_path: str | None = None,
        fwe_agent_yaml_path: str | None = None,
        **kwargs,
    ) -> None:
        if not _STAGE_RE.match(stage):
            raise ValueError(
                f"stage must match ^[a-z][a-z0-9]*$ (got {stage!r}). "
                "Hyphens are not allowed: the Glue database name uses underscores "
                f"(fwe_lake_database_name produces 'cms_{stage}_fwe_lake') but that "
                "embeds the hyphen, which Glue rejects on the first retention run."
            )
        super().__init__(scope, id, **kwargs)

        self._stage = stage
        self.settings: dict[str, Any] = _load_settings()

        # ── KMS key ───────────────────────────────────────────────────────────
        # Customer-managed key with annual rotation.  Used for:
        #   - S3 bucket SSE-KMS  (bucket key on → fewer KMS calls)
        #   - Athena result encryption (via workgroup config)
        #   - SNS alarm topic (T3.1)
        self.key = kms.Key(
            self,
            "LakeKey",
            description=(
                f"CMS {stage} FWE sample lake - SSE key for S3, Athena, alarms "
                "(spec 2026-12-01-fwe-every-sample-stored T2.1)"
            ),
            enable_key_rotation=True,
            removal_policy=RemovalPolicy.RETAIN,
        )

        # ── S3 bucket ─────────────────────────────────────────────────────────
        # Globally-namespaced → explicit bucket_name → BucketRetainAspect
        # enforces RemovalPolicy.RETAIN (fails synth otherwise).
        # No versioning: Iceberg owns snapshot history; versioning would double
        # storage and cost without benefit (see spec D3 write.metadata properties).
        # Lifecycle: only on athena-results/ (cost control); NOT on table prefixes
        # (removing files behind Iceberg's catalog breaks the table — spec D5).
        bucket_name = fwe_lake_bucket_name(stage, self.region, self.account)
        self.bucket = s3.Bucket(
            self,
            "LakeBucket",
            bucket_name=bucket_name,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.KMS,
            encryption_key=self.key,
            bucket_key_enabled=True,   # one data-key per object instead of per API call
            versioned=False,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.RETAIN,
            lifecycle_rules=[
                s3.LifecycleRule(
                    id="ExpireAthenaResults",
                    prefix=ATHENA_RESULTS_PREFIX,
                    expiration=Duration.days(7),
                    enabled=True,
                ),
            ],
        )

        # ── Glue database ─────────────────────────────────────────────────────
        # Created via L1 (no stable L2 for Glue databases in CDK v2).
        # Tables are created by a custom-resource Lambda in T2.3 (FweLakeTables)
        # so the Iceberg partition spec and sort order are set before first write.
        #
        # F6.1 Warning 2: RETAIN the database.  Glue DeleteDatabase removes all
        # catalog entries for the three tables.  A cdk destroy + redeploy would
        # then let the orphan-file optimizer delete every kept file (all retained
        # Iceberg files are "orphans" from the perspective of the fresh empty
        # tables the custom resource re-creates).
        self.database_name = fwe_lake_database_name(stage)
        self._glue_db = glue.CfnDatabase(
            self,
            "LakeDatabase",
            catalog_id=self.account,
            database_input=glue.CfnDatabase.DatabaseInputProperty(
                name=self.database_name,
                description=(
                    f"CMS {stage} FWE sample lake - Iceberg tables "
                    "signal_samples, location_samples, sample_errors, active_dtc_snapshots "
                    "(spec 2026-12-01-fwe-every-sample-stored)"
                ),
                location_uri=f"s3://{bucket_name}/",
            ),
            # F6.1 Warning 2: retain so a cdk destroy does not remove table catalog
            # entries while the data files remain in the RETAIN bucket.
        )
        self._glue_db.apply_removal_policy(RemovalPolicy.RETAIN)

        # ── Athena workgroup ──────────────────────────────────────────────────
        # enforce_work_group_configuration=true: the workgroup's output location
        # and encryption win over anything a client passes, so a narrow IAM
        # grant on athena-results/ is sufficient.
        # bytes_scanned_cutoff_per_query: protects against full-table scans on
        # a 2-year lake (10 GiB covers typical day-partition ad-hoc queries).
        workgroup_name = fwe_lake_workgroup_name(stage)
        self._workgroup = athena.CfnWorkGroup(
            self,
            "LakeWorkGroup",
            name=workgroup_name,
            description=(
                f"CMS {stage} FWE sample lake - Athena ad-hoc access to "
                "signal_samples and sample_errors "
                "(spec 2026-12-01-fwe-every-sample-stored T2.1)"
            ),
            state="ENABLED",
            recursive_delete_option=True,
            work_group_configuration=athena.CfnWorkGroup.WorkGroupConfigurationProperty(
                enforce_work_group_configuration=True,
                publish_cloud_watch_metrics_enabled=True,
                bytes_scanned_cutoff_per_query=_BYTES_SCANNED_CUTOFF,
                result_configuration=athena.CfnWorkGroup.ResultConfigurationProperty(
                    output_location=(
                        f"s3://{bucket_name}/{ATHENA_RESULTS_PREFIX}"
                    ),
                    encryption_configuration=athena.CfnWorkGroup.EncryptionConfigurationProperty(
                        encryption_option="SSE_KMS",
                        kms_key=self.key.key_arn,
                    ),
                ),
            ),
        )
        # Bucket must exist before the workgroup that references its URL.
        self._workgroup.node.add_dependency(self.bucket)

        # ── Tables and optimizers (T2.3) ──────────────────────────────────────
        # Creates the three Glue Iceberg tables via a custom-resource Lambda and
        # attaches 9 CfnTableOptimizer resources (compaction, snapshot retention,
        # orphan-file deletion for each of the three tables).
        self._tables = FweLakeTables(
            self,
            "LakeTables",
            bucket=self.bucket,
            key=self.key,
            database_name=self.database_name,
        )

        # F6.1 Warning 2: the custom resource references the database by name (a
        # string), so CloudFormation has no implicit ordering between the two
        # resources.  Add an explicit dependency so the database always exists
        # before the custom resource Lambda runs CreateTable.
        # Mutation test: test_custom_resource_depends_on_database in
        # test_fwe_lake_stack.py verifies this cannot silently disappear.
        self._tables.table_creator_cr.node.add_dependency(self._glue_db)

        # ── Retention job and alarms (T3.1) ───────────────────────────────────
        # Daily Glue 5.1 Spark job, EventBridge Scheduler schedule (enabled only when CDK
        # context key ``fwe_lake_retention_enabled=true``), SNS alarm topic (requires CDK
        # context key ``fwe_lake_alarm_email``), and two CloudWatch alarms
        # (failed runs, missing daily run).
        #
        # Synth fails if ``fwe_lake_alarm_email`` is absent from CDK context.
        self._retention = FweLakeRetention(
            self,
            "LakeRetention",
            stage=stage,
            bucket=self.bucket,
            key=self.key,
            database_name=self.database_name,
            settings=self.settings,
        )

        # ── Ordering guard: schedule must not fire before tables exist ──────
        # The EventBridge Scheduler can invoke StartJobRun as soon as the
        # deployment reaches it.  If the schedule is activated before the custom
        # resource has created the Iceberg tables, the first retention run would
        # fail on a non-existent table.
        # Adding this dependency ensures the custom resource runs CreateTable before
        # the schedule is created.
        #
        # Mutation test: test_retention_schedule_depends_on_tables_cr in
        # test_fwe_lake_stack.py verifies this cannot silently disappear.
        self._retention.retention_schedule.node.add_dependency(
            self._tables.table_creator_cr
        )

        # ── Outputs ───────────────────────────────────────────────────────────
        # ADP's fwe-samples stack takes the lake key ARN as required context
        # (cms_fwe_lake_key_arn); the key has a random ID, so the operator reads it here
        # (spec D8, decisions.md "Group 11 build plan"). Test: test_outputs_name_key_and_bucket.
        CfnOutput(self, "LakeKeyArn", value=self.key.key_arn,
                  description="KMS key ARN of the FWE sample lake (ADP context cms_fwe_lake_key_arn)")
        CfnOutput(self, "LakeBucketName", value=self.bucket.bucket_name,
                  description="S3 bucket of the FWE sample lake")

        # ── Lake writer app (T6.2) ────────────────────────────────────────────
        # Only instantiated when writer_jar_path is supplied (not None).
        # Deploy step 1 (bucket + tables + retention, no writer): pass writer_jar_path=None.
        # Deploy step 2 (stack update adding the writer): set DEPLOY_FWE_LAKE_WRITER=true in app.py.
        # In app.py, writer_jar_path is set when DEPLOY_FWE_LAKE_WRITER=true (not based on
        # whether the JAR is on disk — a missing JAR fails synth explicitly).
        self._writer: FweLakeWriter | None = None
        if writer_jar_path is not None:
            self._writer = FweLakeWriter(
                self,
                "LakeWriter",
                stage=stage,
                bucket=self.bucket,
                key=self.key,
                database_name=self.database_name,
                settings=self.settings,
                writer_jar_path=writer_jar_path,
                fwe_agent_yaml_path=fwe_agent_yaml_path,
            )
            # Ordering guard: writer app must not start before the table-creator
            # custom resource has run.  checkTable('active_dtc_snapshots') in
            # FweSampleLakeWriter stops all four sinks when the table is absent.
            # Mutation M-CR-DEP-DROP: removing this line leaves the app without
            # the DependsOn → test_writer_app_depends_on_table_creator_cr FAIL.
            self._writer.app.node.add_dependency(self._tables.table_creator_cr)
