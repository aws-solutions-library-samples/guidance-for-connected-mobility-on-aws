# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Offline real-Spark integration test for retention_job.py.

Runs with PySpark 3.5.6 and ``iceberg-spark-runtime-3.5_2.12-1.10.0.jar``.
Skipped automatically when PySpark is unavailable or the jar is missing.

Run with:
    PYSPARK_PYTHON=~/automotive-data-platform-on-aws/platform-foundation/.venv/bin/python \\
    PYTHONPATH=$PWD \\
    ~/automotive-data-platform-on-aws/platform-foundation/.venv/bin/python \\
        -m pytest services/fwe_lake/retention/tests/test_retention_job_spark.py -v

Jar location: /tmp/fwe2b-jars/iceberg-spark-runtime-3.5_2.12-1.10.0.jar

The session is built exactly as ``main()`` does:
  ``_apply_required_configs(builder, bucket).getOrCreate()``
with only three offline overrides on top (catalog-impl → HadoopCatalog,
io-impl → HadoopFileIO, warehouse → tempdir).  The catalog name stays
``glue_catalog`` so that all five test cases exercise the real job code
(``run_retention`` / ``process_table``) without modification.

Cases tested:
1. Old partition (3 days ago) is deleted; recent partition (1 day ago) survives;
   ``partitions_deleted == 1`` per table (all three tables).
2. The snapshot the job produced has ``operation=delete``, correct ``spark.app.id``
   and ``parent_id`` lineage (via run_retention's internal verification).
3. A writer INSERT committed between the HEAD read and the DELETE is tolerated
   (Critical 2): injected via a proxy whose ``sql()`` fires an INSERT before each
   ``DELETE FROM``.  ``remaining == 2`` per table.
4. A second run with no expired partitions commits no new snapshot (Warning 1 /
   R9 catch: skip-at-0 must be in ``process_table``).
5. A ``DROP PARTITION FIELD`` followed by a file spanning the cutoff causes the job
   to report ``ok=False`` with "not a clean partition drop" and a non-None
   ``snapshot_id`` (Warning 1 cycle-2 / R1 implicit catch).

Mutations caught by this suite:
  R1 (DELETE never issues): case 1 — old rows not removed → ``remaining > 1``.
  R9 (skip-at-0 removed):  case 4 — Iceberg commits a snapshot for the no-op
                            DELETE → ``snaps_after > snaps_before``.
"""

from __future__ import annotations

import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# ---------------------------------------------------------------------------
# Skip guard: PySpark + Iceberg jar must be present
# ---------------------------------------------------------------------------

JAR_PATH = "/tmp/fwe2b-jars/iceberg-spark-runtime-3.5_2.12-1.10.0.jar"

_PYSPARK_AVAILABLE = False
try:
    import pyspark  # noqa: F401
    _PYSPARK_AVAILABLE = True
except ImportError:
    pass

_JAR_AVAILABLE = Path(JAR_PATH).exists()

pytestmark = pytest.mark.skipif(
    not (_PYSPARK_AVAILABLE and _JAR_AVAILABLE),
    reason=(
        "Real-Spark test skipped: "
        + ("PySpark not available. " if not _PYSPARK_AVAILABLE else "")
        + (f"Jar missing: {JAR_PATH}" if not _JAR_AVAILABLE else "")
    ),
)

# ---------------------------------------------------------------------------
# Workspace root on sys.path so we can import retention_job
# ---------------------------------------------------------------------------

_ws_root = str(Path(__file__).parents[4])  # cms-wt-fwe-samples/
if _ws_root not in sys.path:
    sys.path.insert(0, _ws_root)

import services.fwe_lake.retention.retention_job as rj  # noqa: E402

ICEBERG_CATALOG = rj.ICEBERG_CATALOG  # "glue_catalog"


# ---------------------------------------------------------------------------
# Spark session fixture — built as main() does
# ---------------------------------------------------------------------------


def _make_retention_session(warehouse: str):
    """Build a SparkSession through ``_apply_required_configs`` (as ``main()`` does),
    then override only catalog-impl, io-impl and warehouse for offline use.

    The catalog name stays ``glue_catalog`` so the production code runs unmodified.
    """
    from pyspark.sql import SparkSession  # noqa: PLC0415

    builder = rj._apply_required_configs(
        SparkSession.builder.master("local[1]")
        .appName("fwe-lake-retention-test")
        .config("spark.jars", JAR_PATH)
        .config("spark.ui.enabled", "false")
        .config("spark.sql.shuffle.partitions", "1"),
        "unused-bucket",
    )
    return (
        builder
        .config(f"spark.sql.catalog.{ICEBERG_CATALOG}.catalog-impl",
                "org.apache.iceberg.hadoop.HadoopCatalog")
        .config(f"spark.sql.catalog.{ICEBERG_CATALOG}.io-impl",
                "org.apache.iceberg.hadoop.HadoopFileIO")
        .config(f"spark.sql.catalog.{ICEBERG_CATALOG}.warehouse", warehouse)
        .getOrCreate()
    )


@pytest.fixture(scope="module")
def spark_session():
    """Module-scoped Spark session in a temporary warehouse directory."""
    with tempfile.TemporaryDirectory(prefix="fwe-retention-test-") as tmpdir:
        spark = _make_retention_session(tmpdir)
        spark.sparkContext.setLogLevel("WARN")
        yield spark, tmpdir
        spark.stop()


# ---------------------------------------------------------------------------
# Table setup helpers
# ---------------------------------------------------------------------------


def _setup_tables(spark, database: str) -> None:
    """Create all three FWE lake tables in ``database``, dropping existing ones.

    Each table is given both time columns (``sample_time`` and ``received_time``)
    so the same schema works for every entry in ``TABLE_PARTITION_COL``.
    """
    spark.sql(f"CREATE NAMESPACE IF NOT EXISTS {ICEBERG_CATALOG}.{database}")
    for table, col in rj.TABLE_PARTITION_COL.items():
        spark.sql(f"DROP TABLE IF EXISTS {ICEBERG_CATALOG}.{database}.{table}")
        spark.sql(f"""
            CREATE TABLE {ICEBERG_CATALOG}.{database}.{table} (
                v STRING,
                sample_time TIMESTAMP,
                received_time TIMESTAMP
            )
            USING iceberg
            PARTITIONED BY (days({col}))
        """)


def _insert(spark, database: str, table: str, rows) -> None:
    """Insert a list of (v, sample_time_iso, received_time_iso) tuples."""
    if not rows:
        return
    value_strs = []
    for v, st_iso, rt_iso in rows:
        def _fmt(iso):
            ts = datetime.fromisoformat(iso)
            if ts.tzinfo is not None:
                ts = ts.astimezone(timezone.utc).replace(tzinfo=None)
            return ts.strftime("%Y-%m-%d %H:%M:%S")
        value_strs.append(
            f"('{v}', TIMESTAMP '{_fmt(st_iso)}', TIMESTAMP '{_fmt(rt_iso)}')"
        )
    vals = ", ".join(value_strs)
    spark.sql(f"INSERT INTO {ICEBERG_CATALOG}.{database}.{table} VALUES {vals}")


def _populate_tables(spark, database: str, now: datetime, days_old_expired: int = 3,
                     days_old_recent: int = 1) -> None:
    """Insert expired and recent rows into all three tables.

    Both rows use the same timestamp for ``sample_time`` and ``received_time``
    so both partition columns are populated correctly.
    """
    exp = (now - timedelta(days=days_old_expired)).replace(
        hour=10, minute=0, second=0, microsecond=0
    ).isoformat()
    rec = (now - timedelta(days=days_old_recent)).replace(
        hour=10, minute=0, second=0, microsecond=0
    ).isoformat()
    for table in rj.TABLE_PARTITION_COL:
        _insert(spark, database, table, [
            ("x", exp, exp),
            ("x", rec, rec),
        ])


def _row_count(spark, database: str, table: str) -> int:
    return spark.sql(
        f"SELECT count(1) AS cnt FROM {ICEBERG_CATALOG}.{database}.{table}"
    ).collect()[0].cnt


def _snapshot_count(spark, database: str, table: str) -> int:
    return spark.sql(
        f"SELECT count(1) AS cnt FROM {ICEBERG_CATALOG}.{database}.{table}.snapshots"
    ).collect()[0].cnt


def _mock_cw():
    return MagicMock()


# ---------------------------------------------------------------------------
# Proxy for concurrent-writer simulation (case 3)
# ---------------------------------------------------------------------------


class WriterBeforeDelete:
    """Proxy Spark session that injects a writer INSERT before each DELETE FROM.

    When the job calls ``spark.sql("DELETE FROM …")``, the proxy:
    1. Inserts one row with today's timestamp into the same table (simulating a
       writer checkpoint landing between the job's HEAD-read and DELETE).
    2. Forwards the DELETE to the real session.

    This exercises the parent-chain reachability walk (Critical 2 fix).
    """

    def __init__(self, spark, now: datetime):
        self._spark = spark
        # Today's timestamp in Spark-compatible format (not in any expired partition)
        self._today = now.replace(hour=12, minute=0, second=0, microsecond=0,
                                   tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")

    def __getattr__(self, name):
        return getattr(self._spark, name)

    def sql(self, q: str):
        if q.strip().startswith("DELETE FROM"):
            # table = "glue_catalog.<db>.<table>"
            table = q.strip().split()[2]
            self._spark.sql(
                f"INSERT INTO {table} VALUES "
                f"('w', TIMESTAMP '{self._today}', TIMESTAMP '{self._today}')"
            )
        return self._spark.sql(q)


# ---------------------------------------------------------------------------
# Real-Spark test cases
# ---------------------------------------------------------------------------


class TestRetentionJobRealSpark:
    """Integration tests that call ``run_retention`` against a real Iceberg table."""

    def test_case1_deletes_old_partition_keeps_recent_partitions_deleted_one(
        self, spark_session
    ):
        """Case 1 / R1 catch: rows 32 days old are deleted; 1-day-old rows survive.
        ``partitions_deleted == 1`` per table.

        R1 catch: if ``process_table`` never issues the DELETE, old rows remain and
        ``remaining > 1`` fails the assertion.
        """
        spark, _ = spark_session
        db = "case1"
        now = datetime.now(timezone.utc)
        _setup_tables(spark, db)
        _populate_tables(spark, db, now, days_old_expired=32, days_old_recent=1)

        record = rj.run_retention(
            spark, _mock_cw(),
            stage="staging",
            lake_bucket="unused",
            database=db,
            retention_days=30,
            now=now,
        )

        assert record["succeeded"] is True, f"run_retention failed: {record}"

        for table_result in record["tables"]:
            table = table_result["table"]
            assert table_result["ok"] is True, (
                f"Table {table}: {table_result['reason']}"
            )
            assert table_result["partitions_deleted"] == 1, (
                f"Table {table}: expected partitions_deleted=1, "
                f"got {table_result['partitions_deleted']}."
            )
            remaining = _row_count(spark, db, table)
            assert remaining == 1, (
                f"Table {table}: expected 1 row (recent) after retention; got {remaining}. "
                "R1 catch: DELETE never issued → old rows not removed."
            )

    def test_case2_snapshot_is_clean_delete(self, spark_session):
        """Case 2: our snapshot has ``operation=delete``, correct ``spark.app.id``
        and ``parent_id`` lineage (verified by run_retention's internal snapshot check).

        This case passes implicitly when case 1 returns ``ok=True`` for all tables,
        but we additionally inspect the Iceberg snapshot metadata directly.
        """
        spark, _ = spark_session
        db = "case2"
        now = datetime.now(timezone.utc)
        _setup_tables(spark, db)
        # Only signal_samples needed for the metadata check
        exp = (now - timedelta(days=32)).replace(hour=10, minute=0, second=0, microsecond=0)
        rec = (now - timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
        _insert(spark, db, "signal_samples", [
            ("v", exp.isoformat(), exp.isoformat()),
            ("v", rec.isoformat(), rec.isoformat()),
        ])
        # Other tables: insert only recent rows so they hit skip-at-0
        for table in ("location_samples", "sample_errors"):
            _insert(spark, db, table, [("v", rec.isoformat(), rec.isoformat())])

        record = rj.run_retention(
            spark, _mock_cw(),
            stage="staging",
            lake_bucket="unused",
            database=db,
            retention_days=30,
            now=now,
        )

        # signal_samples should have produced a delete snapshot
        tbl_res = next(r for r in record["tables"] if r["table"] == "signal_samples")
        assert tbl_res["ok"] is True
        snap_id = tbl_res["snapshot_id"]
        assert snap_id is not None

        snap_rows = spark.sql(
            f"SELECT operation, summary "
            f"FROM {ICEBERG_CATALOG}.{db}.signal_samples.snapshots "
            f"WHERE snapshot_id = {snap_id}"
        ).collect()
        assert snap_rows, f"Snapshot {snap_id} not in metadata"
        snap = snap_rows[0]
        assert snap.operation == "delete", (
            f"Expected operation='delete', got {snap.operation!r}. "
            "Case 2: snapshot must be a metadata-only partition drop."
        )
        summary = dict(snap.summary) if snap.summary else {}
        app_id = spark.sparkContext.applicationId
        assert summary.get("spark.app.id") == app_id
        assert summary.get("added-data-files", "0") in ("0", None, 0), (
            f"added-data-files={summary.get('added-data-files')!r}; expected 0."
        )

    def test_case3_writer_insert_between_head_read_and_delete_tolerated(
        self, spark_session
    ):
        """Case 3 / R1 and R9 catch: a concurrent writer INSERT is committed between
        the job's HEAD read and its DELETE (via WriterBeforeDelete proxy).

        ``remaining == 2`` per table: 1-day-old row + injected writer row.
        """
        spark, _ = spark_session
        db = "case3"
        now = datetime.now(timezone.utc)
        _setup_tables(spark, db)
        _populate_tables(spark, db, now, days_old_expired=32, days_old_recent=1)

        proxy = WriterBeforeDelete(spark, now)

        record = rj.run_retention(
            proxy, _mock_cw(),
            stage="staging",
            lake_bucket="unused",
            database=db,
            retention_days=30,
            now=now,
        )

        assert record["succeeded"] is True, (
            f"Concurrent writer INSERT must not cause retention to fail. "
            f"record: {record}. "
            "Critical 2: pre-delete head reachability via parent-chain walk must tolerate this."
        )

        for table_result in record["tables"]:
            table = table_result["table"]
            assert table_result["ok"] is True, (
                f"Table {table}: {table_result['reason']}"
            )
            remaining = _row_count(spark, db, table)
            assert remaining == 2, (
                f"Table {table}: expected remaining=2 (recent + injected writer row); "
                f"got {remaining}. "
                "Case 3: old partition deleted, 1-day-old + writer today row must survive."
            )

    def test_case4_second_run_with_no_expired_partitions_commits_no_snapshot(
        self, spark_session
    ):
        """Case 4 / R9 catch: when no partition is below the cutoff, ``run_retention``
        skips DELETE and commits no new snapshot.

        R9 catch: if ``skip-at-0`` is removed from ``process_table``, the DELETE is
        issued for 0 matching partitions.  Iceberg commits a snapshot for the no-op
        DELETE, so ``snaps_after > snaps_before`` and the assertion fails.
        """
        spark, _ = spark_session
        db = "case4"
        now = datetime.now(timezone.utc)
        _setup_tables(spark, db)
        # Insert only recent rows — no expired partition for any table
        rec = (now - timedelta(days=1)).replace(
            hour=14, minute=0, second=0, microsecond=0
        ).isoformat()
        for table in rj.TABLE_PARTITION_COL:
            _insert(spark, db, table, [("v", rec, rec)])

        snaps_before = {t: _snapshot_count(spark, db, t) for t in rj.TABLE_PARTITION_COL}

        record = rj.run_retention(
            spark, _mock_cw(),
            stage="staging",
            lake_bucket="unused",
            database=db,
            retention_days=30,
            now=now,
        )

        snaps_after = {t: _snapshot_count(spark, db, t) for t in rj.TABLE_PARTITION_COL}

        assert record["succeeded"] is True
        for table_result in record["tables"]:
            table = table_result["table"]
            assert table_result["partitions_deleted"] == 0, (
                f"Table {table}: expected 0 partitions deleted; "
                f"got {table_result['partitions_deleted']}."
            )
            assert table_result["reason"] == "no_partitions_to_delete", (
                f"Table {table}: expected reason='no_partitions_to_delete'; "
                f"got {table_result['reason']!r}."
            )
        assert snaps_before == snaps_after, (
            f"Snapshot counts changed when no partitions expired.\n"
            f"  Before: {snaps_before}\n"
            f"  After : {snaps_after}\n"
            "R9 catch: skip-at-0 removed → DELETE issued → Iceberg commits an empty snapshot."
        )

    def test_case5_dropped_partition_field_rewrite_reports_not_clean_drop(
        self, spark_session
    ):
        """Case 5 (Warning 1 cycle 2): ``DROP PARTITION FIELD`` followed by a file
        spanning the cutoff causes the job's DELETE to commit an ``overwrite`` rather
        than a metadata-only ``delete``.

        The job must report ``ok=False`` with "not a clean partition drop" and include
        the ``snapshot_id`` of the rewrite in the result so the operator can investigate.
        """
        spark, _ = spark_session
        db = "case5"
        now = datetime.now(timezone.utc)

        spark.sql(f"CREATE NAMESPACE IF NOT EXISTS {ICEBERG_CATALOG}.{db}")
        spark.sql(f"DROP TABLE IF EXISTS {ICEBERG_CATALOG}.{db}.rewrite_tbl")
        spark.sql(f"""
            CREATE TABLE {ICEBERG_CATALOG}.{db}.rewrite_tbl (
                v STRING,
                sample_time TIMESTAMP,
                received_time TIMESTAMP
            )
            USING iceberg
            PARTITIONED BY (days(sample_time))
        """)

        def _ts(d):
            return (now - timedelta(days=d)).replace(
                hour=10, minute=0, second=0, microsecond=0, tzinfo=None
            ).strftime("%Y-%m-%d %H:%M:%S")

        # Insert a row 5 days ago (creates one file in the day-5 partition)
        spark.sql(
            f"INSERT INTO {ICEBERG_CATALOG}.{db}.rewrite_tbl "
            f"VALUES ('x', TIMESTAMP '{_ts(5)}', TIMESTAMP '{_ts(5)}')"
        )
        # Drop the days(sample_time) partition field → table is now unpartitioned
        spark.sql(
            f"ALTER TABLE {ICEBERG_CATALOG}.{db}.rewrite_tbl "
            f"DROP PARTITION FIELD days(sample_time)"
        )
        # Insert rows spanning the cutoff (3 days ago and 1 day ago) in the same unpartitioned file
        spark.sql(
            f"INSERT INTO {ICEBERG_CATALOG}.{db}.rewrite_tbl VALUES "
            f"('y', TIMESTAMP '{_ts(3)}', TIMESTAMP '{_ts(3)}'), "
            f"('y', TIMESTAMP '{_ts(1)}', TIMESTAMP '{_ts(1)}')"
        )

        cutoff = rj.cutoff_utc(2, now)
        app_id = spark.sparkContext.applicationId

        result = rj.process_table(
            spark, ICEBERG_CATALOG, db, "rewrite_tbl",
            "sample_time", cutoff, app_id, dry_run=False,
        )

        assert result["ok"] is False, (
            f"Expected ok=False for a rewrite; got ok=True. "
            "Case 5: a file spanning the cutoff cannot be metadata-only deleted."
        )
        assert "not a clean partition drop" in result["reason"], (
            f"Expected 'not a clean partition drop' in reason; got {result['reason']!r}. "
            "Warning 1 (cycle 2): a rewrite by our app must reach validate_delete_snapshot."
        )
        assert result["snapshot_id"] is not None, (
            "snapshot_id must be recorded on the validation-failure path so the "
            "operator can inspect which commit was problematic."
        )

    def test_session_built_as_main_does_has_correct_configs(self, spark_session):
        """Verify the session started via ``_apply_required_configs`` has the
        expected static configs (UTC timezone, Iceberg extensions active).

        This is the Critical 1 guard: static configs must be set on the builder
        before ``getOrCreate()``.
        """
        spark, _ = spark_session
        tz = spark.conf.get("spark.sql.session.timeZone", None)
        assert tz == "UTC", (
            f"Expected spark.sql.session.timeZone=UTC; got {tz!r}. "
            "Critical 1: session built through _apply_required_configs must set UTC."
        )
        ext = spark.conf.get("spark.sql.extensions", "")
        assert "IcebergSparkSessionExtensions" in ext, (
            f"Expected Iceberg extensions active; got {ext!r}. "
            "Critical 1: static config must be set before getOrCreate()."
        )
