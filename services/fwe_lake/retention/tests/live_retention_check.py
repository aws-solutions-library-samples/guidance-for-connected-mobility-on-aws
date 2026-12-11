# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Live check: FWE lake retention job against selftest_retention scratch table.

Skipped unless LIVE_TESTS=1. Environment variables:
  CMS_LIVE_STAGE      Deployment stage (default: staging)
  AWS_DEFAULT_REGION  AWS region (default: us-west-2)

Usage (after deploy step 1 — lake stack, retention schedule DISABLED):

    LIVE_TESTS=1 CMS_LIVE_STAGE=staging AWS_DEFAULT_REGION=us-west-2 \\
      python3 -m pytest services/fwe_lake/retention/tests/live_retention_check.py -v

Spec: 2026-12-01-fwe-every-sample-stored T3.2 / F22.2.

What this check does:
1. Gets LakeBucketName from the cms-{stage}-fwe-lake stack output.
2. Refuses if selftest_retention already exists (a previous failed run left it behind).
3. Creates Iceberg table cms_{stage}_fwe_lake.selftest_retention at
   s3://<bucket>/selftest/selftest_retention/ via Athena DDL (workgroup
   cms-{stage}-fwe-lake), partitioned by day(sample_time).
4. Inserts one row 3 days old (UTC noon) and one row 1 day old (UTC noon).
5. Records the snapshot ID current before the job starts.
6. Starts cms-{stage}-fwe-lake-retention with --tables selftest_retention
   --retention-days 2 (the job's DefaultArguments supply --stage,
   --database, --lake-bucket).
7. Waits for a terminal state; asserts SUCCEEDED.
8. Verifies the 3-day partition is gone, that exactly 1 row remains and that
   row is selftest-recent, via Athena.
9. Reads the latest Iceberg snapshot from S3 via Glue metadata_location.
   Asserts:
     - summary['operation'] == 'delete'
     - summary carries 'spark.app.id' (proves it is a Spark/Glue snapshot,
       not an Athena snapshot)
     - parent-snapshot-id equals the snapshot that was current before the job
     - added-data-files and all added-*-delete-files are absent or 0
10. Drops the scratch table in a finally block; confirms the table is absent
    via Glue get_table (expects EntityNotFoundException). A drop failure is
    recorded in the output and raises AssertionError (without masking an
    earlier exception if one occurred).
11. Writes the check output to
    .kiro/specs/2026-12-01-fwe-every-sample-stored/live-check/retention-<UTC>.txt
    in the finally block so that failure details are always captured.

The core logic functions (check_table_absent, start_retention_job, etc.) accept
injected boto3 clients so they can be exercised from test_live_retention_check.py
using botocore Stubbers without making real AWS calls.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

_LOG = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants / naming helpers
# ---------------------------------------------------------------------------

#: Scratch table name used by this live check only.  Never a live table.
SELFTEST_TABLE = "selftest_retention"

#: DDL column list for the scratch table (subset of signal_samples columns
#: from services/fwe_lake/table_creator/handler.py _SAMPLE_COLUMNS that are
#: sufficient for the partition-delete test: vehicle_id, signal_name, sample_time).
_CREATE_COLS = "vehicle_id STRING, signal_name STRING, sample_time TIMESTAMP"

#: S3 prefix under which selftest data lives (never under a live-table prefix).
_SELFTEST_PREFIX = "selftest"

#: Live table names that must never appear in any SQL or Glue call this module sends.
_LIVE_TABLES = ("signal_samples", "location_samples", "sample_errors")


def _job_name(stage: str) -> str:
    return f"cms-{stage}-fwe-lake-retention"


def _database(stage: str) -> str:
    return f"cms_{stage}_fwe_lake"


def _workgroup(stage: str) -> str:
    return f"cms-{stage}-fwe-lake"


def _stack_name(stage: str) -> str:
    return f"cms-{stage}-fwe-lake"


def _table_location(bucket: str) -> str:
    """S3 location for the selftest table under the selftest/ prefix."""
    return f"s3://{bucket}/{_SELFTEST_PREFIX}/{SELFTEST_TABLE}/"


_THIS_FILE = Path(__file__).resolve()
#: Default output directory for live-check result files.
DEFAULT_SPEC_DIR: Path = (
    _THIS_FILE.parent       # tests/
    .parent                 # retention/
    .parent                 # fwe_lake/
    .parent                 # services/
    .parent                 # worktree root
    / ".kiro/specs/2026-12-01-fwe-every-sample-stored/live-check"
)


# ---------------------------------------------------------------------------
# Athena helper
# ---------------------------------------------------------------------------


def _run_athena_query(
    athena_client: Any,
    sql: str,
    database: str,
    workgroup: str,
    *,
    poll_interval: float = 2.0,
    timeout_s: float = 120.0,
) -> str:
    """Execute *sql* via Athena; poll until SUCCEEDED; return the execution ID.

    Raises RuntimeError on FAILED/CANCELLED and TimeoutError if the query does
    not finish within *timeout_s* seconds.
    """
    resp = athena_client.start_query_execution(
        QueryString=sql,
        QueryExecutionContext={"Database": database},
        WorkGroup=workgroup,
    )
    exec_id: str = resp["QueryExecutionId"]
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        status_resp = athena_client.get_query_execution(QueryExecutionId=exec_id)
        state: str = status_resp["QueryExecution"]["Status"]["State"]
        if state == "SUCCEEDED":
            return exec_id
        if state in ("FAILED", "CANCELLED"):
            reason = (
                status_resp["QueryExecution"]["Status"]
                .get("StateChangeReason", "unknown")
            )
            raise RuntimeError(
                f"Athena query {exec_id!r} ended with state {state}: {reason}\n"
                f"SQL: {sql}"
            )
        time.sleep(poll_interval)
    raise TimeoutError(
        f"Athena query {exec_id!r} did not finish within {timeout_s}s. SQL: {sql}"
    )


# ---------------------------------------------------------------------------
# Core logic functions — injectable clients, importable without LIVE_TESTS=1
# ---------------------------------------------------------------------------


def get_stack_outputs(cfn_client: Any, stage: str) -> dict[str, str]:
    """Return the lake stack's CloudFormation output key→value map."""
    resp = cfn_client.describe_stacks(StackName=_stack_name(stage))
    outputs = resp["Stacks"][0].get("Outputs", [])
    return {o["OutputKey"]: o["OutputValue"] for o in outputs}


def check_table_absent(
    glue_client: Any,
    database: str,
    *,
    s3_client: Any | None = None,
    bucket: str | None = None,
) -> None:
    """Raise RuntimeError if selftest_retention exists in Glue or its S3 prefix has objects.

    Prevents the live check from proceeding when a previous failed run left
    the scratch table (or its S3 data) behind.  The caller should drop it
    manually before retrying.

    If *s3_client* and *bucket* are provided the S3 prefix
    ``<bucket>/selftest/selftest_retention/`` is also checked via
    ``list_objects_v2``; any object found raises RuntimeError.
    """
    try:
        glue_client.get_table(DatabaseName=database, Name=SELFTEST_TABLE)
    except glue_client.exceptions.EntityNotFoundException:
        pass  # table absent in Glue — continue to S3 check
    else:
        raise RuntimeError(
            f"Table {database}.{SELFTEST_TABLE} already exists. "
            "Drop it manually (e.g. via Athena DROP TABLE IF EXISTS "
            f"{database}.{SELFTEST_TABLE}) and confirm s3://<bucket>/selftest/ "
            "is empty before retrying the live check."
        )
    # Also refuse if S3 has leftover data from a previous run.
    if s3_client is not None and bucket is not None:
        prefix = f"{_SELFTEST_PREFIX}/{SELFTEST_TABLE}/"
        resp = s3_client.list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=1)
        if resp.get("KeyCount", 0) > 0:
            raise RuntimeError(
                f"S3 prefix s3://{bucket}/{prefix} has objects from a previous run. "
                "Delete the prefix and drop any Glue table remnant before retrying."
            )


def create_selftest_table(
    athena_client: Any,
    database: str,
    workgroup: str,
    bucket: str,
) -> None:
    """Create the selftest_retention Iceberg table via Athena DDL.

    Uses the predefined list of TBLPROPERTIES that Athena accepts for Iceberg
    tables (table_type, format, write_data_path_enabled).  Athena creates
    Iceberg v2 tables by default, so format-version is omitted.  Athena's
    DDL produces a timestamp-without-timezone (NTZ) column; this differs from
    the live tables' timestamptz but is sufficient for the partition-drop test
    (see decisions.md, entry "2026-12-03 — Fix Group 3c/3d ... Scratch table
    column type" — both NTZ and LTZ produce a clean 'delete' snapshot with the
    old partition gone and the recent row kept, verified on real Spark/Iceberg
    1.10.0 in review cycles 1 and 2).
    """
    location = _table_location(bucket)
    sql = (
        f"CREATE TABLE {database}.{SELFTEST_TABLE} "
        f"({_CREATE_COLS}) "
        f"PARTITIONED BY (day(sample_time)) "
        f"LOCATION '{location}' "
        f"TBLPROPERTIES ("
        f"'table_type'='ICEBERG', "
        f"'format'='parquet', "
        f"'write_data_path_enabled'='true'"
        f")"
    )
    _run_athena_query(athena_client, sql, database, workgroup)


def insert_test_rows(
    athena_client: Any,
    database: str,
    workgroup: str,
    *,
    old_ts: datetime,
    recent_ts: datetime,
) -> None:
    """Insert one row 3+ days old (to be deleted) and one recent row (to stay).

    Both timestamps are UTC noon on the respective day.  The vehicle_id values
    are 'selftest-v1' for the old row and 'selftest-v1' for the recent row;
    signal_name values are 'selftest-old' and 'selftest-recent' respectively.
    """
    fmt = "%Y-%m-%d %H:%M:%S"
    sql = (
        f"INSERT INTO {database}.{SELFTEST_TABLE} "
        f"(vehicle_id, signal_name, sample_time) VALUES "
        f"('selftest-v1', 'selftest-old', TIMESTAMP '{old_ts.strftime(fmt)}'), "
        f"('selftest-v1', 'selftest-recent', TIMESTAMP '{recent_ts.strftime(fmt)}')"
    )
    _run_athena_query(athena_client, sql, database, workgroup)


def start_retention_job(
    glue_client: Any,
    stage: str,
    *,
    database: str,
    bucket: str,
) -> str:
    """Start the retention Glue job for selftest_retention; return the run ID.

    Only --tables and --retention-days are overridden here.  All other required
    arguments (--stage, --database, --lake-bucket) come from the job's
    DefaultArguments set by the CDK construct (T3.1 / F6.2).

    The --tables selftest_retention argument is defined by F21.1's interface:
    allowed names are the three live tables and selftest_retention; selftest_retention
    may only be passed alone.  --retention-days 2 is below the 30-day floor that
    F21.1 enforces when any live table is selected, which is why selftest_retention
    must be passed alone.
    """
    job_name = _job_name(stage)
    resp = glue_client.start_job_run(
        JobName=job_name,
        Arguments={
            "--tables": SELFTEST_TABLE,
            "--retention-days": "2",
        },
    )
    return resp["JobRunId"]


def wait_for_job(
    glue_client: Any,
    stage: str,
    run_id: str,
    *,
    poll_interval: float = 10.0,
    timeout_s: float = 900.0,
) -> str:
    """Poll until the job run reaches a terminal state; return the state string.

    Timeout is 900 s (15 min) to allow for Glue 5.1 cold starts.  On timeout,
    the caller is expected to call batch_stop_job_run before dropping the table.
    """
    job_name = _job_name(stage)
    _TERMINAL = {"SUCCEEDED", "FAILED", "TIMEOUT", "ERROR", "STOPPED"}
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        resp = glue_client.get_job_run(JobName=job_name, RunId=run_id)
        state: str = resp["JobRun"]["JobRunState"]
        if state in _TERMINAL:
            return state
        time.sleep(poll_interval)
    raise TimeoutError(
        f"Glue job {job_name} run {run_id} did not reach a terminal state "
        f"within {timeout_s}s"
    )


def _stop_timed_out_job(
    glue_client: Any,
    stage: str,
    run_id: str,
    *,
    poll_interval: float = 5.0,
    stop_timeout_s: float = 120.0,
) -> None:
    """Call batch_stop_job_run then poll until the run reaches a terminal state.

    Called by run_live_check when wait_for_job raises TimeoutError, before the
    finally block drops the scratch table.  Dropping a table under a running
    job risks partial state; stopping first makes the cleanup safe.
    """
    job_name = _job_name(stage)
    glue_client.batch_stop_job_run(JobName=job_name, JobRunIds=[run_id])
    _TERMINAL = {"SUCCEEDED", "FAILED", "TIMEOUT", "ERROR", "STOPPED"}
    deadline = time.monotonic() + stop_timeout_s
    while time.monotonic() < deadline:
        resp = glue_client.get_job_run(JobName=job_name, RunId=run_id)
        state: str = resp["JobRun"]["JobRunState"]
        if state in _TERMINAL:
            return
        time.sleep(poll_interval)
    _LOG.warning(
        "_stop_timed_out_job: job %s run %s did not stop within %ss",
        job_name, run_id, stop_timeout_s,
    )


def count_rows(
    athena_client: Any,
    database: str,
    workgroup: str,
    *,
    where: str = "",
) -> int:
    """Return COUNT(*) from selftest_retention with an optional WHERE clause."""
    sql = f"SELECT COUNT(*) AS cnt FROM {database}.{SELFTEST_TABLE}"
    if where:
        sql += f" WHERE {where}"
    exec_id = _run_athena_query(athena_client, sql, database, workgroup)
    results = athena_client.get_query_results(QueryExecutionId=exec_id)
    rows = results["ResultSet"]["Rows"]
    # Row 0 is the header ("cnt"), row 1 is the value.
    if len(rows) < 2:
        return 0
    return int(rows[1]["Data"][0]["VarCharValue"])


def get_current_snapshot_id(
    glue_client: Any,
    s3_client: Any,
    database: str,
) -> int | None:
    """Return the current snapshot-id for selftest_retention, or None if no snapshots."""
    try:
        resp = glue_client.get_table(DatabaseName=database, Name=SELFTEST_TABLE)
    except glue_client.exceptions.EntityNotFoundException:
        return None
    metadata_location: str | None = (
        resp["Table"].get("Parameters", {}).get("metadata_location")
    )
    if not metadata_location:
        return None
    without_scheme = metadata_location[len("s3://"):]
    meta_bucket, meta_key = without_scheme.split("/", 1)
    obj = s3_client.get_object(Bucket=meta_bucket, Key=meta_key)
    metadata: dict = json.loads(obj["Body"].read().decode("utf-8"))
    return metadata.get("current-snapshot-id")


def verify_snapshot(
    glue_client: Any,
    s3_client: Any,
    database: str,
    *,
    expected_parent_snapshot_id: int,
) -> dict[str, Any]:
    """Read the latest Iceberg snapshot for selftest_retention and verify it.

    Uses Glue get_table to find metadata_location, then reads the metadata JSON
    from S3 to locate the current snapshot and extract its operation and summary.

    The snapshot's summary dict (not the top-level snapshot object) is the
    source of truth for 'operation': Iceberg stores operation inside summary.

    Asserts:
    - summary['operation'] == 'delete'  (a clean partition drop, not a rewrite)
    - summary contains 'spark.app.id'  (proves this is a Spark/Glue snapshot)
    - parent-snapshot-id matches expected_parent_snapshot_id
    - added-data-files is absent or 0
    - all added-*-delete-files keys are absent or 0

    Returns a dict with keys: snapshot_id, operation, parent_snapshot_id,
    added_data_files, added_delete_files (list of (key, val)), summary.
    """
    resp = glue_client.get_table(DatabaseName=database, Name=SELFTEST_TABLE)
    metadata_location: str | None = (
        resp["Table"].get("Parameters", {}).get("metadata_location")
    )
    if not metadata_location:
        raise RuntimeError(
            f"Table {database}.{SELFTEST_TABLE} has no metadata_location parameter "
            "in its Glue properties.  It may not be an Iceberg v2 table."
        )
    # Parse s3://bucket/key
    without_scheme = metadata_location[len("s3://"):]
    meta_bucket, meta_key = without_scheme.split("/", 1)
    obj = s3_client.get_object(Bucket=meta_bucket, Key=meta_key)
    metadata: dict = json.loads(obj["Body"].read().decode("utf-8"))

    current_snap_id = metadata.get("current-snapshot-id")
    snapshots: list[dict] = metadata.get("snapshots", [])
    snap = next(
        (s for s in snapshots if s.get("snapshot-id") == current_snap_id), None
    )
    if snap is None:
        raise RuntimeError(
            f"Snapshot {current_snap_id} not found in {metadata_location}. "
            f"Found {len(snapshots)} snapshot(s)."
        )
    # 'operation' lives inside summary, not at the snapshot top level.
    summary: dict = snap.get("summary") or {}
    operation = summary.get("operation")

    added_data = summary.get("added-data-files", "0")
    added_delete_files = [
        (k, v)
        for k, v in summary.items()
        if k.startswith("added-") and "delete-files" in k
    ]
    parent_snap_id = snap.get("parent-snapshot-id")

    # --- Assertions ---

    if operation != "delete":
        raise AssertionError(
            f"Expected summary['operation']='delete', got {operation!r}. "
            "The retention job did not produce a clean partition drop."
        )

    if "spark.app.id" not in summary:
        raise AssertionError(
            "Expected summary to contain 'spark.app.id' (proves this snapshot was "
            "written by the Glue/Spark job, not by Athena).  "
            f"summary keys: {sorted(summary.keys())}"
        )

    if parent_snap_id != expected_parent_snapshot_id:
        raise AssertionError(
            f"Expected parent-snapshot-id={expected_parent_snapshot_id!r}, "
            f"got {parent_snap_id!r}.  "
            "The snapshot may not be the one written by the job that just ran."
        )

    if str(added_data) not in ("0", "None") and added_data not in (None, 0, "0"):
        raise AssertionError(
            f"added-data-files={added_data!r}; expected 0 or absent. "
            "The retention job rewrote data files instead of dropping the partition."
        )
    for key, val in added_delete_files:
        if str(val) not in ("0", "None") and val not in (None, 0, "0"):
            raise AssertionError(
                f"{key}={val!r}; expected 0 or absent. "
                "Position-delete files were created (merge-on-read path)."
            )

    return {
        "snapshot_id": snap.get("snapshot-id"),
        "parent_snapshot_id": parent_snap_id,
        "operation": operation,
        "added_data_files": added_data,
        "added_delete_files": added_delete_files,
        "summary": summary,
    }


def drop_selftest_table(
    athena_client: Any,
    glue_client: Any,
    database: str,
    workgroup: str,
) -> bool:
    """Drop selftest_retention and confirm absence via Glue get_table.

    Returns True on success (table dropped and confirmed absent), False on
    any failure.  Details are logged at WARNING level; errors are NOT re-raised
    here — the caller decides whether to fail the check based on the return value.

    The Athena DROP TABLE also removes all data in the table (Iceberg behaviour).
    After the DROP, we confirm absence with Glue get_table, expecting
    EntityNotFoundException.  If get_table still returns the table, the drop
    is considered failed.
    """
    try:
        sql = f"DROP TABLE IF EXISTS {database}.{SELFTEST_TABLE}"
        _run_athena_query(athena_client, sql, database, workgroup)
    except Exception as exc:  # noqa: BLE001
        _LOG.warning(
            "drop_selftest_table: DROP TABLE failed — manual cleanup may be "
            "needed for %s.%s: %s",
            database, SELFTEST_TABLE, exc,
        )
        return False
    # Confirm the table is gone.
    try:
        glue_client.get_table(DatabaseName=database, Name=SELFTEST_TABLE)
        # If we get here, the table still exists after the DROP.
        _LOG.warning(
            "drop_selftest_table: DROP TABLE succeeded but %s.%s still exists in Glue "
            "(may need manual cleanup).",
            database, SELFTEST_TABLE,
        )
        return False
    except glue_client.exceptions.EntityNotFoundException:
        return True  # table is gone — good
    except Exception as exc:  # noqa: BLE001
        _LOG.warning(
            "drop_selftest_table: DROP TABLE succeeded but Glue get_table check "
            "raised an unexpected error for %s.%s: %s",
            database, SELFTEST_TABLE, exc,
        )
        return False


def run_live_check(
    stage: str,
    region: str,
    *,
    glue_client: Any,
    athena_client: Any,
    cfn_client: Any,
    s3_client: Any,
    spec_dir: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Orchestrate the full live retention check.

    Returns a result dict with key ``succeeded`` = True on full success.
    Raises on the first assertion failure; always drops the scratch table in
    a finally block, writes the output record (including any exception text) in
    the finally block.

    Parameters
    ----------
    stage:
        Deployment stage string (e.g. ``"staging"``).
    region:
        AWS region string (e.g. ``"us-west-2"``).
    glue_client, athena_client, cfn_client, s3_client:
        Injected boto3 clients (real in live tests, Stubbers in unit tests).
    spec_dir:
        Directory where the output .txt file is written.  Defaults to
        DEFAULT_SPEC_DIR (the spec's live-check/ directory).
    now:
        Inject the current UTC time (for deterministic tests).  Defaults to
        ``datetime.now(timezone.utc)`` when ``None``.
    """
    if spec_dir is None:
        spec_dir = DEFAULT_SPEC_DIR
    if now is None:
        now = datetime.now(timezone.utc)

    database = _database(stage)
    workgroup = _workgroup(stage)

    # -- Pre-flight ----------------------------------------------------------
    # Get bucket name and confirm the scratch table is absent.  Any failure
    # here writes a minimal preflight-failed record before re-raising.
    _preflight_exc: BaseException | None = None
    bucket: str = ""
    try:
        outputs = get_stack_outputs(cfn_client, stage)
        bucket = outputs.get("LakeBucketName") or ""
        if not bucket:
            raise RuntimeError(
                f"Stack {_stack_name(stage)} does not have a 'LakeBucketName' output. "
                "Ensure the lake stack has been deployed (deploy step 1)."
            )
        check_table_absent(glue_client, database, s3_client=s3_client, bucket=bucket)
    except BaseException as exc:  # noqa: BLE001
        _preflight_exc = exc

    if _preflight_exc is not None:
        _preflight_out: dict[str, Any] = {
            "stage": stage, "region": region, "database": database,
            "started_at": now.isoformat(), "succeeded": False,
            "error": str(_preflight_exc), "assertions": ["preflight_failed"],
        }
        try:
            spec_dir.mkdir(parents=True, exist_ok=True)
            ts_str = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            (spec_dir / f"retention-{ts_str}.txt").write_text(
                json.dumps(_preflight_out, indent=2, default=str)
            )
        except Exception:  # noqa: BLE001
            pass
        raise _preflight_exc

    # 3-day-old row: its day() partition is strictly before the 2-day cutoff.
    old_ts = (now - timedelta(days=3)).replace(
        hour=12, minute=0, second=0, microsecond=0
    )
    # 1-day-old row: its day() partition is after the cutoff; it must survive.
    recent_ts = (now - timedelta(days=1)).replace(
        hour=12, minute=0, second=0, microsecond=0
    )
    # Cutoff the job will compute: midnight UTC of (now - 2 days).
    cutoff_dt = (now - timedelta(days=2)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )

    output: dict[str, Any] = {
        "stage": stage,
        "region": region,
        "database": database,
        "bucket": bucket,
        "started_at": now.isoformat(),
        "old_ts": old_ts.isoformat(),
        "recent_ts": recent_ts.isoformat(),
        "cutoff_dt": cutoff_dt.isoformat(),
        "succeeded": False,
        "assertions": [],
    }

    _first_exception: BaseException | None = None
    run_id: str = ""

    try:
        # 1. Create Iceberg table via Athena DDL.
        create_selftest_table(athena_client, database, workgroup, bucket)
        output["assertions"].append("table_created")

        # 2. Insert one 3-day-old row and one 1-day-old row.
        insert_test_rows(
            athena_client, database, workgroup,
            old_ts=old_ts, recent_ts=recent_ts,
        )
        output["assertions"].append("rows_inserted")

        # 2b. Record the snapshot ID current after INSERT but before the job.
        #     This snapshot is the expected parent of the job's delete snapshot.
        #     Reading after INSERT (not before CREATE) ensures the table exists
        #     and has at least one committed snapshot.
        pre_job_snapshot_id = get_current_snapshot_id(glue_client, s3_client, database)
        if pre_job_snapshot_id is None:
            raise RuntimeError(
                "Could not read the current snapshot ID after inserting test rows. "
                "The selftest table may not have committed the INSERT snapshot yet."
            )
        output["pre_job_snapshot_id"] = pre_job_snapshot_id

        # 3. Start the retention Glue job for selftest_retention only.
        run_id = start_retention_job(
            glue_client, stage, database=database, bucket=bucket
        )
        output["job_run_id"] = run_id

        # 4. Wait for the job to finish.  On timeout: stop the job before drop.
        try:
            final_state = wait_for_job(glue_client, stage, run_id)
        except TimeoutError:
            _stop_timed_out_job(glue_client, stage, run_id)
            raise  # propagates to outer except BaseException

        output["job_run_state"] = final_state
        if final_state != "SUCCEEDED":
            raise AssertionError(
                f"Retention job run {run_id} ended with state {final_state!r}. "
                f"Check CloudWatch logs for job {_job_name(stage)}."
            )
        output["assertions"].append("job_succeeded")

        # 5. The 3-day partition should be gone.
        cutoff_literal = cutoff_dt.strftime("%Y-%m-%d %H:%M:%S")
        old_cnt = count_rows(
            athena_client, database, workgroup,
            where=f"sample_time < TIMESTAMP '{cutoff_literal}'",
        )
        output["old_partition_count"] = old_cnt
        if old_cnt != 0:
            raise AssertionError(
                f"Expected 0 rows before cutoff after retention, got {old_cnt}. "
                "The 3-day partition was not deleted by the retention job."
            )
        output["assertions"].append("old_partition_gone")

        # 6. Exactly 1 row must remain and it must be selftest-recent.
        total_cnt = count_rows(athena_client, database, workgroup)
        output["total_count_after"] = total_cnt
        if total_cnt != 1:
            raise AssertionError(
                f"Expected exactly 1 row after retention (the selftest-recent row), "
                f"got {total_cnt}.  "
                "The retention job may have deleted too much or left extra rows."
            )
        output["assertions"].append("recent_row_count_is_1")

        # Confirm the surviving row is selftest-recent (not selftest-old or anything else).
        recent_cnt = count_rows(
            athena_client, database, workgroup,
            where="signal_name = 'selftest-recent'",
        )
        output["recent_row_count"] = recent_cnt
        if recent_cnt != 1:
            raise AssertionError(
                f"Expected the surviving row to have signal_name='selftest-recent', "
                f"but that row has count={recent_cnt}.  "
                "The wrong row survived the retention run."
            )
        output["assertions"].append("recent_row_is_selftest_recent")

        # 7. Verify the job's snapshot is a clean partition drop.
        snap = verify_snapshot(
            glue_client,
            s3_client,
            database,
            expected_parent_snapshot_id=pre_job_snapshot_id,
        )
        output["snapshot"] = snap
        output["assertions"].append("snapshot_is_clean_delete")

        output["succeeded"] = True

    except BaseException as exc:  # noqa: BLE001
        _first_exception = exc
        output["error"] = str(exc)

    finally:
        # Always drop the scratch table regardless of success or failure.
        drop_ok = drop_selftest_table(athena_client, glue_client, database, workgroup)
        output["table_dropped"] = drop_ok
        if drop_ok:
            output["assertions"].append("table_dropped")
        else:
            output["assertions"].append("table_drop_failed")
            # Record the drop failure before writing the output file so the
            # file faithfully reflects the final state (W5).
            output["succeeded"] = False
            output["drop_error"] = (
                f"drop_selftest_table failed for {database}.{SELFTEST_TABLE} "
                "(manual cleanup needed)"
            )

        # Write the output record now (inside finally) so failures are recorded.
        try:
            spec_dir.mkdir(parents=True, exist_ok=True)
            ts_str = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            out_path = spec_dir / f"retention-{ts_str}.txt"
            out_path.write_text(json.dumps(output, indent=2, default=str))
            output["output_file"] = str(out_path)
            _LOG.info("Live check output written to %s", out_path)
        except Exception as write_exc:  # noqa: BLE001
            _LOG.warning("Failed to write live check output: %s", write_exc)

    # Re-raise the first exception from the try block (if any), after the drop.
    if _first_exception is not None:
        raise _first_exception

    # If the drop failed and no earlier exception, fail the check.
    if not drop_ok:
        raise AssertionError(
            f"Retention run succeeded but drop_selftest_table failed — "
            f"manual cleanup needed for {database}.{SELFTEST_TABLE}."
        )

    return output


# ---------------------------------------------------------------------------
# Live pytest test — skipped unless LIVE_TESTS=1
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    os.environ.get("LIVE_TESTS") != "1",
    reason=(
        "live check: set LIVE_TESTS=1 and CMS_LIVE_STAGE=<stage> to run against "
        "a deployed lake stack (after deploy step 1, retention schedule DISABLED)"
    ),
)
def test_selftest_retention_live() -> None:
    """Run the full live retention check against the deployed lake stack.

    Requires:
      - LIVE_TESTS=1
      - CMS_LIVE_STAGE set to the deployed stage (e.g. staging)
      - AWS_DEFAULT_REGION set to the deployment region
      - The cms-{stage}-fwe-lake stack deployed (at minimum deploy step 1)
      - The retention schedule DISABLED (fwe_lake_retention_enabled != "true")
    """
    import boto3  # local import: only needed in the live path

    stage = os.environ.get("CMS_LIVE_STAGE", "staging")
    region = os.environ.get("AWS_DEFAULT_REGION", "us-west-2")

    result = run_live_check(
        stage,
        region,
        glue_client=boto3.client("glue", region_name=region),
        athena_client=boto3.client("athena", region_name=region),
        cfn_client=boto3.client("cloudformation", region_name=region),
        s3_client=boto3.client("s3", region_name=region),
    )
    assert result["succeeded"], (
        f"Live check failed. Assertions reached: {result['assertions']}. "
        f"Output: {json.dumps(result, indent=2, default=str)}"
    )
