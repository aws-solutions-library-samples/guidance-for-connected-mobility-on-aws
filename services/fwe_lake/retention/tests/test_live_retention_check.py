# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for live_retention_check using botocore Stubber (not MagicMock).

Covers properties from F22.2 / F23.2:

  T1  start_retention_job passes exactly
        Arguments={"--tables": "selftest_retention", "--retention-days": "2"}
  T2  check_table_absent raises RuntimeError when get_table returns a table.
  T2b check_table_absent raises RuntimeError when S3 prefix has objects.
  T3  run_live_check's finally block calls drop_selftest_table even when
      start_job_run fails; the failed run still writes its output file.
  T4  Success path: full run_live_check with every Athena QueryString pinned
      (W2, W3).  Fails when old-partition assertion is removed (ML4). Fails
      when recent-row assertion is removed (ML5). Fails on wrong snapshot
      operation (ML6).  Fails when added-data-files=1 (MN4).
  T4b Mismatched parent-snapshot-id fails (MN2).
  T4c Cases: total=1/recent=0 (ML5c), total=2 (ML5b), and each of the three
      added-*-delete-files keys (MN3).
  T5  No SQL or Glue argument names a live table.
  T6  Drop failure after success: succeeded=False, drop_error recorded (W5).
  T6b Athena DROP raising is a failed drop, not a success (MN12).
  T6c Earlier failure + drop failure: original exception re-raised, both
      recorded (MN8b).
  T7  A failed run writes the output file with error text.
  T8  On timeout: batch_stop_job_run called before drop (W6).
  T8b _stop_timed_out_job calls batch_stop_job_run and polls until stopped.

No real AWS calls are made; every AWS interaction is served by a Stubber.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import boto3
import pytest
from botocore.stub import Stubber

import services.fwe_lake.retention.tests.live_retention_check as lrc_mod
from services.fwe_lake.retention.tests.live_retention_check import (
    SELFTEST_TABLE,
    _LIVE_TABLES,
    _SELFTEST_PREFIX,
    _database,
    _job_name,
    _stack_name,
    _stop_timed_out_job,
    _table_location,
    _workgroup,
    check_table_absent,
    drop_selftest_table,
    run_live_check,
    start_retention_job,
    verify_snapshot,
)

# ---------------------------------------------------------------------------
# Shared Stubber helpers
# ---------------------------------------------------------------------------

_STAGE = "staging"
_REGION = "us-east-1"
_DATABASE = _database(_STAGE)
_WORKGROUP = _workgroup(_STAGE)
_JOB_NAME = _job_name(_STAGE)
_STACK = _stack_name(_STAGE)
_BUCKET = "cms-staging-fwe-lake-us-east-1-123456789012"
_RUN_ID = "jr_test_abc123"
_TABLE_LOCATION = _table_location(_BUCKET)

# Fixed time injected into run_live_check for deterministic SQL pinning (W3).
_FIXED_NOW = datetime(2026, 12, 3, 15, 0, 0, tzinfo=timezone.utc)
_FMT = "%Y-%m-%d %H:%M:%S"
_FIXED_OLD_TS = (_FIXED_NOW - timedelta(days=3)).replace(hour=12, minute=0, second=0, microsecond=0)
_FIXED_RECENT_TS = (_FIXED_NOW - timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
_FIXED_CUTOFF_DT = (_FIXED_NOW - timedelta(days=2)).replace(hour=0, minute=0, second=0, microsecond=0)

# Snapshot IDs used in Stubbers.
_PRE_SNAP_ID = 1000   # snapshot present after INSERT (before job)
_CUR_SNAP_ID = 2000   # snapshot written by the job (parent = _PRE_SNAP_ID)

# Minimal valid Glue Table response for Stubber (all required fields present).
_GLUE_TABLE_RESPONSE = {
    "Table": {
        "Name": SELFTEST_TABLE,
        "DatabaseName": _DATABASE,
        "StorageDescriptor": {
            "Columns": [],
            "Location": _TABLE_LOCATION,
            "InputFormat": "org.apache.hadoop.mapred.FileInputFormat",
            "OutputFormat": "org.apache.hadoop.mapred.FileOutputFormat",
            "SerdeInfo": {
                "SerializationLibrary": (
                    "org.apache.hadoop.hive.serde2.lazy.LazySimpleSerDe"
                )
            },
            "BucketColumns": [],
            "SortColumns": [],
            "Parameters": {},
            "StoredAsSubDirectories": False,
        },
        "PartitionKeys": [],
        "TableType": "ICEBERG",
        "IsRegisteredWithLakeFormation": False,
        "CatalogId": "123456789012",
    }
}

# Glue Table response that includes a metadata_location pointing to our fake S3.
_META_BUCKET = "cms-staging-fwe-lake-us-east-1-123456789012"
_META_KEY = "selftest/selftest_retention/metadata/00001.metadata.json"

_GLUE_TABLE_WITH_META = {
    "Table": {
        **_GLUE_TABLE_RESPONSE["Table"],
        "Parameters": {
            "metadata_location": f"s3://{_META_BUCKET}/{_META_KEY}",
        },
    }
}

# CloudFormation describe_stacks response with LakeBucketName output.
_CFN_RESPONSE = {
    "Stacks": [
        {
            "StackName": _STACK,
            "StackStatus": "CREATE_COMPLETE",
            "CreationTime": datetime(2026, 1, 1, tzinfo=timezone.utc),
            "Outputs": [
                {
                    "OutputKey": "LakeBucketName",
                    "OutputValue": _BUCKET,
                }
            ],
        }
    ]
}

# Reusable Athena SUCCEEDED response builders.
def _athena_start(exec_id: str) -> dict:
    return {"QueryExecutionId": exec_id}


def _athena_succeeded(exec_id: str) -> dict:
    return {
        "QueryExecution": {
            "QueryExecutionId": exec_id,
            "Status": {"State": "SUCCEEDED"},
        }
    }


def _athena_count(exec_id: str, value: int) -> dict:
    """Stubber response for a COUNT(*) query result."""
    return {
        "ResultSet": {
            "Rows": [
                {"Data": [{"VarCharValue": "cnt"}]},
                {"Data": [{"VarCharValue": str(value)}]},
            ],
            "ResultSetMetadata": {
                "ColumnInfo": [
                    {
                        "CatalogName": "hive",
                        "SchemaName": "",
                        "TableName": "",
                        "Name": "cnt",
                        "Label": "cnt",
                        "Type": "bigint",
                        "Precision": 19,
                        "Scale": 0,
                        "Nullable": "UNKNOWN",
                        "CaseSensitive": False,
                    }
                ]
            },
        }
    }


def _make_metadata_json(
    *,
    operation_in_summary: bool = True,
    spark_app_id: bool = True,
    added_data_files: str | None = None,
    pre_snap_id: int = _PRE_SNAP_ID,
    cur_snap_id: int = _CUR_SNAP_ID,
    extra_summary_keys: dict | None = None,
) -> dict:
    """Build a minimal Iceberg metadata JSON dict for Stubber use.

    By default, 'operation' lives inside 'summary' (the correct Iceberg layout).
    Set operation_in_summary=False to put it at the snapshot top level
    (the C1 defect shape — verify_snapshot must reject this).
    extra_summary_keys are merged into summary (use to inject added-*-delete-files).
    """
    summary: dict = {}
    if operation_in_summary:
        summary["operation"] = "delete"
    if spark_app_id:
        summary["spark.app.id"] = "app-test-123"
    if added_data_files is not None:
        summary["added-data-files"] = added_data_files
    if extra_summary_keys:
        summary.update(extra_summary_keys)

    snap: dict = {
        "snapshot-id": cur_snap_id,
        "parent-snapshot-id": pre_snap_id,
        "sequence-number": 2,
        "timestamp-ms": 1700000000000,
        "manifest-list": "s3://bkt/manifest-list.avro",
        "schema-id": 0,
        "summary": summary,
    }
    if not operation_in_summary:
        # Defect shape: operation at top level instead of inside summary
        snap["operation"] = "delete"

    return {
        "format-version": 2,
        "table-uuid": "aaaa-bbbb-cccc",
        "current-snapshot-id": cur_snap_id,
        "snapshots": [
            {
                "snapshot-id": pre_snap_id,
                "sequence-number": 1,
                "timestamp-ms": 1699000000000,
                "manifest-list": "s3://bkt/manifest-list-old.avro",
                "schema-id": 0,
                "summary": {"operation": "append", "spark.app.id": "app-prev-456"},
            },
            snap,
        ],
    }


def _make_pre_snapshot_metadata(pre_snap_id: int = _PRE_SNAP_ID) -> dict:
    """Minimal Iceberg metadata with a single append snapshot (after INSERT, before job)."""
    return {
        "format-version": 2,
        "table-uuid": "aaaa-bbbb-cccc",
        "current-snapshot-id": pre_snap_id,
        "snapshots": [{
            "snapshot-id": pre_snap_id,
            "sequence-number": 1,
            "timestamp-ms": 1699000000000,
            "manifest-list": "s3://bkt/manifest-list-old.avro",
            "schema-id": 0,
            "summary": {"operation": "append", "spark.app.id": "app-prev-456"},
        }],
    }


def _s3_body(data: dict) -> object:
    encoded = json.dumps(data).encode("utf-8")
    class _Body:
        def read(self_inner) -> bytes:  # noqa: N805
            return encoded
    return _Body(), len(encoded)


def _add_s3_absent_check(s3_stub: Stubber) -> None:
    """Stub list_objects_v2 returning empty for the selftest S3 prefix."""
    prefix = f"{_SELFTEST_PREFIX}/{SELFTEST_TABLE}/"
    s3_stub.add_response(
        "list_objects_v2",
        {
            "Name": _BUCKET, "Prefix": prefix, "MaxKeys": 1,
            "KeyCount": 0, "IsTruncated": False,
        },
        expected_params={"Bucket": _BUCKET, "Prefix": prefix, "MaxKeys": 1},
    )


def _add_snapshot_read_after_insert(
    glue_stub: Stubber,
    s3_stub: Stubber,
    pre_snap_id: int = _PRE_SNAP_ID,
) -> None:
    """Stubs for get_current_snapshot_id called after insert_test_rows (W2)."""
    pre_meta = _make_pre_snapshot_metadata(pre_snap_id)
    body, length = _s3_body(pre_meta)
    glue_stub.add_response(
        "get_table",
        _GLUE_TABLE_WITH_META,
        expected_params={"DatabaseName": _DATABASE, "Name": SELFTEST_TABLE},
    )
    s3_stub.add_response(
        "get_object",
        {"Body": body, "ContentLength": length, "ContentType": "application/json"},
        expected_params={"Bucket": _META_BUCKET, "Key": _META_KEY},
    )


def _add_full_success_path(
    cfn_stub: Stubber,
    glue_stub: Stubber,
    athena_stub: Stubber,
    s3_stub: Stubber,
    *,
    now: datetime = _FIXED_NOW,
    old_cnt: int = 0,
    total_cnt: int = 1,
    recent_cnt: int = 1,
    metadata_json: dict | None = None,
    pre_snap_id: int = _PRE_SNAP_ID,
) -> None:
    """Add Stubber responses for a full successful run_live_check.

    All Athena QueryStrings are pinned with expected_params (W3).  Timestamps
    are derived from *now* (must match the now= passed to run_live_check).

    Sequence (after W2 fix):
      1.  CFN describe_stacks → LakeBucketName
      2.  Glue get_table (check_table_absent) → EntityNotFoundException
      2b. S3 list_objects_v2 (S3 prefix check in check_table_absent) → empty
      3.  Athena CREATE TABLE + poll → SUCCEEDED
      4.  Athena INSERT rows + poll → SUCCEEDED  [pinned W3]
      5.  Glue get_table (get_current_snapshot_id after INSERT)
      6.  S3 get_object (pre-snapshot metadata)
      7.  Glue start_job_run → JobRunId
      8.  Glue get_job_run → SUCCEEDED
      9.  Athena COUNT old rows + poll → old_cnt  [pinned W3]
      10. Athena COUNT total rows + poll → total_cnt  [pinned W3]
      11. Athena COUNT selftest-recent rows + poll → recent_cnt  [pinned W3]
      12. Glue get_table (verify_snapshot metadata_location)
      13. S3 get_object (post-snapshot metadata JSON)
      14. Athena DROP TABLE + poll → SUCCEEDED
      15. Glue get_table (confirm absent after drop) → EntityNotFoundException
    """
    if metadata_json is None:
        metadata_json = _make_metadata_json(pre_snap_id=pre_snap_id)

    # Build deterministic SQL strings from the injected now.
    old_ts = (now - timedelta(days=3)).replace(hour=12, minute=0, second=0, microsecond=0)
    recent_ts = (now - timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
    cutoff_dt = (now - timedelta(days=2)).replace(hour=0, minute=0, second=0, microsecond=0)
    fmt = "%Y-%m-%d %H:%M:%S"

    insert_sql = (
        f"INSERT INTO {_DATABASE}.{SELFTEST_TABLE} "
        f"(vehicle_id, signal_name, sample_time) VALUES "
        f"('selftest-v1', 'selftest-old', TIMESTAMP '{old_ts.strftime(fmt)}'), "
        f"('selftest-v1', 'selftest-recent', TIMESTAMP '{recent_ts.strftime(fmt)}')"
    )
    old_count_sql = (
        f"SELECT COUNT(*) AS cnt FROM {_DATABASE}.{SELFTEST_TABLE}"
        f" WHERE sample_time < TIMESTAMP '{cutoff_dt.strftime(fmt)}'"
    )
    total_count_sql = f"SELECT COUNT(*) AS cnt FROM {_DATABASE}.{SELFTEST_TABLE}"
    recent_count_sql = (
        f"SELECT COUNT(*) AS cnt FROM {_DATABASE}.{SELFTEST_TABLE}"
        f" WHERE signal_name = 'selftest-recent'"
    )
    drop_sql = f"DROP TABLE IF EXISTS {_DATABASE}.{SELFTEST_TABLE}"

    # 1. CFN describe_stacks
    cfn_stub.add_response(
        "describe_stacks",
        _CFN_RESPONSE,
        expected_params={"StackName": _STACK},
    )

    # 2. Glue get_table for check_table_absent → absent
    glue_stub.add_client_error(
        "get_table",
        service_error_code="EntityNotFoundException",
        service_message="Table not found",
        expected_params={"DatabaseName": _DATABASE, "Name": SELFTEST_TABLE},
    )

    # 2b. S3 list_objects_v2 for S3 prefix check in check_table_absent
    _add_s3_absent_check(s3_stub)

    # 3. Athena CREATE TABLE — pinned SQL using literals
    create_sql = (
        f"CREATE TABLE {_DATABASE}.{SELFTEST_TABLE} "
        f"(vehicle_id STRING, signal_name STRING, sample_time TIMESTAMP) "
        f"PARTITIONED BY (day(sample_time)) "
        f"LOCATION '{_TABLE_LOCATION}' "
        f"TBLPROPERTIES ("
        f"'table_type'='ICEBERG', "
        f"'format'='parquet', "
        f"'write_data_path_enabled'='true'"
        f")"
    )
    athena_stub.add_response(
        "start_query_execution",
        _athena_start("qe-create"),
        expected_params={
            "QueryString": create_sql,
            "QueryExecutionContext": {"Database": _DATABASE},
            "WorkGroup": _WORKGROUP,
        },
    )
    athena_stub.add_response(
        "get_query_execution", _athena_succeeded("qe-create"),
        expected_params={"QueryExecutionId": "qe-create"},
    )

    # 4. Athena INSERT rows — pinned SQL with deterministic timestamps (W3/MN7)
    athena_stub.add_response(
        "start_query_execution",
        _athena_start("qe-insert"),
        expected_params={
            "QueryString": insert_sql,
            "QueryExecutionContext": {"Database": _DATABASE},
            "WorkGroup": _WORKGROUP,
        },
    )
    athena_stub.add_response(
        "get_query_execution", _athena_succeeded("qe-insert"),
        expected_params={"QueryExecutionId": "qe-insert"},
    )

    # 5+6. get_current_snapshot_id after INSERT (W2)
    _add_snapshot_read_after_insert(glue_stub, s3_stub, pre_snap_id)

    # 7. Glue start_job_run → JobRunId
    glue_stub.add_response(
        "start_job_run",
        {"JobRunId": _RUN_ID},
        expected_params={
            "JobName": _JOB_NAME,
            "Arguments": {
                "--tables": SELFTEST_TABLE,
                "--retention-days": "2",
            },
        },
    )

    # 8. Glue get_job_run → SUCCEEDED
    glue_stub.add_response(
        "get_job_run",
        {
            "JobRun": {
                "JobName": _JOB_NAME,
                "Id": _RUN_ID,
                "JobRunState": "SUCCEEDED",
            }
        },
        expected_params={"JobName": _JOB_NAME, "RunId": _RUN_ID},
    )

    # 9. Athena COUNT old rows — pinned SQL with cutoff timestamp (W3/MN5)
    athena_stub.add_response(
        "start_query_execution",
        _athena_start("qe-old-cnt"),
        expected_params={
            "QueryString": old_count_sql,
            "QueryExecutionContext": {"Database": _DATABASE},
            "WorkGroup": _WORKGROUP,
        },
    )
    athena_stub.add_response(
        "get_query_execution", _athena_succeeded("qe-old-cnt"),
        expected_params={"QueryExecutionId": "qe-old-cnt"},
    )
    athena_stub.add_response(
        "get_query_results",
        _athena_count("qe-old-cnt", old_cnt),
        expected_params={"QueryExecutionId": "qe-old-cnt"},
    )

    # 10. Athena COUNT total rows — pinned SQL (W3/ML5b)
    athena_stub.add_response(
        "start_query_execution",
        _athena_start("qe-total-cnt"),
        expected_params={
            "QueryString": total_count_sql,
            "QueryExecutionContext": {"Database": _DATABASE},
            "WorkGroup": _WORKGROUP,
        },
    )
    athena_stub.add_response(
        "get_query_execution", _athena_succeeded("qe-total-cnt"),
        expected_params={"QueryExecutionId": "qe-total-cnt"},
    )
    athena_stub.add_response(
        "get_query_results",
        _athena_count("qe-total-cnt", total_cnt),
        expected_params={"QueryExecutionId": "qe-total-cnt"},
    )

    # 11. Athena COUNT selftest-recent rows — pinned SQL (W3/MN6/ML5c)
    athena_stub.add_response(
        "start_query_execution",
        _athena_start("qe-recent-cnt"),
        expected_params={
            "QueryString": recent_count_sql,
            "QueryExecutionContext": {"Database": _DATABASE},
            "WorkGroup": _WORKGROUP,
        },
    )
    athena_stub.add_response(
        "get_query_execution", _athena_succeeded("qe-recent-cnt"),
        expected_params={"QueryExecutionId": "qe-recent-cnt"},
    )
    athena_stub.add_response(
        "get_query_results",
        _athena_count("qe-recent-cnt", recent_cnt),
        expected_params={"QueryExecutionId": "qe-recent-cnt"},
    )

    # 12. Glue get_table for verify_snapshot → metadata_location
    glue_stub.add_response(
        "get_table",
        _GLUE_TABLE_WITH_META,
        expected_params={"DatabaseName": _DATABASE, "Name": SELFTEST_TABLE},
    )

    # 13. S3 get_object → post-snapshot metadata JSON
    body, length = _s3_body(metadata_json)
    s3_stub.add_response(
        "get_object",
        {"Body": body, "ContentLength": length, "ContentType": "application/json"},
        expected_params={"Bucket": _META_BUCKET, "Key": _META_KEY},
    )

    # 14. Athena DROP TABLE — pinned SQL using literal table name
    athena_stub.add_response(
        "start_query_execution",
        _athena_start("qe-drop"),
        expected_params={
            "QueryString": drop_sql,
            "QueryExecutionContext": {"Database": _DATABASE},
            "WorkGroup": _WORKGROUP,
        },
    )
    athena_stub.add_response(
        "get_query_execution", _athena_succeeded("qe-drop"),
        expected_params={"QueryExecutionId": "qe-drop"},
    )

    # 15. Glue get_table (confirm absent after drop) → EntityNotFoundException
    glue_stub.add_client_error(
        "get_table",
        service_error_code="EntityNotFoundException",
        service_message="Table not found",
        expected_params={"DatabaseName": _DATABASE, "Name": SELFTEST_TABLE},
    )


# ---------------------------------------------------------------------------
# T1: Glue arguments check
# ---------------------------------------------------------------------------


def test_start_retention_job_uses_correct_arguments() -> None:
    """start_retention_job passes --tables selftest_retention and --retention-days 2.

    Uses botocore Stubber with expected_params to strictly verify the Arguments
    dict (mutant: change either value → Stubber raises ParamValidationError).
    """
    glue = boto3.client("glue", region_name=_REGION)
    stub = Stubber(glue)

    # Strictly match the Arguments dict.
    stub.add_response(
        "start_job_run",
        {"JobRunId": _RUN_ID},
        expected_params={
            "JobName": _JOB_NAME,
            "Arguments": {
                "--tables": SELFTEST_TABLE,       # "selftest_retention"
                "--retention-days": "2",          # str, not int
            },
        },
    )

    with stub:
        run_id = start_retention_job(
            glue, _STAGE, database=_DATABASE, bucket=_BUCKET
        )

    assert run_id == _RUN_ID
    stub.assert_no_pending_responses()


# ---------------------------------------------------------------------------
# T2: Refusal when table exists
# ---------------------------------------------------------------------------


def test_check_table_absent_refuses_when_table_exists() -> None:
    """check_table_absent raises RuntimeError when get_table returns a table.

    Verifies that the live check refuses to proceed if a previous run left
    selftest_retention behind.
    """
    glue = boto3.client("glue", region_name=_REGION)
    stub = Stubber(glue)

    # Return an existing table (no EntityNotFoundException).
    stub.add_response(
        "get_table",
        _GLUE_TABLE_RESPONSE,
        expected_params={
            "DatabaseName": _DATABASE,
            "Name": SELFTEST_TABLE,
        },
    )

    with stub:
        with pytest.raises(RuntimeError, match="already exists"):
            check_table_absent(glue, _DATABASE)

    stub.assert_no_pending_responses()


# ---------------------------------------------------------------------------
# T3: Drop runs after failure; failed run writes output file
# ---------------------------------------------------------------------------


def test_drop_runs_after_start_job_failure(tmp_path: Path) -> None:
    """run_live_check's finally block calls drop_selftest_table even when start_job_run fails.

    Also asserts the output file is written even when the run fails (W4).

    Sequence (W2 order):
      1. CFN describe_stacks → LakeBucketName (OK)
      2. Glue get_table (check_table_absent) → EntityNotFoundException
      2b. S3 list_objects_v2 → empty
      3. Athena CREATE TABLE + poll → SUCCEEDED
      4. Athena INSERT rows + poll → SUCCEEDED
      5. Glue get_table + S3 get_object (get_current_snapshot_id after INSERT)
      6. Glue start_job_run → InternalServiceException (simulated failure)
      7. Athena DROP TABLE + poll → SUCCEEDED  ← must be consumed
      8. Glue get_table (confirm absent after drop) → EntityNotFoundException
    """
    glue = boto3.client("glue", region_name=_REGION)
    athena = boto3.client("athena", region_name=_REGION)
    cfn = boto3.client("cloudformation", region_name=_REGION)
    s3 = boto3.client("s3", region_name=_REGION)

    glue_stub = Stubber(glue)
    athena_stub = Stubber(athena)
    cfn_stub = Stubber(cfn)
    s3_stub = Stubber(s3)

    # 1. CFN describe_stacks → LakeBucketName
    cfn_stub.add_response(
        "describe_stacks",
        _CFN_RESPONSE,
        expected_params={"StackName": _STACK},
    )

    # 2. Glue get_table (check_table_absent) → absent
    glue_stub.add_client_error(
        "get_table",
        service_error_code="EntityNotFoundException",
        service_message="Table not found",
        expected_params={"DatabaseName": _DATABASE, "Name": SELFTEST_TABLE},
    )

    # 2b. S3 list_objects_v2 → empty
    _add_s3_absent_check(s3_stub)

    # 3. Athena CREATE TABLE
    athena_stub.add_response("start_query_execution", _athena_start("qe-create"))
    athena_stub.add_response(
        "get_query_execution", _athena_succeeded("qe-create")
    )

    # 4. Athena INSERT rows
    athena_stub.add_response("start_query_execution", _athena_start("qe-insert"))
    athena_stub.add_response(
        "get_query_execution", _athena_succeeded("qe-insert")
    )

    # 5. get_current_snapshot_id after INSERT (W2)
    _add_snapshot_read_after_insert(glue_stub, s3_stub)

    # 6. Glue start_job_run → fails (simulates a Glue API error)
    glue_stub.add_client_error(
        "start_job_run",
        service_error_code="InternalServiceException",
        service_message="simulated internal service failure",
        expected_params={
            "JobName": _JOB_NAME,
            "Arguments": {
                "--tables": SELFTEST_TABLE,
                "--retention-days": "2",
            },
        },
    )

    # 7. Athena DROP TABLE (the finally block must call this)
    drop_sql = f"DROP TABLE IF EXISTS {_DATABASE}.{SELFTEST_TABLE}"
    athena_stub.add_response(
        "start_query_execution",
        _athena_start("qe-drop"),
        expected_params={
            "QueryString": drop_sql,
            "QueryExecutionContext": {"Database": _DATABASE},
            "WorkGroup": _WORKGROUP,
        },
    )
    athena_stub.add_response(
        "get_query_execution", _athena_succeeded("qe-drop"),
    )

    # 8. Glue get_table (confirm absent after drop) → EntityNotFoundException
    glue_stub.add_client_error(
        "get_table",
        service_error_code="EntityNotFoundException",
        service_message="Table not found",
        expected_params={"DatabaseName": _DATABASE, "Name": SELFTEST_TABLE},
    )

    # run_live_check should raise because of the start_job_run failure.
    with cfn_stub, glue_stub, athena_stub, s3_stub:
        with pytest.raises(Exception):
            run_live_check(
                _STAGE,
                _REGION,
                glue_client=glue,
                athena_client=athena,
                cfn_client=cfn,
                s3_client=s3,
                spec_dir=tmp_path,
                now=_FIXED_NOW,
            )

    # All stubbed responses consumed → the DROP TABLE call was made.
    cfn_stub.assert_no_pending_responses()
    glue_stub.assert_no_pending_responses()
    athena_stub.assert_no_pending_responses()
    s3_stub.assert_no_pending_responses()

    # Output file must have been written even though the run failed (W4).
    output_files = list(tmp_path.glob("retention-*.txt"))
    assert output_files, (
        "run_live_check must write an output file in finally even when the run fails (W4)"
    )
    output = json.loads(output_files[0].read_text())
    assert output["succeeded"] is False, "Failed run must record succeeded=False"
    assert "error" in output, "Failed run must record error text in the output"


# ---------------------------------------------------------------------------
# T4: Success path with every assertion verified
# ---------------------------------------------------------------------------


def test_run_live_check_success_path(tmp_path: Path) -> None:
    """Full success path: all assertions pass, output written, succeeded=True.

    Pinned expected_params on CREATE TABLE and DROP TABLE QueryStrings (W3).
    Uses metadata JSON with operation inside summary (C1 correct layout).
    """
    glue = boto3.client("glue", region_name=_REGION)
    athena = boto3.client("athena", region_name=_REGION)
    cfn = boto3.client("cloudformation", region_name=_REGION)
    s3 = boto3.client("s3", region_name=_REGION)

    glue_stub = Stubber(glue)
    athena_stub = Stubber(athena)
    cfn_stub = Stubber(cfn)
    s3_stub = Stubber(s3)

    _add_full_success_path(
        cfn_stub, glue_stub, athena_stub, s3_stub,
        now=_FIXED_NOW,
        old_cnt=0,
        total_cnt=1,
        recent_cnt=1,
        metadata_json=_make_metadata_json(
            operation_in_summary=True,
            spark_app_id=True,
        ),
    )

    with cfn_stub, glue_stub, athena_stub, s3_stub:
        result = run_live_check(
            _STAGE,
            _REGION,
            glue_client=glue,
            athena_client=athena,
            cfn_client=cfn,
            s3_client=s3,
            spec_dir=tmp_path,
            now=_FIXED_NOW,
        )

    assert result["succeeded"] is True
    assert "snapshot_is_clean_delete" in result["assertions"]
    assert "table_dropped" in result["assertions"]
    output_files = list(tmp_path.glob("retention-*.txt"))
    assert output_files, "Output file must be written on success"

    cfn_stub.assert_no_pending_responses()
    glue_stub.assert_no_pending_responses()
    athena_stub.assert_no_pending_responses()
    s3_stub.assert_no_pending_responses()


def test_verify_snapshot_rejects_top_level_operation() -> None:
    """verify_snapshot must fail when operation is at the snapshot top level.

    This is the C1 defect: snap.get('operation') works, but the correct read
    is summary.get('operation').  A metadata JSON with operation only at the
    top level and not inside summary must cause verify_snapshot to raise.
    """
    glue = boto3.client("glue", region_name=_REGION)
    s3 = boto3.client("s3", region_name=_REGION)
    glue_stub = Stubber(glue)
    s3_stub = Stubber(s3)

    # Metadata with operation at top level only (not in summary)
    bad_meta = _make_metadata_json(operation_in_summary=False, spark_app_id=True)
    meta_body = json.dumps(bad_meta).encode("utf-8")

    class _Body:
        def read(self_inner) -> bytes:
            return meta_body

    glue_stub.add_response(
        "get_table",
        _GLUE_TABLE_WITH_META,
        expected_params={"DatabaseName": _DATABASE, "Name": SELFTEST_TABLE},
    )
    s3_stub.add_response(
        "get_object",
        {"Body": _Body(), "ContentLength": len(meta_body), "ContentType": "application/json"},
        expected_params={"Bucket": _META_BUCKET, "Key": _META_KEY},
    )

    with glue_stub, s3_stub:
        with pytest.raises(AssertionError, match="operation"):
            verify_snapshot(glue, s3, _DATABASE, expected_parent_snapshot_id=_PRE_SNAP_ID)

    glue_stub.assert_no_pending_responses()
    s3_stub.assert_no_pending_responses()


def test_verify_snapshot_rejects_missing_spark_app_id() -> None:
    """verify_snapshot fails when summary lacks spark.app.id.

    Proves the snapshot is from the Glue job, not from an Athena operation.
    """
    glue = boto3.client("glue", region_name=_REGION)
    s3 = boto3.client("s3", region_name=_REGION)
    glue_stub = Stubber(glue)
    s3_stub = Stubber(s3)

    bad_meta = _make_metadata_json(operation_in_summary=True, spark_app_id=False)
    meta_body = json.dumps(bad_meta).encode("utf-8")

    class _Body:
        def read(self_inner) -> bytes:
            return meta_body

    glue_stub.add_response(
        "get_table",
        _GLUE_TABLE_WITH_META,
        expected_params={"DatabaseName": _DATABASE, "Name": SELFTEST_TABLE},
    )
    s3_stub.add_response(
        "get_object",
        {"Body": _Body(), "ContentLength": len(meta_body), "ContentType": "application/json"},
        expected_params={"Bucket": _META_BUCKET, "Key": _META_KEY},
    )

    with glue_stub, s3_stub:
        with pytest.raises(AssertionError, match="spark.app.id"):
            verify_snapshot(glue, s3, _DATABASE, expected_parent_snapshot_id=_PRE_SNAP_ID)


def test_verify_snapshot_rejects_added_data_files(tmp_path: Path) -> None:
    """verify_snapshot fails when added-data-files=1 in the snapshot summary.

    ML-equivalent: a retention job that rewrites files should be caught.
    """
    glue = boto3.client("glue", region_name=_REGION)
    s3 = boto3.client("s3", region_name=_REGION)
    glue_stub = Stubber(glue)
    s3_stub = Stubber(s3)

    bad_meta = _make_metadata_json(
        operation_in_summary=True,
        spark_app_id=True,
        added_data_files="1",
    )
    meta_body = json.dumps(bad_meta).encode("utf-8")

    class _Body:
        def read(self_inner) -> bytes:
            return meta_body

    glue_stub.add_response(
        "get_table",
        _GLUE_TABLE_WITH_META,
        expected_params={"DatabaseName": _DATABASE, "Name": SELFTEST_TABLE},
    )
    s3_stub.add_response(
        "get_object",
        {"Body": _Body(), "ContentLength": len(meta_body), "ContentType": "application/json"},
        expected_params={"Bucket": _META_BUCKET, "Key": _META_KEY},
    )

    with glue_stub, s3_stub:
        with pytest.raises(AssertionError, match="added-data-files"):
            verify_snapshot(glue, s3, _DATABASE, expected_parent_snapshot_id=_PRE_SNAP_ID)


def test_success_path_fails_when_old_partition_not_deleted(tmp_path: Path) -> None:
    """ML4: run_live_check must fail when old_cnt != 0 (old partition not gone)."""
    glue = boto3.client("glue", region_name=_REGION)
    athena = boto3.client("athena", region_name=_REGION)
    cfn = boto3.client("cloudformation", region_name=_REGION)
    s3 = boto3.client("s3", region_name=_REGION)

    glue_stub = Stubber(glue)
    athena_stub = Stubber(athena)
    cfn_stub = Stubber(cfn)
    s3_stub = Stubber(s3)

    # old_cnt=1 → the old-partition assertion must fire.
    # Sequence stops after the old-cnt count; drop still runs in finally.
    # 1. CFN
    cfn_stub.add_response(
        "describe_stacks", _CFN_RESPONSE, expected_params={"StackName": _STACK},
    )
    # 2. check_table_absent
    glue_stub.add_client_error(
        "get_table", service_error_code="EntityNotFoundException",
        service_message="Table not found",
        expected_params={"DatabaseName": _DATABASE, "Name": SELFTEST_TABLE},
    )
    # 2b. S3 check
    _add_s3_absent_check(s3_stub)
    # 3. CREATE
    athena_stub.add_response("start_query_execution", _athena_start("qe-create"))
    athena_stub.add_response("get_query_execution", _athena_succeeded("qe-create"))
    # 4. INSERT
    athena_stub.add_response("start_query_execution", _athena_start("qe-insert"))
    athena_stub.add_response("get_query_execution", _athena_succeeded("qe-insert"))
    # 5. get_current_snapshot_id after INSERT
    _add_snapshot_read_after_insert(glue_stub, s3_stub)
    # 6. start_job_run
    glue_stub.add_response(
        "start_job_run", {"JobRunId": _RUN_ID},
        expected_params={
            "JobName": _JOB_NAME,
            "Arguments": {"--tables": SELFTEST_TABLE, "--retention-days": "2"},
        },
    )
    # 7. get_job_run SUCCEEDED
    glue_stub.add_response(
        "get_job_run",
        {"JobRun": {"JobName": _JOB_NAME, "Id": _RUN_ID, "JobRunState": "SUCCEEDED"}},
        expected_params={"JobName": _JOB_NAME, "RunId": _RUN_ID},
    )
    # 8. COUNT old rows → 1 (old partition still present — ML4 shape)
    old_count_sql = (
        f"SELECT COUNT(*) AS cnt FROM {_DATABASE}.{SELFTEST_TABLE}"
        f" WHERE sample_time < TIMESTAMP '{_FIXED_CUTOFF_DT.strftime(_FMT)}'"
    )
    athena_stub.add_response(
        "start_query_execution", _athena_start("qe-old-cnt"),
        expected_params={
            "QueryString": old_count_sql,
            "QueryExecutionContext": {"Database": _DATABASE},
            "WorkGroup": _WORKGROUP,
        },
    )
    athena_stub.add_response("get_query_execution", _athena_succeeded("qe-old-cnt"))
    athena_stub.add_response(
        "get_query_results", _athena_count("qe-old-cnt", 1),
        expected_params={"QueryExecutionId": "qe-old-cnt"},
    )
    # finally: DROP + confirm absent
    drop_sql = f"DROP TABLE IF EXISTS {_DATABASE}.{SELFTEST_TABLE}"
    athena_stub.add_response(
        "start_query_execution", _athena_start("qe-drop"),
        expected_params={
            "QueryString": drop_sql,
            "QueryExecutionContext": {"Database": _DATABASE},
            "WorkGroup": _WORKGROUP,
        },
    )
    athena_stub.add_response("get_query_execution", _athena_succeeded("qe-drop"))
    glue_stub.add_client_error(
        "get_table", service_error_code="EntityNotFoundException",
        service_message="Table not found",
        expected_params={"DatabaseName": _DATABASE, "Name": SELFTEST_TABLE},
    )

    with cfn_stub, glue_stub, athena_stub, s3_stub:
        with pytest.raises(AssertionError, match="3-day partition"):
            run_live_check(
                _STAGE, _REGION,
                glue_client=glue, athena_client=athena,
                cfn_client=cfn, s3_client=s3,
                spec_dir=tmp_path, now=_FIXED_NOW,
            )

    glue_stub.assert_no_pending_responses()
    athena_stub.assert_no_pending_responses()


def test_success_path_fails_when_no_recent_row(tmp_path: Path) -> None:
    """ML5: run_live_check must fail when total_cnt == 0 (recent row deleted)."""
    glue = boto3.client("glue", region_name=_REGION)
    athena = boto3.client("athena", region_name=_REGION)
    cfn = boto3.client("cloudformation", region_name=_REGION)
    s3 = boto3.client("s3", region_name=_REGION)

    glue_stub = Stubber(glue)
    athena_stub = Stubber(athena)
    cfn_stub = Stubber(cfn)
    s3_stub = Stubber(s3)

    # Sequence: same as ML4 path but old_cnt=0 and total_cnt=0
    cfn_stub.add_response(
        "describe_stacks", _CFN_RESPONSE, expected_params={"StackName": _STACK},
    )
    # check_table_absent
    glue_stub.add_client_error(
        "get_table", service_error_code="EntityNotFoundException",
        service_message="Table not found",
        expected_params={"DatabaseName": _DATABASE, "Name": SELFTEST_TABLE},
    )
    _add_s3_absent_check(s3_stub)
    athena_stub.add_response("start_query_execution", _athena_start("qe-create"))
    athena_stub.add_response("get_query_execution", _athena_succeeded("qe-create"))
    athena_stub.add_response("start_query_execution", _athena_start("qe-insert"))
    athena_stub.add_response("get_query_execution", _athena_succeeded("qe-insert"))
    # get_current_snapshot_id after INSERT
    _add_snapshot_read_after_insert(glue_stub, s3_stub)
    glue_stub.add_response(
        "start_job_run", {"JobRunId": _RUN_ID},
        expected_params={
            "JobName": _JOB_NAME,
            "Arguments": {"--tables": SELFTEST_TABLE, "--retention-days": "2"},
        },
    )
    glue_stub.add_response(
        "get_job_run",
        {"JobRun": {"JobName": _JOB_NAME, "Id": _RUN_ID, "JobRunState": "SUCCEEDED"}},
        expected_params={"JobName": _JOB_NAME, "RunId": _RUN_ID},
    )
    # old cnt = 0 (old partition gone — good) — pinned SQL
    old_count_sql = (
        f"SELECT COUNT(*) AS cnt FROM {_DATABASE}.{SELFTEST_TABLE}"
        f" WHERE sample_time < TIMESTAMP '{_FIXED_CUTOFF_DT.strftime(_FMT)}'"
    )
    athena_stub.add_response(
        "start_query_execution", _athena_start("qe-old-cnt"),
        expected_params={
            "QueryString": old_count_sql,
            "QueryExecutionContext": {"Database": _DATABASE},
            "WorkGroup": _WORKGROUP,
        },
    )
    athena_stub.add_response("get_query_execution", _athena_succeeded("qe-old-cnt"))
    athena_stub.add_response(
        "get_query_results", _athena_count("qe-old-cnt", 0),
        expected_params={"QueryExecutionId": "qe-old-cnt"},
    )
    # total cnt = 0 (recent row also gone — ML5 shape) — pinned SQL
    total_count_sql = f"SELECT COUNT(*) AS cnt FROM {_DATABASE}.{SELFTEST_TABLE}"
    athena_stub.add_response(
        "start_query_execution", _athena_start("qe-total-cnt"),
        expected_params={
            "QueryString": total_count_sql,
            "QueryExecutionContext": {"Database": _DATABASE},
            "WorkGroup": _WORKGROUP,
        },
    )
    athena_stub.add_response("get_query_execution", _athena_succeeded("qe-total-cnt"))
    athena_stub.add_response(
        "get_query_results", _athena_count("qe-total-cnt", 0),
        expected_params={"QueryExecutionId": "qe-total-cnt"},
    )
    # finally: DROP + confirm absent
    drop_sql = f"DROP TABLE IF EXISTS {_DATABASE}.{SELFTEST_TABLE}"
    athena_stub.add_response(
        "start_query_execution", _athena_start("qe-drop"),
        expected_params={
            "QueryString": drop_sql,
            "QueryExecutionContext": {"Database": _DATABASE},
            "WorkGroup": _WORKGROUP,
        },
    )
    athena_stub.add_response("get_query_execution", _athena_succeeded("qe-drop"))
    glue_stub.add_client_error(
        "get_table", service_error_code="EntityNotFoundException",
        service_message="Table not found",
        expected_params={"DatabaseName": _DATABASE, "Name": SELFTEST_TABLE},
    )

    with cfn_stub, glue_stub, athena_stub, s3_stub:
        with pytest.raises(AssertionError, match="1 row"):
            run_live_check(
                _STAGE, _REGION,
                glue_client=glue, athena_client=athena,
                cfn_client=cfn, s3_client=s3,
                spec_dir=tmp_path, now=_FIXED_NOW,
            )

    glue_stub.assert_no_pending_responses()
    athena_stub.assert_no_pending_responses()


# ---------------------------------------------------------------------------
# T5: No SQL or Glue argument names a live table
# ---------------------------------------------------------------------------


def test_no_live_table_name_in_any_sql_or_glue_call(tmp_path: Path) -> None:
    """No SQL text or Glue argument sent by run_live_check names a live table.

    Intercepts all Athena start_query_execution and Glue start_job_run calls
    and verifies the QueryString and Arguments dict contain none of
    signal_samples, location_samples, sample_errors.
    """
    # We track all QueryStrings and Arguments by patching _run_athena_query
    # and start_retention_job at the module level.
    captured_queries: list[str] = []
    captured_job_args: list[dict] = []

    glue = boto3.client("glue", region_name=_REGION)
    athena = boto3.client("athena", region_name=_REGION)
    cfn = boto3.client("cloudformation", region_name=_REGION)
    s3 = boto3.client("s3", region_name=_REGION)

    glue_stub = Stubber(glue)
    athena_stub = Stubber(athena)
    cfn_stub = Stubber(cfn)
    s3_stub = Stubber(s3)

    _add_full_success_path(
        cfn_stub, glue_stub, athena_stub, s3_stub,
        now=_FIXED_NOW, old_cnt=0, total_cnt=1, recent_cnt=1,
    )

    original_run_athena = lrc_mod._run_athena_query

    def capturing_run_athena(athena_client, sql, database, workgroup, **kwargs):
        captured_queries.append(sql)
        return original_run_athena(athena_client, sql, database, workgroup, **kwargs)

    with cfn_stub, glue_stub, athena_stub, s3_stub:
        with patch.object(lrc_mod, "_run_athena_query", capturing_run_athena):
            run_live_check(
                _STAGE, _REGION,
                glue_client=glue, athena_client=athena,
                cfn_client=cfn, s3_client=s3,
                spec_dir=tmp_path,
                now=_FIXED_NOW,
            )

    # Every captured SQL must not name a live table
    for sql in captured_queries:
        for live_table in _LIVE_TABLES:
            assert live_table not in sql, (
                f"SQL sent by live check contains live table name {live_table!r}: {sql!r}"
            )

    # Verify captured queries include the literals 'selftest_retention' and
    # 's3://<bucket>/selftest/selftest_retention/' (W3: pinned to literals).
    create_sqls = [q for q in captured_queries if "CREATE TABLE" in q]
    assert create_sqls, "No CREATE TABLE query was captured"
    assert SELFTEST_TABLE in create_sqls[0], (
        f"CREATE TABLE SQL must reference {SELFTEST_TABLE!r}"
    )
    assert f"selftest/{SELFTEST_TABLE}/" in create_sqls[0], (
        f"CREATE TABLE SQL must include the literal selftest/{SELFTEST_TABLE}/ path"
    )

    drop_sqls = [q for q in captured_queries if "DROP TABLE" in q]
    assert drop_sqls, "No DROP TABLE query was captured"
    assert SELFTEST_TABLE in drop_sqls[0], (
        f"DROP TABLE SQL must reference {SELFTEST_TABLE!r}"
    )
    for live_table in _LIVE_TABLES:
        assert live_table not in drop_sqls[0], (
            f"DROP TABLE SQL must not reference live table {live_table!r}"
        )


# ---------------------------------------------------------------------------
# T6: Drop failure after passing check raises AssertionError
# ---------------------------------------------------------------------------


def test_drop_failure_after_success_raises_assertion(tmp_path: Path) -> None:
    """A passing check that fails to drop the scratch table must raise AssertionError.

    The drop failure must not mask the passing check result, and the output
    record must still be written.  The output must record succeeded=False and
    drop_error when the drop fails (W5 fix).  Specifically: the Athena DROP TABLE
    succeeds but Glue get_table still returns the table (instead of
    EntityNotFoundException), so drop_selftest_table returns False.
    """
    glue = boto3.client("glue", region_name=_REGION)
    athena = boto3.client("athena", region_name=_REGION)
    cfn = boto3.client("cloudformation", region_name=_REGION)
    s3 = boto3.client("s3", region_name=_REGION)

    glue_stub = Stubber(glue)
    athena_stub = Stubber(athena)
    cfn_stub = Stubber(cfn)
    s3_stub = Stubber(s3)

    # Full success path, but instead of EntityNotFoundException after DROP,
    # get_table still returns the table → drop_selftest_table returns False.

    # 1. CFN
    cfn_stub.add_response(
        "describe_stacks", _CFN_RESPONSE, expected_params={"StackName": _STACK},
    )
    # 2. check_table_absent (Glue + S3)
    glue_stub.add_client_error(
        "get_table", service_error_code="EntityNotFoundException",
        service_message="Table not found",
        expected_params={"DatabaseName": _DATABASE, "Name": SELFTEST_TABLE},
    )
    _add_s3_absent_check(s3_stub)    # 1. CFN
    cfn_stub.add_response(
        "describe_stacks", _CFN_RESPONSE, expected_params={"StackName": _STACK},
    )
    # 3. CREATE TABLE
    create_sql = (
        f"CREATE TABLE {_DATABASE}.{SELFTEST_TABLE} "
        f"(vehicle_id STRING, signal_name STRING, sample_time TIMESTAMP) "
        f"PARTITIONED BY (day(sample_time)) "
        f"LOCATION '{_TABLE_LOCATION}' "
        f"TBLPROPERTIES ("
        f"'table_type'='ICEBERG', "
        f"'format'='parquet', "
        f"'write_data_path_enabled'='true'"
        f")"
    )
    athena_stub.add_response(
        "start_query_execution", _athena_start("qe-create"),
        expected_params={
            "QueryString": create_sql,
            "QueryExecutionContext": {"Database": _DATABASE},
            "WorkGroup": _WORKGROUP,
        },
    )
    athena_stub.add_response("get_query_execution", _athena_succeeded("qe-create"))
    # 4. INSERT (unpinned timestamps — focus of this test is drop failure)
    athena_stub.add_response("start_query_execution", _athena_start("qe-insert"))
    athena_stub.add_response("get_query_execution", _athena_succeeded("qe-insert"))
    # 4b. get_current_snapshot_id after INSERT
    _add_snapshot_read_after_insert(glue_stub, s3_stub)
    # 5. start_job_run
    glue_stub.add_response(
        "start_job_run", {"JobRunId": _RUN_ID},
        expected_params={
            "JobName": _JOB_NAME,
            "Arguments": {"--tables": SELFTEST_TABLE, "--retention-days": "2"},
        },
    )
    # 7. get_job_run SUCCEEDED
    glue_stub.add_response(
        "get_job_run",
        {"JobRun": {"JobName": _JOB_NAME, "Id": _RUN_ID, "JobRunState": "SUCCEEDED"}},
        expected_params={"JobName": _JOB_NAME, "RunId": _RUN_ID},
    )
    # 8. COUNT old rows = 0
    athena_stub.add_response("start_query_execution", _athena_start("qe-old-cnt"))
    athena_stub.add_response("get_query_execution", _athena_succeeded("qe-old-cnt"))
    athena_stub.add_response(
        "get_query_results", _athena_count("qe-old-cnt", 0),
        expected_params={"QueryExecutionId": "qe-old-cnt"},
    )
    # 9. COUNT total = 1
    athena_stub.add_response("start_query_execution", _athena_start("qe-total-cnt"))
    athena_stub.add_response("get_query_execution", _athena_succeeded("qe-total-cnt"))
    athena_stub.add_response(
        "get_query_results", _athena_count("qe-total-cnt", 1),
        expected_params={"QueryExecutionId": "qe-total-cnt"},
    )
    # 10. COUNT recent = 1
    athena_stub.add_response("start_query_execution", _athena_start("qe-recent-cnt"))
    athena_stub.add_response("get_query_execution", _athena_succeeded("qe-recent-cnt"))
    athena_stub.add_response(
        "get_query_results", _athena_count("qe-recent-cnt", 1),
        expected_params={"QueryExecutionId": "qe-recent-cnt"},
    )
    # 11. verify_snapshot
    good_meta = _make_metadata_json()
    body, length = _s3_body(good_meta)
    glue_stub.add_response(
        "get_table", _GLUE_TABLE_WITH_META,
        expected_params={"DatabaseName": _DATABASE, "Name": SELFTEST_TABLE},
    )
    s3_stub.add_response(
        "get_object",
        {"Body": body, "ContentLength": length, "ContentType": "application/json"},
        expected_params={"Bucket": _META_BUCKET, "Key": _META_KEY},
    )
    # 12. DROP TABLE (Athena succeeds)
    drop_sql = f"DROP TABLE IF EXISTS {_DATABASE}.{SELFTEST_TABLE}"
    athena_stub.add_response(
        "start_query_execution", _athena_start("qe-drop"),
        expected_params={
            "QueryString": drop_sql,
            "QueryExecutionContext": {"Database": _DATABASE},
            "WorkGroup": _WORKGROUP,
        },
    )
    athena_stub.add_response("get_query_execution", _athena_succeeded("qe-drop"))
    # 13. Glue get_table AFTER DROP → table still exists (simulates drop failure)
    glue_stub.add_response(
        "get_table", _GLUE_TABLE_RESPONSE,
        expected_params={"DatabaseName": _DATABASE, "Name": SELFTEST_TABLE},
    )

    with cfn_stub, glue_stub, athena_stub, s3_stub:
        with pytest.raises(AssertionError, match="drop_selftest_table failed"):
            run_live_check(
                _STAGE, _REGION,
                glue_client=glue, athena_client=athena,
                cfn_client=cfn, s3_client=s3,
                spec_dir=tmp_path, now=_FIXED_NOW,
            )

    # Output file must still have been written
    output_files = list(tmp_path.glob("retention-*.txt"))
    assert output_files, "Output file must be written even when drop fails"
    output = json.loads(output_files[0].read_text())
    assert "table_drop_failed" in output["assertions"], (
        "Output must record table_drop_failed when drop does not confirm absence"
    )
    # W5 fix: file must record succeeded=False and drop_error BEFORE writing.
    assert output["succeeded"] is False, (
        "Output file must record succeeded=False when drop fails (W5)"
    )
    assert "drop_error" in output, (
        "Output file must record drop_error when drop fails (W5)"
    )

    glue_stub.assert_no_pending_responses()
    athena_stub.assert_no_pending_responses()


# ---------------------------------------------------------------------------
# T7: Failed run writes output with error text
# ---------------------------------------------------------------------------


def test_failed_run_writes_output_with_error_text(tmp_path: Path) -> None:
    """A run that fails mid-way writes the output file with error text in finally."""
    glue = boto3.client("glue", region_name=_REGION)
    athena = boto3.client("athena", region_name=_REGION)
    cfn = boto3.client("cloudformation", region_name=_REGION)
    s3 = boto3.client("s3", region_name=_REGION)

    glue_stub = Stubber(glue)
    athena_stub = Stubber(athena)
    cfn_stub = Stubber(cfn)
    s3_stub = Stubber(s3)

    # Fail at the job wait step: job returns FAILED
    cfn_stub.add_response(
        "describe_stacks", _CFN_RESPONSE, expected_params={"StackName": _STACK},
    )
    # check_table_absent
    glue_stub.add_client_error(
        "get_table", service_error_code="EntityNotFoundException",
        service_message="Table not found",
        expected_params={"DatabaseName": _DATABASE, "Name": SELFTEST_TABLE},
    )
    _add_s3_absent_check(s3_stub)
    athena_stub.add_response("start_query_execution", _athena_start("qe-create"))
    athena_stub.add_response("get_query_execution", _athena_succeeded("qe-create"))
    athena_stub.add_response("start_query_execution", _athena_start("qe-insert"))
    athena_stub.add_response("get_query_execution", _athena_succeeded("qe-insert"))
    # get_current_snapshot_id after INSERT
    _add_snapshot_read_after_insert(glue_stub, s3_stub)
    glue_stub.add_response(
        "start_job_run", {"JobRunId": _RUN_ID},
        expected_params={
            "JobName": _JOB_NAME,
            "Arguments": {"--tables": SELFTEST_TABLE, "--retention-days": "2"},
        },
    )
    # Job returns FAILED state
    glue_stub.add_response(
        "get_job_run",
        {"JobRun": {"JobName": _JOB_NAME, "Id": _RUN_ID, "JobRunState": "FAILED"}},
        expected_params={"JobName": _JOB_NAME, "RunId": _RUN_ID},
    )
    # finally: DROP + confirm absent
    drop_sql = f"DROP TABLE IF EXISTS {_DATABASE}.{SELFTEST_TABLE}"
    athena_stub.add_response(
        "start_query_execution", _athena_start("qe-drop"),
        expected_params={
            "QueryString": drop_sql,
            "QueryExecutionContext": {"Database": _DATABASE},
            "WorkGroup": _WORKGROUP,
        },
    )
    athena_stub.add_response("get_query_execution", _athena_succeeded("qe-drop"))
    glue_stub.add_client_error(
        "get_table", service_error_code="EntityNotFoundException",
        service_message="Table not found",
        expected_params={"DatabaseName": _DATABASE, "Name": SELFTEST_TABLE},
    )

    with cfn_stub, glue_stub, athena_stub, s3_stub:
        with pytest.raises(AssertionError, match="FAILED"):
            run_live_check(
                _STAGE, _REGION,
                glue_client=glue, athena_client=athena,
                cfn_client=cfn, s3_client=s3,
                spec_dir=tmp_path, now=_FIXED_NOW,
            )

    output_files = list(tmp_path.glob("retention-*.txt"))
    assert output_files, "Output file must be written even when the run fails"
    output = json.loads(output_files[0].read_text())
    assert output["succeeded"] is False
    assert "error" in output, "Failed run must record error text"
    assert "FAILED" in output["error"], (
        "Error text must include the job state that caused the failure"
    )

    glue_stub.assert_no_pending_responses()
    athena_stub.assert_no_pending_responses()


# ---------------------------------------------------------------------------
# T2b: check_table_absent refuses when S3 prefix has objects (W6)
# ---------------------------------------------------------------------------


def test_check_table_absent_refuses_when_s3_has_objects() -> None:
    """check_table_absent raises RuntimeError when S3 prefix has objects (W6)."""
    glue = boto3.client("glue", region_name=_REGION)
    s3 = boto3.client("s3", region_name=_REGION)
    glue_stub = Stubber(glue)
    s3_stub = Stubber(s3)

    # Glue: table is absent
    glue_stub.add_client_error(
        "get_table", service_error_code="EntityNotFoundException",
        service_message="Table not found",
        expected_params={"DatabaseName": _DATABASE, "Name": SELFTEST_TABLE},
    )
    # S3: prefix has objects
    prefix = f"{_SELFTEST_PREFIX}/{SELFTEST_TABLE}/"
    s3_stub.add_response(
        "list_objects_v2",
        {
            "Name": _BUCKET, "Prefix": prefix, "MaxKeys": 1,
            "KeyCount": 1, "IsTruncated": False,
            "Contents": [{"Key": f"{prefix}data/something.parquet", "Size": 100}],
        },
        expected_params={"Bucket": _BUCKET, "Prefix": prefix, "MaxKeys": 1},
    )

    with glue_stub, s3_stub:
        with pytest.raises(RuntimeError, match="S3 prefix"):
            check_table_absent(glue, _DATABASE, s3_client=s3, bucket=_BUCKET)

    glue_stub.assert_no_pending_responses()
    s3_stub.assert_no_pending_responses()


# ---------------------------------------------------------------------------
# T4b: Mismatched parent-snapshot-id fails (MN2)
# ---------------------------------------------------------------------------


def test_verify_snapshot_rejects_mismatched_parent() -> None:
    """MN2: verify_snapshot fails when parent-snapshot-id doesn't match expected."""
    glue = boto3.client("glue", region_name=_REGION)
    s3 = boto3.client("s3", region_name=_REGION)
    glue_stub = Stubber(glue)
    s3_stub = Stubber(s3)

    # Metadata with parent-snapshot-id = 999, but we expect _PRE_SNAP_ID = 1000.
    bad_meta = _make_metadata_json(pre_snap_id=999, cur_snap_id=_CUR_SNAP_ID)
    body, length = _s3_body(bad_meta)
    glue_stub.add_response(
        "get_table", _GLUE_TABLE_WITH_META,
        expected_params={"DatabaseName": _DATABASE, "Name": SELFTEST_TABLE},
    )
    s3_stub.add_response(
        "get_object",
        {"Body": body, "ContentLength": length, "ContentType": "application/json"},
        expected_params={"Bucket": _META_BUCKET, "Key": _META_KEY},
    )

    with glue_stub, s3_stub:
        with pytest.raises(AssertionError, match="parent-snapshot-id"):
            verify_snapshot(glue, s3, _DATABASE, expected_parent_snapshot_id=_PRE_SNAP_ID)

    glue_stub.assert_no_pending_responses()
    s3_stub.assert_no_pending_responses()


# ---------------------------------------------------------------------------
# T4c: W4 missing cases (ML5b, ML5c, MN3)
# ---------------------------------------------------------------------------


def test_success_path_fails_when_total_one_recent_zero(tmp_path: Path) -> None:
    """ML5c: run_live_check must fail when total=1 but recent=0 (wrong row survived)."""
    glue = boto3.client("glue", region_name=_REGION)
    athena = boto3.client("athena", region_name=_REGION)
    cfn = boto3.client("cloudformation", region_name=_REGION)
    s3 = boto3.client("s3", region_name=_REGION)

    glue_stub = Stubber(glue)
    athena_stub = Stubber(athena)
    cfn_stub = Stubber(cfn)
    s3_stub = Stubber(s3)

    # total=1 but recent=0 → the surviving-row check must fire.
    _add_full_success_path(
        cfn_stub, glue_stub, athena_stub, s3_stub,
        now=_FIXED_NOW, old_cnt=0, total_cnt=1, recent_cnt=0,
    )

    with cfn_stub, glue_stub, athena_stub, s3_stub:
        with pytest.raises(AssertionError, match="selftest-recent"):
            run_live_check(
                _STAGE, _REGION,
                glue_client=glue, athena_client=athena,
                cfn_client=cfn, s3_client=s3,
                spec_dir=tmp_path, now=_FIXED_NOW,
            )


def test_success_path_fails_when_total_two(tmp_path: Path) -> None:
    """ML5b: run_live_check must fail when total=2 (exactly-one weakened to < 1 survives)."""
    glue = boto3.client("glue", region_name=_REGION)
    athena = boto3.client("athena", region_name=_REGION)
    cfn = boto3.client("cloudformation", region_name=_REGION)
    s3 = boto3.client("s3", region_name=_REGION)

    glue_stub = Stubber(glue)
    athena_stub = Stubber(athena)
    cfn_stub = Stubber(cfn)
    s3_stub = Stubber(s3)

    # total=2 → the exactly-one assertion must fire.
    _add_full_success_path(
        cfn_stub, glue_stub, athena_stub, s3_stub,
        now=_FIXED_NOW, old_cnt=0, total_cnt=2, recent_cnt=1,
    )

    with cfn_stub, glue_stub, athena_stub, s3_stub:
        with pytest.raises(AssertionError, match="1 row"):
            run_live_check(
                _STAGE, _REGION,
                glue_client=glue, athena_client=athena,
                cfn_client=cfn, s3_client=s3,
                spec_dir=tmp_path, now=_FIXED_NOW,
            )


def _make_snapshot_with_delete_file(key: str) -> dict:
    """Metadata JSON with one added-*-delete-files key set to '1' (MN3 shape)."""
    return _make_metadata_json(extra_summary_keys={key: "1"})


@pytest.mark.parametrize("delete_key", [
    "added-delete-files",
    "added-position-delete-files",
    "added-equality-delete-files",
])
def test_verify_snapshot_rejects_added_delete_files(delete_key: str) -> None:
    """MN3: verify_snapshot must fail when any added-*-delete-files key is '1'."""
    glue = boto3.client("glue", region_name=_REGION)
    s3 = boto3.client("s3", region_name=_REGION)
    glue_stub = Stubber(glue)
    s3_stub = Stubber(s3)

    bad_meta = _make_snapshot_with_delete_file(delete_key)
    body, length = _s3_body(bad_meta)
    glue_stub.add_response(
        "get_table", _GLUE_TABLE_WITH_META,
        expected_params={"DatabaseName": _DATABASE, "Name": SELFTEST_TABLE},
    )
    s3_stub.add_response(
        "get_object",
        {"Body": body, "ContentLength": length, "ContentType": "application/json"},
        expected_params={"Bucket": _META_BUCKET, "Key": _META_KEY},
    )

    with glue_stub, s3_stub:
        with pytest.raises(AssertionError, match="delete-files"):
            verify_snapshot(
                glue, s3, _DATABASE,
                expected_parent_snapshot_id=_PRE_SNAP_ID,
            )

    glue_stub.assert_no_pending_responses()
    s3_stub.assert_no_pending_responses()


# ---------------------------------------------------------------------------
# T6b: Athena DROP raising is a failed drop, not a success (MN12)
# ---------------------------------------------------------------------------


def test_drop_selftest_table_returns_false_when_athena_raises() -> None:
    """MN12: drop_selftest_table returns False when _run_athena_query raises."""
    glue = boto3.client("glue", region_name=_REGION)
    athena = boto3.client("athena", region_name=_REGION)
    glue_stub = Stubber(glue)
    athena_stub = Stubber(athena)

    # Athena start_query_execution raises (simulates DROP failure)
    athena_stub.add_client_error(
        "start_query_execution",
        service_error_code="InvalidRequestException",
        service_message="simulated DROP failure",
    )

    with glue_stub, athena_stub:
        result = drop_selftest_table(athena, glue, _DATABASE, _WORKGROUP)

    assert result is False, (
        "drop_selftest_table must return False when Athena DROP raises (MN12)"
    )
    glue_stub.assert_no_pending_responses()
    athena_stub.assert_no_pending_responses()


# ---------------------------------------------------------------------------
# T6c: Earlier failure + drop failure → original exception re-raised (MN8b)
# ---------------------------------------------------------------------------


def test_failed_run_plus_drop_failure_reraises_original_exception(
    tmp_path: Path,
) -> None:
    """MN8b: when both a run failure and a drop failure occur, re-raise the original."""
    glue = boto3.client("glue", region_name=_REGION)
    athena = boto3.client("athena", region_name=_REGION)
    cfn = boto3.client("cloudformation", region_name=_REGION)
    s3 = boto3.client("s3", region_name=_REGION)

    glue_stub = Stubber(glue)
    athena_stub = Stubber(athena)
    cfn_stub = Stubber(cfn)
    s3_stub = Stubber(s3)

    # Job returns FAILED → first exception ("FAILED").
    # Athena DROP raises → drop failure.
    # Expected: the FAILED AssertionError is re-raised (not masked by drop error).
    # Both must be recorded in the output file.

    cfn_stub.add_response("describe_stacks", _CFN_RESPONSE, expected_params={"StackName": _STACK})
    glue_stub.add_client_error(
        "get_table", service_error_code="EntityNotFoundException",
        service_message="Table not found",
        expected_params={"DatabaseName": _DATABASE, "Name": SELFTEST_TABLE},
    )
    _add_s3_absent_check(s3_stub)
    athena_stub.add_response("start_query_execution", _athena_start("qe-create"))
    athena_stub.add_response("get_query_execution", _athena_succeeded("qe-create"))
    athena_stub.add_response("start_query_execution", _athena_start("qe-insert"))
    athena_stub.add_response("get_query_execution", _athena_succeeded("qe-insert"))
    _add_snapshot_read_after_insert(glue_stub, s3_stub)
    glue_stub.add_response(
        "start_job_run", {"JobRunId": _RUN_ID},
        expected_params={"JobName": _JOB_NAME, "Arguments": {"--tables": SELFTEST_TABLE, "--retention-days": "2"}},
    )
    # Job returns FAILED
    glue_stub.add_response(
        "get_job_run",
        {"JobRun": {"JobName": _JOB_NAME, "Id": _RUN_ID, "JobRunState": "FAILED"}},
        expected_params={"JobName": _JOB_NAME, "RunId": _RUN_ID},
    )
    # finally: DROP raises (MN8b: drop failure while earlier exception exists)
    athena_stub.add_client_error(
        "start_query_execution",
        service_error_code="InvalidRequestException",
        service_message="simulated DROP failure during MN8b test",
    )

    with cfn_stub, glue_stub, athena_stub, s3_stub:
        # Must raise the ORIGINAL exception (FAILED job state), NOT the drop error.
        with pytest.raises(AssertionError, match="FAILED"):
            run_live_check(
                _STAGE, _REGION,
                glue_client=glue, athena_client=athena,
                cfn_client=cfn, s3_client=s3,
                spec_dir=tmp_path, now=_FIXED_NOW,
            )

    glue_stub.assert_no_pending_responses()
    athena_stub.assert_no_pending_responses()

    # Output file must record both: the original error and the drop failure.
    output_files = list(tmp_path.glob("retention-*.txt"))
    assert output_files, "Output file must be written even when both run and drop fail"
    output = json.loads(output_files[0].read_text())
    assert output["succeeded"] is False
    assert "error" in output, "Original run failure must be recorded in output"
    assert "FAILED" in output["error"], "Original error must reference job FAILED state"
    assert "table_drop_failed" in output["assertions"], (
        "Drop failure must also be recorded in assertions"
    )
    assert "drop_error" in output, (
        "drop_error must be recorded when drop fails (MN8b — both errors captured)"
    )


# ---------------------------------------------------------------------------
# T8: On timeout, batch_stop_job_run called before drop (W6)
# ---------------------------------------------------------------------------


def test_timeout_calls_batch_stop_job_run(tmp_path: Path) -> None:
    """W6: on wait_for_job TimeoutError, batch_stop_job_run is called before drop."""
    glue = boto3.client("glue", region_name=_REGION)
    athena = boto3.client("athena", region_name=_REGION)
    cfn = boto3.client("cloudformation", region_name=_REGION)
    s3 = boto3.client("s3", region_name=_REGION)

    glue_stub = Stubber(glue)
    athena_stub = Stubber(athena)
    cfn_stub = Stubber(cfn)
    s3_stub = Stubber(s3)

    # Sequence: same as T3 but wait_for_job is patched to raise TimeoutError;
    # batch_stop_job_run + get_job_run (STOPPED) are added to Glue stub queue.
    cfn_stub.add_response("describe_stacks", _CFN_RESPONSE, expected_params={"StackName": _STACK})
    glue_stub.add_client_error(
        "get_table", service_error_code="EntityNotFoundException",
        service_message="Table not found",
        expected_params={"DatabaseName": _DATABASE, "Name": SELFTEST_TABLE},
    )
    _add_s3_absent_check(s3_stub)
    athena_stub.add_response("start_query_execution", _athena_start("qe-create"))
    athena_stub.add_response("get_query_execution", _athena_succeeded("qe-create"))
    athena_stub.add_response("start_query_execution", _athena_start("qe-insert"))
    athena_stub.add_response("get_query_execution", _athena_succeeded("qe-insert"))
    _add_snapshot_read_after_insert(glue_stub, s3_stub)
    glue_stub.add_response(
        "start_job_run", {"JobRunId": _RUN_ID},
        expected_params={"JobName": _JOB_NAME, "Arguments": {"--tables": SELFTEST_TABLE, "--retention-days": "2"}},
    )
    # batch_stop_job_run (called by _stop_timed_out_job)
    glue_stub.add_response(
        "batch_stop_job_run",
        {"SuccessfulSubmissions": [{"JobName": _JOB_NAME, "JobRunId": _RUN_ID}], "Errors": []},
        expected_params={"JobName": _JOB_NAME, "JobRunIds": [_RUN_ID]},
    )
    # get_job_run → STOPPED (polled by _stop_timed_out_job)
    glue_stub.add_response(
        "get_job_run",
        {"JobRun": {"JobName": _JOB_NAME, "Id": _RUN_ID, "JobRunState": "STOPPED"}},
        expected_params={"JobName": _JOB_NAME, "RunId": _RUN_ID},
    )
    # finally: DROP + confirm absent
    drop_sql = f"DROP TABLE IF EXISTS {_DATABASE}.{SELFTEST_TABLE}"
    athena_stub.add_response(
        "start_query_execution", _athena_start("qe-drop"),
        expected_params={"QueryString": drop_sql, "QueryExecutionContext": {"Database": _DATABASE}, "WorkGroup": _WORKGROUP},
    )
    athena_stub.add_response("get_query_execution", _athena_succeeded("qe-drop"))
    glue_stub.add_client_error(
        "get_table", service_error_code="EntityNotFoundException",
        service_message="Table not found",
        expected_params={"DatabaseName": _DATABASE, "Name": SELFTEST_TABLE},
    )

    # Patch wait_for_job to raise TimeoutError immediately (no get_job_run call).
    with cfn_stub, glue_stub, athena_stub, s3_stub:
        with patch.object(lrc_mod, "wait_for_job", side_effect=TimeoutError("test timeout")):
            with pytest.raises(TimeoutError):
                run_live_check(
                    _STAGE, _REGION,
                    glue_client=glue, athena_client=athena,
                    cfn_client=cfn, s3_client=s3,
                    spec_dir=tmp_path, now=_FIXED_NOW,
                )

    # batch_stop_job_run stub was consumed → it was called before the drop.
    cfn_stub.assert_no_pending_responses()
    glue_stub.assert_no_pending_responses()
    athena_stub.assert_no_pending_responses()
    s3_stub.assert_no_pending_responses()


# ---------------------------------------------------------------------------
# T8b: _stop_timed_out_job calls batch_stop_job_run and polls until stopped
# ---------------------------------------------------------------------------


def test_stop_timed_out_job_calls_batch_stop_and_polls() -> None:
    """T8b: _stop_timed_out_job calls batch_stop_job_run then polls get_job_run."""
    glue = boto3.client("glue", region_name=_REGION)
    glue_stub = Stubber(glue)

    glue_stub.add_response(
        "batch_stop_job_run",
        {"SuccessfulSubmissions": [{"JobName": _JOB_NAME, "JobRunId": _RUN_ID}], "Errors": []},
        expected_params={"JobName": _JOB_NAME, "JobRunIds": [_RUN_ID]},
    )
    glue_stub.add_response(
        "get_job_run",
        {"JobRun": {"JobName": _JOB_NAME, "Id": _RUN_ID, "JobRunState": "STOPPED"}},
        expected_params={"JobName": _JOB_NAME, "RunId": _RUN_ID},
    )

    with glue_stub:
        _stop_timed_out_job(glue, _STAGE, _RUN_ID)

    glue_stub.assert_no_pending_responses()
