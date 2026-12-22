# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Glue 5.1 Spark job: daily partition-aligned retention delete for the FWE sample lake.

Deletes whole day-partitions from ``signal_samples``, ``location_samples`` and
``sample_errors`` whose partition column is strictly before the cutoff: start of
the UTC day that is ``retention_days`` days before today.  Iceberg executes a
day-aligned ``DELETE FROM`` as a metadata-only operation (removes partition entries
from manifests; no data-file rewriting).

After each ``DELETE`` the job locates the Iceberg snapshot it created by matching
``summary['spark.app.id']`` to this Spark application's ID, anchored to the snapshot
chain via ``parent_id`` reachability from the pre-delete HEAD.  It never picks "the
latest" snapshot, which the concurrent writer or Glue optimisers may have advanced.
If the snapshot is not a clean partition drop (``operation != 'delete'`` or any added
files), the job fails so the operator can investigate before it silently corrupts the
table.

The module is importable without PySpark (the import is deferred to ``main()``)
so the testable logic runs entirely in plain Python.

Glue job ``--arguments``:

.. code-block:: text

    --stage             staging | prod
    --lake-bucket       bucket name (e.g. cms-{stage}-fwe-lake-{region}-{account})
    --database          Glue database (e.g. cms_staging_fwe_lake)
    --retention-days    integer >= 1  (default: 730)
    --dry-run           true | false  (default: false)
    --metric-namespace  CloudWatch namespace
                        (default: cms/{stage}/fwe-lake/retention)
    --tables            comma-separated list of tables to process
                        (default: signal_samples,location_samples,sample_errors,active_dtc_snapshots)
                        allowed: the four live tables and selftest_retention;
                        selftest_retention may only be passed alone;
                        live tables require ``--retention-days >= 30``

CloudWatch metrics emitted (via ``PutMetricData``):

- **PartitionsDeleted** — per-table count of partitions removed (``changed-partition-count``
  from the Iceberg snapshot summary); dimension ``Stage=<stage>``, ``Table=<table_name>``.
- **RunSucceeded** — 1 on overall success, 0 on any failure; dimension ``Stage=<stage>``.
  On a dry run a ``DryRun=true`` dimension is added so the missing-data alarm (which
  filters on ``Stage`` only) does not count dry runs.

Namespace default: ``cms/{stage}/fwe-lake/retention``.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, List, Optional, Set

# ---------------------------------------------------------------------------
# Argument validation patterns
# ---------------------------------------------------------------------------

#: Glue database names: letters, digits, underscores only.
_DATABASE_RE = re.compile(r"^[A-Za-z0-9_]+$")

#: S3 bucket name: 3–63 chars, lowercase letters/digits/hyphens/dots,
#: starts and ends with a letter or digit.
_BUCKET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.\-]{1,61}[a-z0-9]$")

#: CloudWatch namespace: letters, digits, forward-slashes, hyphens, underscores, dots.
_NAMESPACE_RE = re.compile(r"^[A-Za-z0-9/\-_.]+$")

_LOG = logging.getLogger("fwe_lake.retention")

#: Iceberg catalog name.
#: Pass via ``SparkSession.builder.config("spark.sql.catalog.glue_catalog", ...)``
#: before ``getOrCreate()``; must NOT be set via ``spark.conf.set`` after the session
#: is live (``spark.sql.extensions`` and catalog configs are static — Spark raises
#: ``AnalysisException`` if you try to modify them on a running session).
ICEBERG_CATALOG = "glue_catalog"

#: Metric namespace template.  Instantiated with stage at runtime.
METRIC_NAMESPACE_TEMPLATE = "cms/{stage}/fwe-lake/retention"

#: Per-table partition column used in the retention predicate.
#: ``sample_time`` for the two sample tables; ``received_time`` for errors
#: (errors partition by the IoT arrival time, not the car's sample time).
TABLE_PARTITION_COL: dict[str, str] = {
    "signal_samples": "sample_time",
    "location_samples": "sample_time",
    "sample_errors": "received_time",
    "active_dtc_snapshots": "snapshot_time",
}

#: Selftest-only table that the live-check script uses for a schema-safe retention test.
#: May be passed via ``--tables`` only when alone (never combined with live tables).
_SELFTEST_TABLE = "selftest_retention"

#: Partition column for the selftest table (same as the two sample tables).
_SELFTEST_PARTITION_COL = "sample_time"

#: Combined partition-column map: live tables + selftest.
#: Used by ``_resolve_args`` to validate ``--tables`` and by ``run_retention`` to look up
#: the partition column for a requested table.
_ALL_ALLOWED_TABLE_PARTITION_COL: dict[str, str] = {
    **TABLE_PARTITION_COL,
    _SELFTEST_TABLE: _SELFTEST_PARTITION_COL,
}

#: Minimum ``--retention-days`` enforced when any live table is in the effective selection.
#: Applies when ``--tables`` is given with any live table AND when ``--tables`` is omitted
#: (default selection = all three live tables).  Prevents ``--retention-days 2`` alone
#: from wiping live data even without an explicit ``--tables`` argument.
_LIVE_TABLE_MIN_RETENTION_DAYS = 30


def _validate_table_selection(
    tables: Optional[List[str]],
    retention_days: int,
) -> None:
    """Validate ``tables`` names and enforce the live-table retention floor.

    Shared by ``_resolve_args`` (after CLI-specific checks such as duplicate
    detection and selftest-alone enforcement) and ``run_retention`` (before any
    CloudWatch metric is emitted).

    Parameters
    ----------
    tables:
        List of table names to process, or ``None`` for the default selection
        (all three live tables).  When not ``None``, each name must be in
        ``_ALL_ALLOWED_TABLE_PARTITION_COL``.
    retention_days:
        Number of whole days to retain.

    Raises
    ------
    ValueError
        When ``tables`` is an empty list, when ``selftest_retention`` is combined
        with other tables, when any name is unknown, or when any live table is in
        the effective selection and ``retention_days < _LIVE_TABLE_MIN_RETENTION_DAYS``.
    """
    if tables is not None:
        if len(tables) == 0:
            raise ValueError(
                "--tables must not be empty. Provide at least one table name."
            )
        if _SELFTEST_TABLE in tables and len(tables) > 1:
            raise ValueError(
                f"'{_SELFTEST_TABLE}' may only be passed alone via --tables, "
                "not combined with other tables."
            )
        unknown = sorted(set(tables) - set(_ALL_ALLOWED_TABLE_PARTITION_COL))
        if unknown:
            raise ValueError(
                f"Unknown table name(s): {unknown}. "
                f"Allowed: {sorted(_ALL_ALLOWED_TABLE_PARTITION_COL)}."
            )

    effective_live: set[str] = (
        set(TABLE_PARTITION_COL)
        if tables is None
        else set(tables) & set(TABLE_PARTITION_COL)
    )
    if effective_live and retention_days < _LIVE_TABLE_MIN_RETENTION_DAYS:
        raise ValueError(
            f"--retention-days must be >= {_LIVE_TABLE_MIN_RETENTION_DAYS} when any live "
            f"table is selected (got --retention-days {retention_days}). "
            f"Use '--tables {_SELFTEST_TABLE}' for ad-hoc tests with shorter retention."
        )


#: Spark session configs that MUST be applied through ``SparkSession.builder.config(...)``
#: before ``getOrCreate()``.  ``spark.sql.extensions`` is a static config: calling
#: ``spark.conf.set`` on it after session creation raises ``AnalysisException`` on
#: PySpark 3.5.6 (Glue 5.x).  Tests call ``_apply_required_configs`` and assert every
#: entry here is set on the builder, never on ``spark.conf``.
REQUIRED_SPARK_CONFIGS: dict[str, str] = {
    "spark.sql.session.timeZone": "UTC",
    "spark.sql.extensions": (
        "org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions"
    ),
    "spark.sql.catalog.glue_catalog": "org.apache.iceberg.spark.SparkCatalog",
    "spark.sql.catalog.glue_catalog.catalog-impl": (
        "org.apache.iceberg.aws.glue.GlueCatalog"
    ),
    "spark.sql.catalog.glue_catalog.io-impl": (
        "org.apache.iceberg.aws.s3.S3FileIO"
    ),
}


# ---------------------------------------------------------------------------
# Pure functions — testable without Spark
# ---------------------------------------------------------------------------


def cutoff_utc(retention_days: int, now: datetime) -> datetime:
    """Return the retention cutoff as start-of-day midnight UTC.

    ``retention_days`` calendar days before the start of today (UTC).
    Partitions whose day is *strictly before* this timestamp are eligible for
    deletion.

    Parameters
    ----------
    retention_days:
        Must be >= 1.  A value of 0 would compute a cutoff of today's midnight,
        deleting all data up to the current day — the guard prevents this.
    now:
        Reference time (timezone-aware; converted to UTC internally).

    Returns
    -------
    datetime
        Midnight UTC datetime, timezone-aware (UTC).

    Raises
    ------
    ValueError
        When ``retention_days < 1``.
    """
    if retention_days < 1:
        raise ValueError(
            f"retention_days must be >= 1 (got {retention_days}). "
            "A value of 0 would delete all partitions up to today."
        )
    now_utc = now.astimezone(timezone.utc)
    today_midnight = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    return today_midnight - timedelta(days=retention_days)


def build_delete_sql(
    catalog: str,
    database: str,
    table: str,
    partition_col: str,
    cutoff: datetime,
) -> str:
    """Return the partition-aligned ``DELETE FROM`` SQL statement.

    The ``cutoff`` must be midnight UTC; this is asserted defensively so a
    caller that passes a non-UTC or non-midnight value gets an immediate error
    rather than silently deleting the wrong partitions.

    Iceberg executes this as a metadata-only partition drop when the predicate
    covers whole ``day()`` partitions (``partition_col < midnight(day)`` with
    ``spark.sql.session.timeZone=UTC``).

    Parameters
    ----------
    catalog, database, table:
        Iceberg table coordinates.
    partition_col:
        Column used in the ``WHERE`` clause (``sample_time`` or ``received_time``).
    cutoff:
        Midnight UTC datetime returned by :func:`cutoff_utc`.

    Returns
    -------
    str
        A ``DELETE FROM`` statement with an ISO-8601 ``TIMESTAMP`` literal.

    Raises
    ------
    ValueError
        When ``cutoff`` is not exactly midnight UTC.
    """
    utc = cutoff.astimezone(timezone.utc)
    if (utc.hour, utc.minute, utc.second, utc.microsecond) != (0, 0, 0, 0):
        raise ValueError(
            f"cutoff must be midnight UTC, got {utc.isoformat()!r}. "
            "Pass the return value of cutoff_utc()."
        )
    ts_literal = utc.strftime("%Y-%m-%d %H:%M:%S")
    return (
        f"DELETE FROM {catalog}.{database}.{table} "
        f"WHERE {partition_col} < TIMESTAMP '{ts_literal}'"
    )


def _pre_delete_head_reachable(
    snaps_by_id: dict,
    candidate_id: int,
    pre_delete_head_id: Optional[int],
) -> bool:
    """Return True if ``pre_delete_head_id`` is reachable from ``candidate_id`` via parent chain.

    Walks ``parent_id`` links from ``candidate_id`` upward until it either finds
    ``pre_delete_head_id`` or exhausts the chain.  ``None`` is treated as the root
    sentinel (empty table before first snapshot).
    """
    seen: Set[int] = set()
    snap = snaps_by_id.get(candidate_id)
    if snap is None:
        return False
    current = snap.get("parent_id")
    # Walk up: check if we hit pre_delete_head_id
    while True:
        if current == pre_delete_head_id:
            return True
        if current is None:
            # Reached the root without finding the target
            return pre_delete_head_id is None
        if current in seen:
            return False  # cycle guard
        seen.add(current)
        parent_snap = snaps_by_id.get(current)
        if parent_snap is None:
            # current is not in our snapshot list; check if it matches
            return current == pre_delete_head_id
        current = parent_snap.get("parent_id")


def find_our_snapshot(
    snapshots: List[dict],
    pre_delete_snapshot_ids: Set[int],
    pre_delete_head_id: Optional[int],
    app_id: str,
) -> tuple:
    """Find the snapshot created by this job's DELETE operation.

    Three matching criteria (all must hold):

    1. ``summary['spark.app.id'] == app_id`` — only snapshots our Spark app wrote.
    2. ``operation != 'append'`` — writer checkpoints are excluded; a rewrite
       (``overwrite``) or ``replace`` committed by our job reaches
       ``validate_delete_snapshot`` so the operator gets "not a clean partition drop"
       rather than a confusing "no snapshot found" message.
    3. ``snapshot_id`` not in ``pre_delete_snapshot_ids`` — it is a new snapshot
       created after we issued the DELETE.
    4. ``pre_delete_head_id`` reachable by walking ``parent_id`` from the candidate —
       anchors the new snapshot to the correct position in the chain even when a
       concurrent writer or compactor committed between our HEAD read and the DELETE.
       Example: pre_delete_head=100 → writer commits 102 (parent=100) → our DELETE
       commits 101 (Iceberg retried, parent=102).  Walking from 101: 101→102→100 ✓.
       The writer's append (102) is excluded by criterion 2 (operation='append').

    Requires exactly one matching snapshot.

    Parameters
    ----------
    snapshots:
        All snapshots fetched *after* the DELETE, ordered oldest-first.
    pre_delete_snapshot_ids:
        Set of snapshot IDs that existed *before* the DELETE was issued.
    pre_delete_head_id:
        HEAD snapshot ID of the ``main`` branch read from ``.refs`` immediately
        before the DELETE.  ``None`` when the table was empty.
    app_id:
        Spark application ID (``spark.sparkContext.applicationId``).

    Returns
    -------
    tuple[dict | None, str]
        ``(snapshot, reason)`` where ``snapshot`` is None on failure.
    """
    snaps_by_id = {s["snapshot_id"]: s for s in snapshots}
    candidates = [
        snap for snap in snapshots
        if (snap.get("summary") or {}).get("spark.app.id") == app_id
        and snap.get("operation") != "append"  # exclude writer appends; rewrites reach validate_delete_snapshot
        and snap["snapshot_id"] not in pre_delete_snapshot_ids
        and _pre_delete_head_reachable(snaps_by_id, snap["snapshot_id"], pre_delete_head_id)
    ]
    if len(candidates) == 1:
        return candidates[0], "found"
    if not candidates:
        return None, (
            f"no snapshot found with spark.app.id={app_id!r}, "
            f"not in pre-delete IDs, and pre-delete head {pre_delete_head_id!r} "
            "reachable via parent chain"
        )
    return None, (
        f"found {len(candidates)} candidates with spark.app.id={app_id!r}; expected exactly 1"
    )


def validate_delete_snapshot(snapshot: dict) -> tuple:
    """Verify the snapshot is a metadata-only partition drop.

    A clean partition drop has:
    - ``operation == 'delete'``
    - ``added-data-files == 0`` (no data-file rewrites)
    - all ``added-*delete-files == 0`` (no position-delete files)

    An ``operation == 'overwrite'`` or non-zero added files indicates Iceberg
    rewrote files rather than dropping whole partitions — which means the
    predicate was not partition-aligned and the job should fail.

    Returns
    -------
    tuple[bool, str]
        ``(ok, reason)``.
    """
    op = snapshot.get("operation")
    if op != "delete":
        return False, f"expected operation='delete', got {op!r} (file rewrite instead of partition drop)"
    summary: dict = snapshot.get("summary") or {}
    added_data = summary.get("added-data-files", "0")
    if added_data not in (None, "0", 0):
        return False, (
            f"added-data-files={added_data!r}; expected 0. "
            "Iceberg rewrote data files rather than dropping the partition."
        )
    for key, val in summary.items():
        if key.startswith("added-") and "delete-files" in key:
            if val not in (None, "0", 0):
                return False, (
                    f"{key}={val!r}; expected 0. "
                    "Position-delete files were created (merge-on-read path)."
                )
    return True, "ok"


def build_run_record(
    stage: str,
    database: str,
    cutoff: datetime,
    dry_run: bool,
    table_results: List[dict],
    succeeded: bool,
) -> dict:
    """Build the structured JSON run record written to the job log.

    One line per run; callers log it with ``json.dumps(..., default=str)``.
    """
    return {
        "event": "retention_run",
        "stage": stage,
        "database": database,
        "cutoff_utc": cutoff.isoformat(),
        "dry_run": dry_run,
        "tables": table_results,
        "partitions_deleted_total": sum(
            r.get("partitions_deleted", 0) for r in table_results
        ),
        "succeeded": succeeded,
    }


# ---------------------------------------------------------------------------
# Spark helpers — thin wrappers over Iceberg metadata tables
# ---------------------------------------------------------------------------


def _get_head_snapshot_id(spark, qualified_table: str) -> Optional[int]:
    """Return the current HEAD snapshot ID of the ``main`` branch.

    Reads from the Iceberg ``.refs`` metadata table, not from ``ORDER BY committed_at``
    which could return a compaction snapshot that's logically older than the branch HEAD.
    Returns ``None`` when the table has no snapshots yet.
    """
    rows = spark.sql(
        f"SELECT snapshot_id "
        f"FROM {qualified_table}.refs "
        f"WHERE name = 'main'"
    ).collect()
    if not rows:
        return None
    return rows[0].snapshot_id


def _get_snapshot_ids(spark, qualified_table: str) -> Set[int]:
    """Return the set of all current snapshot IDs (pre-delete baseline).

    Called immediately before the DELETE so we can identify new snapshots afterward.
    """
    rows = spark.sql(
        f"SELECT snapshot_id FROM {qualified_table}.snapshots"
    ).collect()
    return {row.snapshot_id for row in rows}


def _fetch_snapshots(spark, qualified_table: str) -> List[dict]:
    """Fetch all snapshots from the Iceberg metadata table (oldest first).

    Returns plain Python dicts so ``find_our_snapshot`` and
    ``validate_delete_snapshot`` operate without Spark.
    """
    rows = spark.sql(
        f"SELECT snapshot_id, parent_id, operation, summary "
        f"FROM {qualified_table}.snapshots "
        f"ORDER BY committed_at ASC"
    ).collect()
    result = []
    for row in rows:
        result.append(
            {
                "snapshot_id": row.snapshot_id,
                "parent_id": row.parent_id,
                "operation": row.operation,
                "summary": dict(row.summary) if row.summary is not None else {},
            }
        )
    return result


def _count_partitions_below_cutoff(
    spark, qualified_table: str, partition_col: str, cutoff: datetime
) -> int:
    """Count partitions below the cutoff using the ``.partitions`` metadata table.

    For a ``days(partition_col)`` table this avoids a full data scan.
    Iceberg names the partition struct field ``{partition_col}_day`` for the
    ``days()`` transform (verified against Iceberg 1.10.0 / PySpark 3.5.6).
    Returns 0 when no partitions or when the query returns no rows.
    """
    cutoff_date = cutoff.strftime("%Y-%m-%d")
    # Partition struct field name for days() transform: append _day
    partition_field = f"{partition_col}_day"
    rows = spark.sql(
        f"SELECT count(1) AS cnt "
        f"FROM {qualified_table}.partitions "
        f"WHERE partition.{partition_field} < DATE '{cutoff_date}'"
    ).collect()
    if not rows:
        return 0
    return int(rows[0].cnt)


# ---------------------------------------------------------------------------
# Per-table retention (uses Spark; testable via mock injection)
# ---------------------------------------------------------------------------


def process_table(
    spark,
    catalog: str,
    database: str,
    table_name: str,
    partition_col: str,
    cutoff: datetime,
    app_id: str,
    dry_run: bool,
) -> dict:
    """Delete expired partitions from one table and verify the resulting snapshot.

    Statement sequence (non-dry-run):
    1. ``.refs WHERE name='main'`` — read pre-delete HEAD.
    2. ``.snapshots`` (no ORDER BY) — read pre-delete snapshot IDs.
    3. ``.partitions`` count — skip DELETE when zero (avoids empty snapshots).
    4. ``DELETE FROM`` — the partition-aligned delete.
    5. ``.snapshots ORDER BY committed_at ASC`` — fetch all snapshots to verify.

    Returns a result dict with keys:
    ``table``, ``partition_col``, ``dry_run``, ``sql``,
    ``partitions_deleted``, ``deleted_data_files``, ``deleted_records``,
    ``snapshot_id``, ``ok``, ``reason``.
    """
    qualified = f"{catalog}.{database}.{table_name}"
    sql = build_delete_sql(catalog, database, table_name, partition_col, cutoff)

    result: dict[str, Any] = {
        "table": table_name,
        "partition_col": partition_col,
        "dry_run": dry_run,
        "sql": sql,
        "partitions_deleted": 0,
        "deleted_data_files": 0,
        "deleted_records": 0,
        "snapshot_id": None,
        "ok": True,
        "reason": "ok",
    }

    if dry_run:
        # Count partitions for dry-run reporting (read-only; no DELETE issued).
        part_count = _count_partitions_below_cutoff(spark, qualified, partition_col, cutoff)
        result["partitions_deleted"] = part_count
        _LOG.info("DRY RUN — would execute: %s (would affect ~%d partitions)", sql, part_count)
        return result

    # 1. Capture pre-delete HEAD from .refs (not "latest committed_at" — see docstring).
    pre_delete_head_id = _get_head_snapshot_id(spark, qualified)
    _LOG.info("Table %s: pre-delete HEAD snapshot_id=%s", table_name, pre_delete_head_id)

    # 2. Record all pre-delete snapshot IDs to identify new ones after DELETE.
    pre_delete_ids = _get_snapshot_ids(spark, qualified)

    # 3. Count partitions below cutoff; skip DELETE when there are none to avoid
    #    committing empty snapshots (Warning 1 fix).
    part_count = _count_partitions_below_cutoff(spark, qualified, partition_col, cutoff)
    if part_count == 0:
        _LOG.info(
            "Table %s: 0 partitions below cutoff %s — skipping DELETE",
            table_name, cutoff.isoformat(),
        )
        result["reason"] = "no_partitions_to_delete"
        return result

    # 4. Execute the partition-aligned DELETE.
    _LOG.info("Table %s: %d partition(s) below cutoff; executing: %s", table_name, part_count, sql)
    spark.sql(sql)

    # 5. Verify our snapshot — never rely on "the latest".
    snapshots = _fetch_snapshots(spark, qualified)
    snapshot, find_reason = find_our_snapshot(snapshots, pre_delete_ids, pre_delete_head_id, app_id)
    if snapshot is None:
        result["ok"] = False
        result["reason"] = f"snapshot verification failed: {find_reason}"
        _LOG.error("Table %s: %s", table_name, result["reason"])
        return result

    ok, val_reason = validate_delete_snapshot(snapshot)
    if not ok:
        result["ok"] = False
        result["reason"] = f"snapshot is not a clean partition drop: {val_reason}"
        result["snapshot_id"] = snapshot["snapshot_id"]  # record for operator diagnosis
        result["partitions_deleted"] = part_count  # pre-delete count; actual change unknown
        _LOG.error("Table %s: %s (snapshot_id=%s, pre_delete_partitions=%d)",
                   table_name, result["reason"], snapshot["snapshot_id"], part_count)
        return result

    summary = snapshot.get("summary") or {}
    # ``changed-partition-count`` is set by Iceberg for partition-filter deletes
    # (SnapshotSummary trusts partition metrics on row-filter deletes).
    # Cross-check with the pre-delete count we measured.
    partitions_deleted = int(summary.get("changed-partition-count", str(part_count)) or str(part_count))
    if partitions_deleted != part_count:
        _LOG.warning(
            "Table %s: changed-partition-count=%d differs from pre-delete count=%d; "
            "using changed-partition-count",
            table_name, partitions_deleted, part_count,
        )
    deleted_data_files = int(summary.get("deleted-data-files", "0") or "0")
    deleted_records = int(summary.get("deleted-records", "0") or "0")

    result["partitions_deleted"] = partitions_deleted
    result["deleted_data_files"] = deleted_data_files
    result["deleted_records"] = deleted_records
    result["snapshot_id"] = snapshot["snapshot_id"]
    _LOG.info(
        "Table %s: removed %d partition(s) (%d data file(s), %d record(s)), snapshot_id=%s",
        table_name,
        partitions_deleted,
        deleted_data_files,
        deleted_records,
        snapshot["snapshot_id"],
    )
    return result


# ---------------------------------------------------------------------------
# Main retention logic (Spark + CloudWatch injected)
# ---------------------------------------------------------------------------


def run_retention(
    spark,
    cw_client,
    *,
    stage: str,
    lake_bucket: str,
    database: str,
    retention_days: int,
    dry_run: bool = False,
    now: Optional[datetime] = None,
    metric_namespace: Optional[str] = None,
    tables: Optional[List[str]] = None,
) -> dict:
    """Run daily retention across the selected FWE lake tables.

    Parameters
    ----------
    spark:
        Injected Spark session (or mock in tests).
    cw_client:
        Injected boto3 CloudWatch client (or mock in tests).
    stage:
        Deployment stage — ``staging`` or ``prod``.
    lake_bucket:
        Warehouse bucket name (used for log context; catalog already configured).
    database:
        Glue database (e.g. ``cms_staging_fwe_lake``).
    retention_days:
        Number of whole days to retain.  Must be >= 1.
    dry_run:
        When ``True``, log the SQL but do not execute.
    now:
        Reference UTC time (defaults to ``datetime.now(timezone.utc)``).
    metric_namespace:
        CloudWatch namespace (defaults to ``cms/{stage}/fwe-lake/retention``).
    tables:
        List of table names to process.  ``None`` (default) means the three live
        tables (``signal_samples``, ``location_samples``, ``sample_errors``) —
        the same behaviour as before this parameter was introduced.  Pass a list
        to restrict processing to a subset; names must be in
        ``_ALL_ALLOWED_TABLE_PARTITION_COL``.

    Returns
    -------
    dict
        Run record (also written as a structured log line).
    """
    if now is None:
        now = datetime.now(timezone.utc)
    if metric_namespace is None:
        metric_namespace = METRIC_NAMESPACE_TEMPLATE.format(stage=stage)

    try:
        # Validate names and enforce the live-table floor.  Covers the None
        # (default) path where all three live tables are selected.
        # Shared with _resolve_args so direct callers of run_retention get the
        # same guard.  Inside the try so a floor violation emits RunSucceeded=0
        # and the missing-data alarm fires.
        _validate_table_selection(tables, retention_days)

        # Select which tables to process.
        # ``None`` → backward-compatible default: the three live tables.
        # An explicit list restricts to those tables (e.g. selftest_retention).
        effective_table_map: dict[str, str] = (
            TABLE_PARTITION_COL
            if tables is None
            else {t: _ALL_ALLOWED_TABLE_PARTITION_COL[t] for t in tables}
        )

        cutoff = cutoff_utc(retention_days, now)
    except ValueError as exc:
        # Emit RunSucceeded=0 so the missing-data alarm fires immediately.
        _emit_metric(
            cw_client,
            namespace=metric_namespace,
            metric_name="RunSucceeded",
            value=0.0,
            dimensions=[{"Name": "Stage", "Value": stage}],
        )
        raise

    app_id: str = spark.sparkContext.applicationId

    _LOG.info(
        "FWE lake retention: stage=%s database=%s retention_days=%d "
        "cutoff=%s dry_run=%s lake_bucket=%s",
        stage, database, retention_days, cutoff.isoformat(), dry_run, lake_bucket,
    )

    table_results: List[dict] = []
    overall_ok = True

    for table_name, partition_col in effective_table_map.items():
        try:
            result = process_table(
                spark,
                ICEBERG_CATALOG,
                database,
                table_name,
                partition_col,
                cutoff,
                app_id,
                dry_run,
            )
        except Exception as exc:  # noqa: BLE001
            _LOG.exception("Table %s: unexpected error", table_name)
            result = {
                "table": table_name,
                "partition_col": partition_col,
                "dry_run": dry_run,
                "sql": None,
                "partitions_deleted": 0,
                "deleted_data_files": 0,
                "deleted_records": 0,
                "snapshot_id": None,
                "ok": False,
                "reason": f"unexpected error: {exc}",
            }

        table_results.append(result)
        if not result["ok"]:
            overall_ok = False

        # Emit per-table PartitionsDeleted metric (skip on dry-run).
        if not dry_run:
            _emit_metric(
                cw_client,
                namespace=metric_namespace,
                metric_name="PartitionsDeleted",
                value=float(result["partitions_deleted"]),
                dimensions=[
                    {"Name": "Stage", "Value": stage},
                    {"Name": "Table", "Value": table_name},
                ],
            )

    # Emit overall RunSucceeded metric.
    # Dry runs emit with a DryRun=true dimension so the missing-data alarm
    # (which filters on Stage= dimension only) does not count them as a real run.
    # Subset runs (tables is not None) emit a Tables=<comma list> dimension so they
    # are also excluded from the missing-data alarm's Stage-only series; only a full
    # default run (tables=None, no DryRun) contributes to that series.
    run_succeeded_dimensions: List[dict] = [{"Name": "Stage", "Value": stage}]
    if tables is not None:
        run_succeeded_dimensions.append(
            {"Name": "Tables", "Value": ",".join(tables)}
        )
    if dry_run:
        run_succeeded_dimensions.append({"Name": "DryRun", "Value": "true"})

    _emit_metric(
        cw_client,
        namespace=metric_namespace,
        metric_name="RunSucceeded",
        value=1.0 if overall_ok else 0.0,
        dimensions=run_succeeded_dimensions,
    )

    run_record = build_run_record(
        stage, database, cutoff, dry_run, table_results, overall_ok,
    )
    _LOG.info("RETENTION_RUN_RECORD %s", json.dumps(run_record, default=str))
    return run_record


def _emit_metric(
    cw_client,
    *,
    namespace: str,
    metric_name: str,
    value: float,
    dimensions: List[dict],
) -> None:
    """Emit one CloudWatch ``PutMetricData`` data point."""
    cw_client.put_metric_data(
        Namespace=namespace,
        MetricData=[
            {
                "MetricName": metric_name,
                "Dimensions": dimensions,
                "Value": value,
                "Unit": "Count",
            }
        ],
    )


# ---------------------------------------------------------------------------
# Spark builder configuration (testable)
# ---------------------------------------------------------------------------


def _apply_required_configs(builder, lake_bucket: str):
    """Apply all required Spark / Iceberg configs to a ``SparkSession.builder``.

    Every entry in ``REQUIRED_SPARK_CONFIGS`` is applied via ``.config()`` on the
    builder before ``.getOrCreate()`` is called.  This is the only correct way to set
    static configs like ``spark.sql.extensions`` — calling ``spark.conf.set()`` on an
    already-created session raises ``AnalysisException: Cannot modify the value of a
    static config`` on PySpark 3.5.6 (Glue 5.x).

    See ADP ``platform-foundation/source/optional/cms_ingest/glue_merge_job.py:2285-2308``
    for the reference pattern.

    Returns the builder (chained) so the caller can call ``.getOrCreate()``.
    """
    for key, val in REQUIRED_SPARK_CONFIGS.items():
        builder = builder.config(key, val)
    builder = builder.config(
        "spark.sql.catalog.glue_catalog.warehouse",
        f"s3://{lake_bucket}/",
    )
    return builder


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------


def _resolve_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """Parse Glue job ``--arguments``.  ``parse_known_args`` ignores Glue injected args.

    Validates format of ``--database`` (letters/digits/underscores),
    ``--lake-bucket`` (S3 bucket-name shape), and ``--metric-namespace``
    (CloudWatch namespace chars) so a mis-aimed or mistyped invocation is
    rejected before Spark runs.  ``--dry-run`` accepts only ``true`` or
    ``false``; any other value is an argparse error (Group 2 security review
    Cycle 1 Suggestion: tighten to choices, not free-string lowercasing).
    """
    parser = argparse.ArgumentParser(prog="retention_job")
    parser.add_argument(
        "--stage", required=True,
        help=(
            "Deployment stage — any lower-case identifier matching ^[a-z][a-z0-9-]*$ "
            "(e.g. staging, prod, dev).  Validated below after parse_known_args."
        ),
    )
    parser.add_argument(
        "--lake-bucket",
        required=True,
        help="Warehouse bucket name (e.g. cms-{stage}-fwe-lake-{region}-{account}).",
    )
    parser.add_argument(
        "--database",
        required=True,
        help="Glue database (e.g. cms_staging_fwe_lake).",
    )
    parser.add_argument(
        "--retention-days",
        dest="retention_days",
        type=int,
        default=730,
        help="Days of data to retain; must be >= 1 (default: 730).",
    )
    parser.add_argument(
        "--dry-run",
        dest="dry_run",
        default="false",
        choices=("true", "false"),
        help=(
            "Set to 'true' to log the SQL without executing (default: false). "
            "Accepts only 'true' or 'false' — a typo like 'treu' is an argparse "
            "error rather than silently running real DELETEs."
        ),
    )
    parser.add_argument(
        "--metric-namespace",
        dest="metric_namespace",
        default=None,
        help=(
            "CloudWatch namespace for metrics "
            "(default: cms/{stage}/fwe-lake/retention)."
        ),
    )
    parser.add_argument(
        "--tables",
        dest="tables",
        default=None,
        help=(
            "Comma-separated list of tables to process "
            "(allowed: "
            + ", ".join(sorted(TABLE_PARTITION_COL))
            + ", selftest_retention; "
            "default when omitted: all "
            + str(len(TABLE_PARTITION_COL))
            + " live tables). "
            "selftest_retention may only be passed alone. "
            "Live tables require --retention-days >= 30."
        ),
    )
    args, _unknown = parser.parse_known_args(argv)

    # --- Format validation (defence-in-depth: cheap check before Spark starts) ---
    if not _DATABASE_RE.match(args.database):
        raise ValueError(
            f"--database must match ^[A-Za-z0-9_]+$ (got {args.database!r}). "
            "Only letters, digits and underscores are accepted as Glue database names."
        )
    if not _BUCKET_NAME_RE.match(args.lake_bucket):
        raise ValueError(
            f"--lake-bucket is not a valid S3 bucket name (got {args.lake_bucket!r}). "
            "Expected 3-63 lowercase letters/digits/hyphens/dots, "
            "starting and ending with a letter or digit."
        )
    # Warning 5 fix (review-g3-cycle1.md): accept any lower-case stage name matching
    # ^[a-z][a-z0-9-]*$ so that 'dev' (DEPLOYMENT_STAGE default) is not rejected.
    # The CDK construct passes the stage string; restricting to 'staging'/'prod' only
    # broke the default deployment where DEPLOYMENT_STAGE=dev.
    _STAGE_RE = re.compile(r"^[a-z][a-z0-9-]*$")
    if not _STAGE_RE.match(args.stage):
        raise ValueError(
            f"--stage must match ^[a-z][a-z0-9-]*$ (got {args.stage!r}). "
            "Only lower-case letters, digits and hyphens are accepted."
        )
    if args.metric_namespace is not None and not _NAMESPACE_RE.match(args.metric_namespace):
        raise ValueError(
            f"--metric-namespace must match ^[A-Za-z0-9/\\-_.]+$ "
            f"(got {args.metric_namespace!r})."
        )

    # choices=("true","false") already guarantees args.dry_run ∈ {"true","false"}
    args.dry_run = args.dry_run == "true"

    # --tables validation: parse, deduplicate-check, name-check, selftest-alone
    # Floor check is handled by _validate_table_selection (below) which also
    # covers the None path (default = all three live tables).
    if args.tables is not None:
        raw_tables_arg = args.tables
        table_names = [t.strip() for t in raw_tables_arg.split(",")]
        if not table_names or any(t == "" for t in table_names):
            raise ValueError(
                f"--tables must not be empty (got {raw_tables_arg!r}). "
                "Provide at least one table name."
            )
        if len(table_names) != len(set(table_names)):
            raise ValueError(
                f"--tables contains duplicate table names (got {raw_tables_arg!r}). "
                "Each table name must appear at most once."
            )
        unknown = sorted(set(table_names) - set(_ALL_ALLOWED_TABLE_PARTITION_COL))
        if unknown:
            raise ValueError(
                f"--tables contains unknown table name(s): {unknown}. "
                f"Allowed: {sorted(_ALL_ALLOWED_TABLE_PARTITION_COL)}."
            )
        if _SELFTEST_TABLE in table_names and len(table_names) > 1:
            raise ValueError(
                f"'{_SELFTEST_TABLE}' may only be passed alone via --tables, "
                f"not combined with live tables (got {raw_tables_arg!r})."
            )
        args.tables = table_names
    # else: args.tables stays None → run_retention defaults to the three live tables

    # Floor: applies to the effective selection — including the None (default) path where
    # all three live tables are selected.  Covers both an explicit low --retention-days
    # and a mistyped --table-names (dropped by parse_known_args, tables stays None).
    _validate_table_selection(args.tables, args.retention_days)

    return args


# ---------------------------------------------------------------------------
# Glue-safe exit (Warning 2 fix — mirrors ADP glue_merge_job.py:2139-2149)
# ---------------------------------------------------------------------------


def exit_for_glue(code: int) -> None:
    """End the Glue run with ``code``, raising ``SystemExit`` only when it is non-zero.

    Glue 4.0's ``runscript.py`` reports any ``SystemExit`` as a failed run,
    including ``SystemExit(0)``: the first live ADP run that merged all three
    tables (``jr_a6b4a7fe…``, 2026-10-05) ended FAILED with "SystemExit: 0".
    Glue 5.1 may behave the same; following ADP's pattern is safer.
    A clean run must return normally so Glue marks it SUCCEEDED.
    """
    if code:
        sys.exit(code)


# ---------------------------------------------------------------------------
# Entry point (pragma: no cover — PySpark not available off Glue)
# ---------------------------------------------------------------------------


def main(argv: Optional[List[str]] = None) -> int:  # pragma: no cover
    """Glue job entry point.

    PySpark is imported inside this function so the rest of the module
    is exercisable from offline unit tests.
    """
    logging.basicConfig(
        level="INFO",
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    args = _resolve_args(argv)

    # Deferred imports: not available outside the Glue 5.1 runtime.
    from pyspark.sql import SparkSession  # type: ignore[import-not-found]
    import boto3  # type: ignore[import-not-found]

    # All static Iceberg / Spark configs MUST go through .config() on the builder
    # before .getOrCreate().  Calling spark.conf.set() after session creation
    # raises AnalysisException for static configs (e.g. spark.sql.extensions).
    spark = _apply_required_configs(
        SparkSession.builder.appName(f"cms-{args.stage}-fwe-lake-retention"),
        args.lake_bucket,
    ).getOrCreate()

    cw_client = boto3.client("cloudwatch")

    metric_namespace = args.metric_namespace or METRIC_NAMESPACE_TEMPLATE.format(
        stage=args.stage
    )

    try:
        run_record = run_retention(
            spark,
            cw_client,
            stage=args.stage,
            lake_bucket=args.lake_bucket,
            database=args.database,
            retention_days=args.retention_days,
            dry_run=args.dry_run,
            metric_namespace=metric_namespace,
            tables=args.tables,  # None when --tables omitted → default three live tables
        )
    except ValueError as exc:
        _LOG.error("Configuration error: %s", exc)
        spark.stop()
        return 2

    spark.stop()
    return 0 if run_record.get("succeeded") else 1


if __name__ == "__main__":
    exit_for_glue(main())
