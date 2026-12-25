# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for retention_job.py.

All testable logic (cutoff guard, SQL builder, snapshot finder, snapshot
validator, run_retention) runs without PySpark.  Spark and CloudWatch are
injected via unittest.mock.MagicMock or types.SimpleNamespace so the suite
runs fully offline.

Mutation log
------------
Mutations tried and confirmed caught (spec T2.2 / F3.1 requirement):

1. **Guard removed** (retention_days < 1 → allows 0):
   Mutation: removed the ``if retention_days < 1: raise ValueError`` branch.
   Test: ``test_cutoff_refuses_zero``, ``test_cutoff_refuses_negative``.
   Catch: both tests fail (no exception raised) when the guard is absent.

2. **Snapshot check picks "latest"** (ignores app_id / parent-chain):
   Mutation: replaced ``find_our_snapshot`` body with
   ``return (snapshots[-1], "found") if snapshots else (None, "empty")``.
   Test: ``test_find_our_snapshot_not_latest`` — the latest snapshot is an
   ``append`` by a different app; ``validate_delete_snapshot`` on that result
   returns False.
   Catch: finds snapshot_id=102 (append) → assertion on 101 fails.

3. **Non-UTC cutoff** (cutoff not at midnight UTC):
   Mutation: replaced ``now_utc.replace(...)`` with ``now.replace(...)`` without
   converting to UTC, so a UTC+5 ``now`` produces a midnight-UTC+5 cutoff.
   Test: ``test_cutoff_is_midnight_utc_regardless_of_input_zone``.
   Catch: ``cutoff.utcoffset().total_seconds()`` ≠ 0 → AssertionError.
   Secondary catch: ``test_build_delete_sql_refuses_non_midnight_utc``.

--- F3.1 mutations (review cycle 1) ---

R1. **DELETE never issued** (``spark.sql(sql)`` replaced with ``pass``):
   Test: ``test_exact_statement_sequence_non_dry_run`` — asserts the exact SQL
   call order; ``test_snapshot_only_available_after_delete`` — snapshot query
   returns empty before DELETE, one after.
   Catch: DELETE statement absent from call_args_list → AssertionError.

R2. **Dry run passes dry_run=False to process_table** (``run_retention`` passes
   ``False`` instead of ``dry_run``):
   Test: ``test_run_retention_dry_run_no_non_read_statements`` — asserts no
   DELETE statement in any ``spark.sql`` call during a ``dry_run=True`` run.
   Catch: DELETE statement found → AssertionError.

R3. **``find_our_snapshot`` drops the app-ID check** (confirmed caught):
   Pre-existing test: ``test_returns_none_when_no_matching_app_id``.

R4. **``validate_delete_snapshot`` drops the ``added-*delete-files`` check** (confirmed caught):
   Pre-existing test: ``test_rejects_added_equality_delete_files``.

S1. **Builder receives static key via conf.set instead** (applies to ``_apply_required_configs``):
   Test: ``test_no_required_config_via_conf_set`` — asserts that after calling
   ``_apply_required_configs`` the builder's ``conf.set`` was never called.
   Catch: ``conf.set`` called on the builder → assertion fails.
   Scope limited to ``_apply_required_configs``; ``main()`` revert is covered by R13 below.

--- F4.1 mutations (review cycle 2, Group 2) ---

R5. **DELETE always uses ``sample_time``** (wrong column for ``sample_errors``):
   Test: ``test_exact_delete_sql_per_table_in_run_retention`` — calls ``run_retention`` and
   asserts each table's exact DELETE SQL equals ``build_delete_sql(…, TABLE_PARTITION_COL[table], …)``.
   Catch: ``sample_errors`` would receive ``sample_time`` instead of ``received_time`` → mismatch.

R6. **DELETE uses ``<=`` instead of ``<``**:
   Test: ``test_exact_delete_sql_per_table_in_run_retention`` — the expected SQL from
   ``build_delete_sql`` uses ``<``; ``<=`` would not match → assertion fails.

R9. **skip-at-0 removed from ``process_table``**: caught by real-Spark case 4 (second run with
   no expired partitions; Iceberg commits a snapshot for the no-op DELETE, which the test
   asserts should not happen).

R13. **``main()`` back to ``getOrCreate()`` + ``conf.set`` loop**:
   Test: ``test_main_uses_apply_required_configs_before_get_or_create`` — AST check on
   ``main()`` that ``.getOrCreate()`` is called on the return value of
   ``_apply_required_configs(...)`` and that no ``conf.set`` appears anywhere in the module.
   Catch: reverted ``main()`` has ``.getOrCreate()`` directly on the builder and
   ``spark.conf.set(...)`` calls → both AST checks fire.

R16. **dry run issues a ``CALL … system.expire_snapshots``**:
   Test: ``test_run_retention_dry_run_no_non_read_statements`` now asserts every
   statement starts with ``SELECT``; a ``CALL …`` statement fails that check.
"""

from __future__ import annotations

import ast
import json
import textwrap
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Optional, Set
from unittest.mock import MagicMock, call

import pytest

import services.fwe_lake.retention.retention_job as _rjmod
from services.fwe_lake.retention.retention_job import (
    ICEBERG_CATALOG,
    METRIC_NAMESPACE_TEMPLATE,
    REQUIRED_SPARK_CONFIGS,
    TABLE_PARTITION_COL,
    _ALL_ALLOWED_TABLE_PARTITION_COL,
    _LIVE_TABLE_MIN_RETENTION_DAYS,
    _SELFTEST_TABLE,
    _apply_required_configs,
    _emit_metric,
    _get_head_snapshot_id,
    _get_snapshot_ids,
    _pre_delete_head_reachable,
    build_delete_sql,
    build_run_record,
    cutoff_utc,
    exit_for_glue,
    find_our_snapshot,
    process_table,
    run_retention,
    validate_delete_snapshot,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_UTC = timezone.utc


def _utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=_UTC)


def _snap(
    snapshot_id: int,
    parent_id: Optional[int],
    operation: str,
    app_id: str,
    deleted_data_files: str = "0",
    extra_summary: Optional[dict] = None,
    changed_partition_count: str = "0",
) -> dict:
    """Build a snapshot dict as returned by ``_fetch_snapshots``."""
    summary: dict = {"spark.app.id": app_id}
    if deleted_data_files != "0":
        summary["deleted-data-files"] = deleted_data_files
    if changed_partition_count != "0":
        summary["changed-partition-count"] = changed_partition_count
    if extra_summary:
        summary.update(extra_summary)
    return {
        "snapshot_id": snapshot_id,
        "parent_id": parent_id,
        "operation": operation,
        "summary": summary,
    }


class _SequencedMockSpark:
    """Mock Spark session that tracks DELETE call order and returns different
    snapshots before and after the DELETE.

    This is the core fixture for Critical 3 (R1 mutation catch) and Warning 3
    (R2 mutation catch).  The ``sql()`` side-effect returns:

    - ``.refs WHERE name='main'`` → pre-delete HEAD row
    - ``.snapshots`` without ORDER BY → pre-delete snapshot IDs
    - ``.partitions`` count → configurable partition count
    - ``DELETE FROM`` → marks ``delete_called=True``; records the SQL in ``sql_calls``
    - ``.snapshots ORDER BY committed_at ASC`` → post-delete snapshots (only
      available AFTER delete_called is True; before that returns empty list)
    """

    def __init__(
        self,
        app_id: str = "application_12345",
        pre_head_id: Optional[int] = 100,
        pre_snapshot_ids: Optional[Set[int]] = None,
        post_snapshots: Optional[list] = None,
        partition_count: int = 5,
    ):
        self.app_id = app_id
        self.pre_head_id = pre_head_id
        self.pre_snapshot_ids: Set[int] = pre_snapshot_ids if pre_snapshot_ids is not None else {pre_head_id} if pre_head_id is not None else set()
        self.post_snapshots = post_snapshots if post_snapshots is not None else [
            _snap(101, pre_head_id, "delete", app_id, deleted_data_files="3", changed_partition_count="3"),
        ]
        self.partition_count = partition_count
        self._delete_called = False
        self.sql_calls: list = []  # tracks every query string in order

        self.mock = MagicMock()
        self.mock.sparkContext.applicationId = app_id
        self.mock.sql.side_effect = self._sql
        # Remove the auto-spec conf.set so it's a real MagicMock for assertion tests
        self.mock.conf.set = MagicMock()

    def _sql(self, query: str):
        self.sql_calls.append(query)
        m = MagicMock()
        q = query.strip()

        if ".refs" in q and "name = 'main'" in q:
            # pre-delete HEAD
            if self.pre_head_id is None:
                m.collect.return_value = []
            else:
                m.collect.return_value = [SimpleNamespace(snapshot_id=self.pre_head_id)]

        elif ".snapshots" in q and "ORDER BY committed_at ASC" not in q and "count" not in q.lower():
            # pre-delete snapshot IDs (no ORDER BY)
            m.collect.return_value = [
                SimpleNamespace(snapshot_id=sid) for sid in self.pre_snapshot_ids
            ]

        elif ".partitions" in q:
            # partition count
            m.collect.return_value = [SimpleNamespace(cnt=self.partition_count)]

        elif q.startswith("DELETE FROM"):
            # The DELETE — mark state transition
            self._delete_called = True
            m.collect.return_value = []

        elif ".snapshots" in q and "ORDER BY committed_at ASC" in q:
            # post-delete snapshots — only available after DELETE
            if not self._delete_called:
                m.collect.return_value = []
            else:
                rows = [
                    SimpleNamespace(
                        snapshot_id=s["snapshot_id"],
                        parent_id=s["parent_id"],
                        operation=s["operation"],
                        summary=s["summary"],
                    )
                    for s in self.post_snapshots
                ]
                m.collect.return_value = rows
        else:
            m.collect.return_value = []

        return m


def _make_mock_spark(
    app_id: str = "application_12345",
    pre_snapshot_id: Optional[int] = 100,
    snapshots_after_delete: Optional[list] = None,
) -> MagicMock:
    """Return a compatible simple mock for tests that don't need sequencing."""
    if snapshots_after_delete is None:
        snapshots_after_delete = [
            _snap(101, pre_snapshot_id, "delete", app_id, deleted_data_files="3", changed_partition_count="3"),
        ]
    pre_ids: Set[int] = {pre_snapshot_id} if pre_snapshot_id is not None else set()
    seq = _SequencedMockSpark(
        app_id=app_id,
        pre_head_id=pre_snapshot_id,
        pre_snapshot_ids=pre_ids,
        post_snapshots=snapshots_after_delete,
        partition_count=5,
    )
    return seq.mock


# ---------------------------------------------------------------------------
# cutoff_utc — guard tests
# ---------------------------------------------------------------------------


class TestCutoffUtc:
    """Tests for :func:`cutoff_utc`."""

    def test_basic(self):
        """730-day retention from 2024-06-15 10:30 UTC gives 2022-06-16 00:00:00 UTC."""
        now = _utc(2024, 6, 15, 10, 30)
        result = cutoff_utc(730, now)
        expected = (now.replace(hour=0, minute=0, second=0, microsecond=0)
                    - timedelta(days=730))
        assert result == expected
        assert result.hour == 0 and result.minute == 0 and result.second == 0

    def test_one_day_retention(self):
        """retention_days=1 gives yesterday midnight UTC."""
        now = _utc(2024, 6, 15, 23, 59)
        result = cutoff_utc(1, now)
        assert result == _utc(2024, 6, 14, 0, 0)

    def test_result_is_midnight_utc(self):
        now = _utc(2024, 6, 15, 7, 45, 12)
        result = cutoff_utc(30, now)
        assert result.hour == 0
        assert result.minute == 0
        assert result.second == 0
        assert result.microsecond == 0

    def test_result_is_utc_aware(self):
        now = _utc(2024, 6, 15, 10, 0)
        result = cutoff_utc(730, now)
        assert result.tzinfo is not None
        assert result.utcoffset().total_seconds() == 0

    # --- Mutation 1: guard removed → retention_days < 1 allowed ---

    def test_cutoff_refuses_zero(self):
        """Mutation 1 catch: guard removed → retention_days=0 is allowed → test fails."""
        now = _utc(2024, 6, 15, 12, 0)
        with pytest.raises(ValueError, match="retention_days must be >= 1"):
            cutoff_utc(0, now)

    def test_cutoff_refuses_negative(self):
        now = _utc(2024, 6, 15, 12, 0)
        with pytest.raises(ValueError, match="retention_days must be >= 1"):
            cutoff_utc(-1, now)

    # --- Mutation 3: non-UTC cutoff ---

    def test_cutoff_is_midnight_utc_regardless_of_input_zone(self):
        """Mutation 3 catch: if cutoff_utc() didn't normalise to UTC, this fails."""
        plus5 = timezone(timedelta(hours=5))
        now_plus5 = datetime(2024, 6, 15, 10, 0, tzinfo=plus5)
        result = cutoff_utc(1, now_plus5)
        assert result == _utc(2024, 6, 14, 0, 0)
        assert result.utcoffset().total_seconds() == 0

    def test_cutoff_input_non_utc_zone(self):
        plus5 = timezone(timedelta(hours=5))
        now_plus5 = datetime(2024, 6, 15, 5, 0, tzinfo=plus5)
        result = cutoff_utc(1, now_plus5)
        assert result == _utc(2024, 6, 14, 0, 0)
        assert result.utcoffset().total_seconds() == 0


# ---------------------------------------------------------------------------
# build_delete_sql
# ---------------------------------------------------------------------------


class TestBuildDeleteSql:
    def test_sample_tables_use_sample_time(self):
        cutoff = _utc(2022, 6, 15)
        sql = build_delete_sql(
            "glue_catalog", "cms_staging_fwe_lake", "signal_samples",
            "sample_time", cutoff,
        )
        assert "sample_time" in sql
        assert "TIMESTAMP '2022-06-15 00:00:00'" in sql
        assert "DELETE FROM glue_catalog.cms_staging_fwe_lake.signal_samples" in sql

    def test_errors_table_uses_received_time(self):
        cutoff = _utc(2022, 6, 15)
        sql = build_delete_sql(
            "glue_catalog", "cms_staging_fwe_lake", "sample_errors",
            "received_time", cutoff,
        )
        assert "received_time" in sql

    def test_cutoff_literal_is_exact_midnight(self):
        cutoff = _utc(2022, 1, 31)
        sql = build_delete_sql("gc", "db", "tbl", "sample_time", cutoff)
        assert "2022-01-31 00:00:00" in sql

    def test_build_delete_sql_refuses_non_midnight_utc(self):
        """Mutation 3 secondary catch: 5am UTC is not midnight UTC → ValueError."""
        non_midnight = _utc(2022, 6, 14, 5, 0)
        with pytest.raises(ValueError, match="midnight UTC"):
            build_delete_sql("gc", "db", "tbl", "sample_time", non_midnight)

    def test_build_delete_sql_refuses_midnight_nonzero_minutes(self):
        non_midnight = _utc(2022, 6, 14, 0, 1)
        with pytest.raises(ValueError, match="midnight UTC"):
            build_delete_sql("gc", "db", "tbl", "sample_time", non_midnight)

    def test_all_three_tables_produce_valid_sql(self):
        cutoff = _utc(2022, 6, 15)
        for table, col in TABLE_PARTITION_COL.items():
            sql = build_delete_sql(ICEBERG_CATALOG, "cms_staging_fwe_lake", table, col, cutoff)
            assert sql.startswith("DELETE FROM")
            assert col in sql
            assert table in sql


# ---------------------------------------------------------------------------
# _pre_delete_head_reachable
# ---------------------------------------------------------------------------


class TestPreDeleteHeadReachable:
    """Unit tests for the parent-chain reachability helper."""

    def _build_index(self, snaps):
        return {s["snapshot_id"]: s for s in snaps}

    def test_direct_parent(self):
        snaps = [_snap(101, 100, "delete", "app")]
        idx = self._build_index(snaps)
        assert _pre_delete_head_reachable(idx, 101, 100) is True

    def test_grandparent(self):
        """pre_delete_head is two hops away (writer between head-read and delete)."""
        snaps = [
            _snap(100, 99, "append", "writer"),
            _snap(102, 100, "append", "writer"),
            _snap(101, 102, "delete", "our_app"),
        ]
        idx = self._build_index(snaps)
        # 101 → parent=102 → parent=100 == pre_delete_head ✓
        assert _pre_delete_head_reachable(idx, 101, 100) is True

    def test_empty_table_none_parent(self):
        snaps = [_snap(1, None, "delete", "app")]
        idx = self._build_index(snaps)
        assert _pre_delete_head_reachable(idx, 1, None) is True

    def test_different_branch(self):
        """Candidate's parent chain doesn't reach pre_delete_head."""
        snaps = [
            _snap(100, 99, "append", "writer"),
            _snap(101, 50, "delete", "app"),  # parent=50, not reachable from 100
        ]
        idx = self._build_index(snaps)
        assert _pre_delete_head_reachable(idx, 101, 100) is False

    def test_candidate_not_in_index(self):
        assert _pre_delete_head_reachable({}, 999, 100) is False


# ---------------------------------------------------------------------------
# find_our_snapshot
# ---------------------------------------------------------------------------


class TestFindOurSnapshot:
    """Tests for :func:`find_our_snapshot`."""

    APP_ID = "application_12345_0001"

    def test_finds_correct_snapshot(self):
        """Finds snapshot with matching app_id whose parent chain reaches pre-delete head."""
        pre_ids = {100}
        snapshots = [
            _snap(101, 100, "delete", self.APP_ID, "5", changed_partition_count="5"),
        ]
        result, reason = find_our_snapshot(snapshots, pre_ids, 100, self.APP_ID)
        assert result is not None
        assert result["snapshot_id"] == 101
        assert reason == "found"

    def test_returns_none_when_no_matching_app_id(self):
        pre_ids = {100}
        snapshots = [
            _snap(101, 100, "delete", "other_app", "5"),
        ]
        result, reason = find_our_snapshot(snapshots, pre_ids, 100, self.APP_ID)
        assert result is None
        assert "spark.app.id" in reason

    def test_returns_none_when_snapshot_in_pre_delete_ids(self):
        """Snapshot ID in pre_delete set → it's not new, don't match it."""
        pre_ids = {100, 101}  # 101 existed before our delete
        snapshots = [
            _snap(101, 100, "delete", self.APP_ID, "5"),
        ]
        result, reason = find_our_snapshot(snapshots, pre_ids, 100, self.APP_ID)
        assert result is None

    def test_returns_none_when_wrong_parent_chain(self):
        """Candidate has our app_id but its parent chain doesn't reach pre-delete head."""
        pre_ids = {100}
        snapshots = [
            _snap(101, 50, "delete", self.APP_ID, "5"),  # parent=50, not reachable from 100
        ]
        result, reason = find_our_snapshot(snapshots, pre_ids, 100, self.APP_ID)
        assert result is None

    # --- Critical 2: writer append before the delete ---

    def test_writer_append_before_delete(self):
        """Mutation: writer commits 102 (parent=100) between our HEAD read and our DELETE.
        Iceberg retries our delete with parent=102 → our delete is 101 (parent=102).
        pre_delete_head=100, pre_delete_ids={100}.

        Walking from 101: parent=102 → parent=100 (pre_delete_head) ✓.
        """
        pre_ids = {100}
        pre_head = 100
        snapshots = [
            _snap(100, 99, "append", "writer"),
            _snap(102, 100, "append", "writer"),  # writer between head-read and our delete
            _snap(101, 102, "delete", self.APP_ID, "5", changed_partition_count="5"),  # ours
        ]
        result, reason = find_our_snapshot(snapshots, pre_ids, pre_head, self.APP_ID)
        assert result is not None, f"expected match, got: {reason}"
        assert result["snapshot_id"] == 101, (
            f"expected our delete (101), got {result['snapshot_id']}. "
            "Critical 2: concurrent writer between HEAD-read and DELETE must be tolerated."
        )

    def test_writer_append_after_delete(self):
        """Writer commits 102 (parent=101) AFTER our delete (101, parent=100).
        We must still find 101.
        """
        pre_ids = {100}
        pre_head = 100
        snapshots = [
            _snap(100, 99, "append", "writer"),
            _snap(101, 100, "delete", self.APP_ID, "5", changed_partition_count="5"),  # ours
            _snap(102, 101, "append", "writer"),  # writer after our delete
        ]
        result, reason = find_our_snapshot(snapshots, pre_ids, pre_head, self.APP_ID)
        assert result is not None, f"expected match, got: {reason}"
        assert result["snapshot_id"] == 101, (
            f"expected our delete (101), got {result['snapshot_id']}. "
            "Critical 2: writer after DELETE must not confuse snapshot finder."
        )
        # Confirm the writer (102) would not be a candidate:
        # It has 'writer' app_id, so filtered out by app_id check.

    def test_requires_exactly_one_snapshot(self):
        """Two candidates with matching criteria → error (ambiguous)."""
        pre_ids = {100}
        snapshots = [
            _snap(101, 100, "delete", self.APP_ID, "5"),
            _snap(103, 100, "delete", self.APP_ID, "5"),
        ]
        result, reason = find_our_snapshot(snapshots, pre_ids, 100, self.APP_ID)
        assert result is None
        assert "2" in reason  # "found 2 candidates"

    # --- Mutation 2: snapshot check picks "latest" ---

    def test_find_our_snapshot_not_latest(self):
        """Mutation 2 catch: 'return snapshots[-1]' returns snapshot 102 (append);
        our function returns snapshot 101 (delete, matching criteria).
        """
        pre_ids = {100}
        pre_snapshot_id = 100
        snapshots = [
            _snap(100, 99, "append", "application_writer"),
            _snap(101, 100, "delete", self.APP_ID, "7", changed_partition_count="7"),
            _snap(102, 101, "append", "application_writer"),
        ]
        result, reason = find_our_snapshot(snapshots, pre_ids, pre_snapshot_id, self.APP_ID)

        assert result is not None, f"expected a match, got reason={reason}"
        assert result["snapshot_id"] == 101, (
            f"expected our delete snapshot (101), got {result['snapshot_id']}. "
            "Mutation 2: picking 'latest' returns 102 (append), not 101 (delete)."
        )

        # Confirm the mutant's choice (latest = 102) would fail validation.
        latest = snapshots[-1]
        ok, msg = validate_delete_snapshot(latest)
        assert not ok, (
            f"expected latest snapshot (102, append) to fail validation; got ok=True. "
            f"Mutation 2 would not be caught: {msg}"
        )

    def test_no_snapshots_returns_none(self):
        result, reason = find_our_snapshot([], set(), None, self.APP_ID)
        assert result is None

    def test_first_run_no_pre_snapshot(self):
        """When pre_delete_head_id is None (empty table), candidate's parent_id is None."""
        pre_ids: Set[int] = set()
        snapshots = [
            _snap(1, None, "delete", self.APP_ID, "10", changed_partition_count="10"),
        ]
        result, reason = find_our_snapshot(snapshots, pre_ids, None, self.APP_ID)
        assert result is not None
        assert result["snapshot_id"] == 1


# ---------------------------------------------------------------------------
# validate_delete_snapshot
# ---------------------------------------------------------------------------


class TestValidateDeleteSnapshot:
    def test_clean_partition_drop(self):
        snap = _snap(101, 100, "delete", "app", deleted_data_files="5")
        ok, msg = validate_delete_snapshot(snap)
        assert ok, msg

    def test_rejects_append_operation(self):
        snap = _snap(102, 101, "append", "app")
        ok, msg = validate_delete_snapshot(snap)
        assert not ok
        assert "append" in msg

    def test_rejects_overwrite_operation(self):
        snap = {
            "snapshot_id": 103,
            "parent_id": 102,
            "operation": "overwrite",
            "summary": {"spark.app.id": "app", "added-data-files": "2"},
        }
        ok, msg = validate_delete_snapshot(snap)
        assert not ok
        assert "overwrite" in msg

    def test_rejects_added_data_files(self):
        snap = _snap(101, 100, "delete", "app", extra_summary={"added-data-files": "1"})
        ok, msg = validate_delete_snapshot(snap)
        assert not ok
        assert "added-data-files" in msg

    def test_rejects_added_equality_delete_files(self):
        # Mutation R4 catch
        snap = _snap(
            101, 100, "delete", "app",
            extra_summary={"added-equality-delete-files": "2"},
        )
        ok, msg = validate_delete_snapshot(snap)
        assert not ok
        assert "added-equality-delete-files" in msg

    def test_rejects_added_position_delete_files(self):
        snap = _snap(
            101, 100, "delete", "app",
            extra_summary={"added-position-delete-files": "3"},
        )
        ok, msg = validate_delete_snapshot(snap)
        assert not ok
        assert "added-position-delete-files" in msg

    def test_deleted_data_files_does_not_fail_validation(self):
        snap = _snap(101, 100, "delete", "app", deleted_data_files="20")
        ok, _ = validate_delete_snapshot(snap)
        assert ok

    def test_zero_string_added_files_is_ok(self):
        snap = {
            "snapshot_id": 101,
            "parent_id": 100,
            "operation": "delete",
            "summary": {
                "spark.app.id": "app",
                "added-data-files": "0",
                "added-equality-delete-files": "0",
            },
        }
        ok, msg = validate_delete_snapshot(snap)
        assert ok, msg


# ---------------------------------------------------------------------------
# build_run_record
# ---------------------------------------------------------------------------


class TestBuildRunRecord:
    def test_aggregates_partitions_deleted_total(self):
        table_results = [
            {"table": "signal_samples", "partitions_deleted": 7, "ok": True, "reason": "ok"},
            {"table": "location_samples", "partitions_deleted": 2, "ok": True, "reason": "ok"},
            {"table": "sample_errors", "partitions_deleted": 0, "ok": True, "reason": "ok"},
        ]
        rec = build_run_record(
            "staging", "cms_staging_fwe_lake",
            _utc(2022, 6, 15), False, table_results, True,
        )
        assert rec["partitions_deleted_total"] == 9
        assert rec["succeeded"] is True
        assert rec["event"] == "retention_run"

    def test_run_record_is_json_serialisable(self):
        rec = build_run_record(
            "staging", "db", _utc(2022, 1, 1), False, [], True,
        )
        dumped = json.dumps(rec, default=str)
        loaded = json.loads(dumped)
        assert loaded["event"] == "retention_run"


# ---------------------------------------------------------------------------
# _apply_required_configs — Critical 1: builder gets static configs
# ---------------------------------------------------------------------------


class TestApplyRequiredConfigs:
    """Critical 1 fix: all required Spark/Iceberg configs go through the builder,
    never through spark.conf.set after session creation.
    """

    def test_builder_receives_all_required_configs(self):
        """Every key in REQUIRED_SPARK_CONFIGS is applied via .config() on the builder.

        Mutation S1 catch: if a key is passed to conf.set instead, the builder won't
        have it → assertion fails.
        """
        mock_builder = MagicMock()
        mock_builder.config.return_value = mock_builder  # chain

        _apply_required_configs(mock_builder, "my-bucket")

        applied = {}
        for c in mock_builder.config.call_args_list:
            args = c.args if c.args else ()
            if len(args) >= 2:
                applied[args[0]] = args[1]

        for key, expected_val in REQUIRED_SPARK_CONFIGS.items():
            assert key in applied, (
                f"Required Spark config {key!r} was NOT set on the builder. "
                "Critical 1: static configs must go through builder.config() before getOrCreate()."
            )
            assert applied[key] == expected_val, (
                f"Config {key!r}: expected {expected_val!r}, got {applied[key]!r}"
            )

    def test_builder_receives_warehouse(self):
        """The warehouse config is also applied via .config() on the builder."""
        mock_builder = MagicMock()
        mock_builder.config.return_value = mock_builder

        _apply_required_configs(mock_builder, "cms-staging-fwe-lake-us-west-2-123456789012")

        applied = {
            c.args[0]: c.args[1]
            for c in mock_builder.config.call_args_list
            if len(c.args) >= 2
        }
        assert "spark.sql.catalog.glue_catalog.warehouse" in applied
        assert "cms-staging-fwe-lake-us-west-2-123456789012" in applied[
            "spark.sql.catalog.glue_catalog.warehouse"
        ]

    def test_no_required_config_via_conf_set(self):
        """Mutation S1 catch: static keys must NOT reach spark.conf.set.

        _apply_required_configs only sets configs on the builder; it never touches
        a live session's conf.set.  This test verifies the builder mock has no
        ``conf.set`` calls for any REQUIRED_SPARK_CONFIGS key.
        """
        mock_builder = MagicMock()
        mock_builder.config.return_value = mock_builder

        result_builder = _apply_required_configs(mock_builder, "bucket")

        # _apply_required_configs must NOT call conf.set on the builder at all
        result_builder.conf.set.assert_not_called()

    def test_returns_builder_for_chaining(self):
        mock_builder = MagicMock()
        mock_builder.config.return_value = mock_builder

        result = _apply_required_configs(mock_builder, "bucket")
        # Should be callable with .getOrCreate()
        assert result is not None


# ---------------------------------------------------------------------------
# process_table — per-table logic via mock Spark
# ---------------------------------------------------------------------------


class TestProcessTable:
    APP_ID = "application_12345_0001"

    def _make_seq(
        self,
        pre_head_id: Optional[int] = 100,
        post_snapshots: Optional[list] = None,
        partition_count: int = 5,
    ) -> _SequencedMockSpark:
        pre_ids = {pre_head_id} if pre_head_id is not None else set()
        if post_snapshots is None:
            post_snapshots = [
                _snap(101, pre_head_id, "delete", self.APP_ID, "5", changed_partition_count="5"),
            ]
        return _SequencedMockSpark(
            app_id=self.APP_ID,
            pre_head_id=pre_head_id,
            pre_snapshot_ids=pre_ids,
            post_snapshots=post_snapshots,
            partition_count=partition_count,
        )

    # --- Critical 3: exact statement sequence ---

    def test_exact_statement_sequence_non_dry_run(self):
        """Critical 3 / R1 mutation catch: assert the exact SQL call order.

        Sequence: refs (HEAD read), snapshots (pre-delete IDs), partitions (count),
        DELETE FROM, snapshots ORDER BY (post-delete verify).

        Mutation R1 (spark.sql(sql) → pass): the DELETE FROM is absent from
        sql_calls → assertion fails.
        """
        seq = self._make_seq()
        cutoff = _utc(2022, 6, 15)

        process_table(
            seq.mock, "glue_catalog", "cms_staging_fwe_lake",
            "signal_samples", "sample_time", cutoff, self.APP_ID, dry_run=False,
        )

        calls = seq.sql_calls
        # 1. refs HEAD read
        refs_calls = [i for i, q in enumerate(calls) if ".refs" in q and "name = 'main'" in q]
        assert refs_calls, "Expected a .refs WHERE name='main' query (HEAD read)"

        # 2. pre-delete snapshot IDs
        pre_snap_calls = [
            i for i, q in enumerate(calls)
            if ".snapshots" in q and "ORDER BY committed_at ASC" not in q and "count" not in q.lower()
        ]
        assert pre_snap_calls, "Expected a .snapshots (no ORDER BY) query before DELETE"

        # 3. partition count
        part_calls = [i for i, q in enumerate(calls) if ".partitions" in q]
        assert part_calls, "Expected a .partitions count query"

        # 4. DELETE FROM — R1 mutation catch
        delete_calls = [i for i, q in enumerate(calls) if q.startswith("DELETE FROM")]
        assert delete_calls, (
            "Expected a DELETE FROM statement — Mutation R1: spark.sql(sql) → pass "
            "would leave this absent, leaving this test failing."
        )

        # 5. post-delete snapshots with ORDER BY
        post_snap_calls = [
            i for i, q in enumerate(calls)
            if ".snapshots" in q and "ORDER BY committed_at ASC" in q
        ]
        assert post_snap_calls, "Expected a .snapshots ORDER BY committed_at ASC query after DELETE"

        # Order: refs < pre_snapshots < partitions < DELETE < post_snapshots
        assert refs_calls[0] < pre_snap_calls[0], "refs HEAD read must precede pre-delete snapshot IDs"
        assert pre_snap_calls[0] < part_calls[0], "pre-delete snapshot IDs must precede partition count"
        assert part_calls[0] < delete_calls[0], "partition count must precede DELETE"
        assert delete_calls[0] < post_snap_calls[0], "DELETE must precede post-delete snapshot fetch"

    def test_snapshot_only_available_after_delete(self):
        """The post-delete snapshot query returns empty before DELETE, one after.

        This is part of Critical 3: the mock is sequenced so that the snapshots
        (ORDER BY committed_at ASC) only return our delete snapshot after the
        DELETE statement has been issued.
        """
        seq = self._make_seq()
        cutoff = _utc(2022, 6, 15)

        result = process_table(
            seq.mock, "glue_catalog", "cms_staging_fwe_lake",
            "signal_samples", "sample_time", cutoff, self.APP_ID, dry_run=False,
        )

        assert result["ok"] is True
        assert result["snapshot_id"] == 101

    def test_dry_run_does_not_call_sql_delete(self):
        """In dry-run mode, no DELETE statement is issued."""
        seq = self._make_seq()
        cutoff = _utc(2022, 6, 15)

        result = process_table(
            seq.mock, "glue_catalog", "cms_staging_fwe_lake",
            "signal_samples", "sample_time", cutoff, self.APP_ID, dry_run=True,
        )
        assert result["ok"] is True
        assert result["dry_run"] is True

        delete_calls = [q for q in seq.sql_calls if q.startswith("DELETE FROM")]
        assert not delete_calls, (
            "dry_run=True must not issue any DELETE FROM statement"
        )

    # --- Warning 1: skip delete when no partitions ---

    def test_skips_delete_when_no_partitions(self):
        """Warning 1: skip DELETE and emit no snapshot when 0 partitions are expired."""
        seq = self._make_seq(partition_count=0)
        cutoff = _utc(2022, 6, 15)

        result = process_table(
            seq.mock, "glue_catalog", "cms_staging_fwe_lake",
            "signal_samples", "sample_time", cutoff, self.APP_ID, dry_run=False,
        )

        assert result["ok"] is True
        assert result["partitions_deleted"] == 0
        assert result["reason"] == "no_partitions_to_delete"

        delete_calls = [q for q in seq.sql_calls if q.startswith("DELETE FROM")]
        assert not delete_calls, (
            "Expected DELETE to be skipped when partition count = 0. "
            "Warning 1: empty snapshots must not be committed."
        )

    def test_records_changed_partition_count(self):
        """Warning 1: partitions_deleted comes from changed-partition-count in snapshot summary."""
        seq = self._make_seq(
            post_snapshots=[
                _snap(101, 100, "delete", self.APP_ID, "10", changed_partition_count="3"),
            ],
        )
        cutoff = _utc(2022, 6, 15)

        result = process_table(
            seq.mock, "glue_catalog", "cms_staging_fwe_lake",
            "signal_samples", "sample_time", cutoff, self.APP_ID, dry_run=False,
        )

        assert result["ok"] is True
        assert result["partitions_deleted"] == 3, (
            "partitions_deleted should come from changed-partition-count (3), not deleted-data-files (10). "
            "Warning 1 fix."
        )
        assert result["deleted_data_files"] == 10
        assert "deleted_data_files" in result

    def test_success_returns_partitions_deleted(self):
        seq = self._make_seq(
            post_snapshots=[_snap(101, 100, "delete", self.APP_ID, deleted_data_files="7", changed_partition_count="7")],
        )
        cutoff = _utc(2022, 6, 15)
        result = process_table(
            seq.mock, "glue_catalog", "cms_staging_fwe_lake",
            "signal_samples", "sample_time", cutoff, self.APP_ID, dry_run=False,
        )
        assert result["ok"] is True
        assert result["partitions_deleted"] == 7
        assert result["snapshot_id"] == 101

    def test_fails_when_snapshot_not_found(self):
        """No matching snapshot → process_table sets ok=False."""
        seq = self._make_seq(
            post_snapshots=[_snap(101, 100, "delete", "other_app", "5")],
        )
        cutoff = _utc(2022, 6, 15)
        result = process_table(
            seq.mock, "glue_catalog", "db",
            "signal_samples", "sample_time", cutoff, self.APP_ID, dry_run=False,
        )
        assert result["ok"] is False
        assert "snapshot verification failed" in result["reason"]

    def test_fails_when_snapshot_is_overwrite(self):
        """operation='overwrite' (file rewrite) now reaches validate_delete_snapshot
        (Warning 1 fix: finder excludes only 'append', not all non-delete operations).

        The rewrite is found as a candidate and validate_delete_snapshot rejects it
        with 'not a clean partition drop'.
        """
        seq = self._make_seq(
            post_snapshots=[{
                "snapshot_id": 101,
                "parent_id": 100,
                "operation": "overwrite",
                "summary": {"spark.app.id": self.APP_ID, "added-data-files": "3"},
            }],
        )
        cutoff = _utc(2022, 6, 15)
        result = process_table(
            seq.mock, "glue_catalog", "db",
            "signal_samples", "sample_time", cutoff, self.APP_ID, dry_run=False,
        )
        assert result["ok"] is False
        assert "not a clean partition drop" in result["reason"], (
            f"Expected 'not a clean partition drop'; got {result['reason']!r}. "
            "Warning 1: a rewrite by our app must reach validate_delete_snapshot."
        )

    def test_validation_failure_records_snapshot_id_and_partition_count(self):
        """Warning 1 (cycle 2): when the job's DELETE commits a rewrite (overwrite),
        the failure path must record snapshot_id and the pre-delete partition count.

        Without this fix, process_table reported snapshot_id=None and partitions_deleted=0
        even when a commit had happened — giving the operator no actionable information.
        """
        seq = self._make_seq(
            post_snapshots=[{
                "snapshot_id": 202,
                "parent_id": 100,
                "operation": "overwrite",
                "summary": {
                    "spark.app.id": self.APP_ID,
                    "added-data-files": "1",
                    "deleted-data-files": "2",
                    "changed-partition-count": "1",
                },
            }],
            partition_count=3,
        )
        cutoff = _utc(2022, 6, 15)
        result = process_table(
            seq.mock, "glue_catalog", "cms_staging_fwe_lake",
            "signal_samples", "sample_time", cutoff, self.APP_ID, dry_run=False,
        )

        assert result["ok"] is False
        assert "not a clean partition drop" in result["reason"]
        assert result["snapshot_id"] == 202, (
            f"Expected snapshot_id=202 on failure; got {result['snapshot_id']!r}. "
            "Warning 1: snapshot_id must be recorded so the operator knows which commit to investigate."
        )
        assert result["partitions_deleted"] == 3, (
            f"Expected pre-delete partition count=3 on failure; got {result['partitions_deleted']!r}. "
            "Warning 1: pre-delete count gives the operator context on how many partitions were affected."
        )

    def test_no_pre_snapshot_first_run(self):
        """Table with no prior snapshots: pre_head_id=None; parent_id=None."""
        seq = _SequencedMockSpark(
            app_id=self.APP_ID,
            pre_head_id=None,
            pre_snapshot_ids=set(),
            post_snapshots=[_snap(1, None, "delete", self.APP_ID, "10", changed_partition_count="10")],
            partition_count=5,
        )
        cutoff = _utc(2022, 6, 15)
        result = process_table(
            seq.mock, "glue_catalog", "db",
            "signal_samples", "sample_time", cutoff, self.APP_ID, dry_run=False,
        )
        assert result["ok"] is True
        assert result["partitions_deleted"] == 10

    def test_delete_sql_references_correct_partition_col(self):
        """sample_errors uses received_time, not sample_time."""
        seq = self._make_seq()
        cutoff = _utc(2022, 6, 15)
        sql = build_delete_sql("glue_catalog", "db", "sample_errors", "received_time", cutoff)
        assert "received_time" in sql
        assert "sample_time" not in sql


# ---------------------------------------------------------------------------
# run_retention — full run with mock Spark + CloudWatch
# ---------------------------------------------------------------------------


class TestRunRetention:
    APP_ID = "application_55555_0001"

    def _make_spark(
        self,
        post_snapshots_per_table: Optional[list] = None,
        pre_head_id: int = 100,
        partition_count: int = 5,
    ) -> MagicMock:
        pre_ids = {pre_head_id} if pre_head_id is not None else set()
        if post_snapshots_per_table is None:
            post_snapshots_per_table = [
                _snap(101, pre_head_id, "delete", self.APP_ID, "5", changed_partition_count="5"),
            ]
        seq = _SequencedMockSpark(
            app_id=self.APP_ID,
            pre_head_id=pre_head_id,
            pre_snapshot_ids=pre_ids,
            post_snapshots=post_snapshots_per_table,
            partition_count=partition_count,
        )
        return seq.mock

    def _make_cw(self) -> MagicMock:
        return MagicMock()

    def test_run_retention_succeeds_all_tables(self):
        """All four tables processed, run_record reports success."""
        mock_spark = self._make_spark()
        mock_cw = self._make_cw()
        now = _utc(2024, 6, 15, 10, 0)

        record = run_retention(
            mock_spark, mock_cw,
            stage="staging",
            lake_bucket="cms-staging-fwe-lake-us-west-2-123",
            database="cms_staging_fwe_lake",
            retention_days=730,
            dry_run=False,
            now=now,
        )

        assert record["succeeded"] is True
        assert len(record["tables"]) == 4
        assert record["partitions_deleted_total"] > 0

    def test_run_retention_emits_partitions_deleted_per_table(self):
        """PartitionsDeleted is emitted once per table with correct dimensions."""
        mock_spark = self._make_spark(
            post_snapshots_per_table=[
                _snap(101, 100, "delete", self.APP_ID, deleted_data_files="4", changed_partition_count="4"),
            ]
        )
        mock_cw = self._make_cw()
        now = _utc(2024, 6, 15, 10, 0)

        run_retention(
            mock_spark, mock_cw,
            stage="staging",
            lake_bucket="bucket",
            database="cms_staging_fwe_lake",
            retention_days=730,
            now=now,
        )

        all_metric_names = []
        for c in mock_cw.put_metric_data.call_args_list:
            kwargs = c.kwargs if c.kwargs else {}
            for md in kwargs.get("MetricData", []):
                all_metric_names.append(md["MetricName"])

        assert all_metric_names.count("PartitionsDeleted") == 4
        assert "RunSucceeded" in all_metric_names

    def test_run_retention_emits_run_succeeded_1_on_success(self):
        """RunSucceeded=1 when all tables processed without error."""
        mock_spark = self._make_spark()
        mock_cw = self._make_cw()
        now = _utc(2024, 6, 15, 10, 0)

        run_retention(
            mock_spark, mock_cw,
            stage="staging",
            lake_bucket="bucket",
            database="db",
            retention_days=730,
            now=now,
        )

        all_calls = []
        for c in mock_cw.put_metric_data.call_args_list:
            kwargs = c.kwargs if c.kwargs else {}
            for md in kwargs.get("MetricData", []):
                all_calls.append((md["MetricName"], md["Value"], md.get("Dimensions", [])))

        run_succeeded = [(v, dims) for name, v, dims in all_calls if name == "RunSucceeded"]
        assert run_succeeded, "RunSucceeded metric not emitted"
        # Non-dry-run should not have DryRun dimension
        assert run_succeeded[-1][0] == 1.0
        dim_names = {d["Name"] for d in run_succeeded[-1][1]}
        assert "DryRun" not in dim_names, "Non-dry-run RunSucceeded must not carry DryRun dimension"

    def test_run_retention_emits_run_succeeded_0_on_failure(self):
        """RunSucceeded=0 when any table fails snapshot verification."""
        mock_spark = self._make_spark(
            post_snapshots_per_table=[_snap(101, 100, "delete", "other_app", "5")]
        )
        mock_cw = self._make_cw()
        now = _utc(2024, 6, 15, 10, 0)

        record = run_retention(
            mock_spark, mock_cw,
            stage="staging",
            lake_bucket="bucket",
            database="db",
            retention_days=730,
            now=now,
        )

        assert record["succeeded"] is False

        all_calls = []
        for c in mock_cw.put_metric_data.call_args_list:
            kwargs = c.kwargs if c.kwargs else {}
            for md in kwargs.get("MetricData", []):
                all_calls.append((md["MetricName"], md["Value"]))
        run_succeeded = [v for name, v in all_calls if name == "RunSucceeded"]
        assert run_succeeded[-1] == 0.0

    def test_dry_run_does_not_emit_partitions_deleted(self):
        """In dry-run mode, PartitionsDeleted is not emitted (no actual work done)."""
        mock_spark = self._make_spark()
        mock_cw = self._make_cw()
        now = _utc(2024, 6, 15, 10, 0)

        record = run_retention(
            mock_spark, mock_cw,
            stage="staging",
            lake_bucket="bucket",
            database="db",
            retention_days=730,
            dry_run=True,
            now=now,
        )

        assert record["succeeded"] is True
        all_metric_names = []
        for c in mock_cw.put_metric_data.call_args_list:
            kwargs = c.kwargs if c.kwargs else {}
            for md in kwargs.get("MetricData", []):
                all_metric_names.append(md["MetricName"])
        assert "PartitionsDeleted" not in all_metric_names

    def test_dry_run_emits_run_succeeded_with_dry_run_dimension(self):
        """Dry run emits RunSucceeded with DryRun=true dimension only.

        The missing-data alarm filters on Stage= dimension only, so a dry-run
        RunSucceeded won't prevent the alarm from firing when no real run occurred.
        """
        mock_spark = self._make_spark()
        mock_cw = self._make_cw()
        now = _utc(2024, 6, 15, 10, 0)

        run_retention(
            mock_spark, mock_cw,
            stage="staging",
            lake_bucket="bucket",
            database="db",
            retention_days=730,
            dry_run=True,
            now=now,
        )

        all_calls = []
        for c in mock_cw.put_metric_data.call_args_list:
            kwargs = c.kwargs if c.kwargs else {}
            for md in kwargs.get("MetricData", []):
                all_calls.append((md["MetricName"], md.get("Dimensions", [])))

        run_succeeded_dims = [dims for name, dims in all_calls if name == "RunSucceeded"]
        assert run_succeeded_dims, "RunSucceeded must be emitted even on dry run"
        dim_map = {d["Name"]: d["Value"] for d in run_succeeded_dims[-1]}
        assert dim_map.get("DryRun") == "true", (
            "Dry-run RunSucceeded must carry DryRun=true dimension so the missing-data alarm is not satisfied."
        )

    def test_run_retention_uses_default_metric_namespace(self):
        mock_spark = self._make_spark()
        mock_cw = self._make_cw()
        now = _utc(2024, 6, 15, 10, 0)

        run_retention(
            mock_spark, mock_cw,
            stage="prod",
            lake_bucket="bucket",
            database="db",
            retention_days=730,
            now=now,
        )

        namespaces = []
        for c in mock_cw.put_metric_data.call_args_list:
            kwargs = c.kwargs if c.kwargs else {}
            ns = kwargs.get("Namespace")
            if ns:
                namespaces.append(ns)
        assert all(ns == "cms/prod/fwe-lake/retention" for ns in namespaces), namespaces

    def test_run_retention_refuses_zero_retention_days(self):
        """retention_days=0 is refused (floor fires first for live-table default selection).

        Before F22.1 the guard came from cutoff_utc (requires >= 1); after F22.1 the
        live-table floor (>= 30) fires first, with the same end result: ValueError
        before any SQL.  The match checks the floor message.
        """
        mock_spark = self._make_spark()
        mock_cw = self._make_cw()
        now = _utc(2024, 6, 15, 10, 0)
        with pytest.raises(ValueError, match="30"):
            run_retention(
                mock_spark, mock_cw,
                stage="staging",
                lake_bucket="bucket",
                database="db",
                retention_days=0,
                now=now,
            )
        mock_spark.sql.assert_not_called()

    def test_value_error_emits_run_succeeded_zero(self):
        """Suggestion: ValueError path emits RunSucceeded=0 so the alarm fires."""
        mock_spark = self._make_spark()
        mock_cw = self._make_cw()
        now = _utc(2024, 6, 15, 10, 0)

        with pytest.raises(ValueError):
            run_retention(
                mock_spark, mock_cw,
                stage="staging",
                lake_bucket="bucket",
                database="db",
                retention_days=0,
                now=now,
            )

        all_calls = []
        for c in mock_cw.put_metric_data.call_args_list:
            kwargs = c.kwargs if c.kwargs else {}
            for md in kwargs.get("MetricData", []):
                all_calls.append((md["MetricName"], md["Value"]))
        run_succeeded = [v for name, v in all_calls if name == "RunSucceeded"]
        assert run_succeeded, "ValueError path must still emit RunSucceeded"
        assert run_succeeded[-1] == 0.0, (
            "ValueError path must emit RunSucceeded=0 so the missing-data alarm fires."
        )

    def test_run_record_logged_as_json(self):
        mock_spark = self._make_spark()
        mock_cw = self._make_cw()
        now = _utc(2024, 6, 15, 10, 0)

        record = run_retention(
            mock_spark, mock_cw,
            stage="staging",
            lake_bucket="bucket",
            database="db",
            retention_days=730,
            now=now,
        )

        dumped = json.dumps(record, default=str)
        loaded = json.loads(dumped)
        assert loaded["event"] == "retention_run"
        assert loaded["stage"] == "staging"
        assert "cutoff_utc" in loaded

    # --- Warning 3: run_retention dry-run passes dry_run correctly all the way down ---

    def test_run_retention_dry_run_no_non_read_statements(self):
        """Warning 3 / R2 mutation catch: run_retention(dry_run=True) must not issue
        any DELETE statement to Spark.

        Mutation R2: run_retention passes dry_run=False to process_table, so a
        dry run deletes.  This test catches it because DELETE FROM appears in the
        SQL call list.
        """
        # Use a tracking mock that records every SQL call
        sql_calls: list = []

        mock_spark = MagicMock()
        mock_spark.sparkContext.applicationId = self.APP_ID

        def _sql(query: str):
            sql_calls.append(query)
            m = MagicMock()
            if ".refs" in query and "name = 'main'" in query:
                m.collect.return_value = [SimpleNamespace(snapshot_id=100)]
            elif ".snapshots" in query and "ORDER BY committed_at ASC" not in query:
                m.collect.return_value = [SimpleNamespace(snapshot_id=100)]
            elif ".partitions" in query:
                m.collect.return_value = [SimpleNamespace(cnt=5)]
            else:
                m.collect.return_value = []
            return m

        mock_spark.sql.side_effect = _sql
        mock_cw = self._make_cw()
        now = _utc(2024, 6, 15, 10, 0)

        run_retention(
            mock_spark, mock_cw,
            stage="staging",
            lake_bucket="bucket",
            database="db",
            retention_days=730,
            dry_run=True,
            now=now,
        )

        delete_calls = [q for q in sql_calls if q.startswith("DELETE FROM")]
        assert not delete_calls, (
            f"run_retention(dry_run=True) must not issue any DELETE FROM. "
            f"Mutation R2: if run_retention passes dry_run=False to process_table, "
            f"a DELETE would appear here: {delete_calls}. "
            f"All SQL calls: {sql_calls}"
        )
        # R16 catch: every statement must start with SELECT (not CALL or any other DML)
        non_select = [q for q in sql_calls if not q.strip().upper().startswith("SELECT")]
        assert not non_select, (
            f"run_retention(dry_run=True) must only issue SELECT statements. "
            f"R16 catch: a dry run that issues CALL or other DML would appear here: {non_select}."
        )

    def test_exact_delete_sql_per_table_in_run_retention(self):
        """Warning 4 / R5, R6 catch: each table's DELETE uses the correct column and
        operator produced by build_delete_sql(catalog, db, table, TABLE_PARTITION_COL[table], cutoff).

        R5: DELETE always on ``sample_time`` → ``sample_errors`` gets the wrong column.
        R6: DELETE uses ``<=`` instead of ``<`` → not partition-aligned.

        Content is asserted directly (not via build_delete_sql) so both mutations are
        caught even if build_delete_sql itself were mutated.
        """
        sql_calls: list = []

        mock_spark = MagicMock()
        mock_spark.sparkContext.applicationId = self.APP_ID

        def _sql(q: str):
            sql_calls.append(q)
            m = MagicMock()
            if ".refs" in q and "name = 'main'" in q:
                m.collect.return_value = [SimpleNamespace(snapshot_id=100)]
            elif ".snapshots" in q and "ORDER BY committed_at ASC" not in q and "count" not in q.lower():
                m.collect.return_value = [SimpleNamespace(snapshot_id=100)]
            elif ".partitions" in q:
                m.collect.return_value = [SimpleNamespace(cnt=3)]
            elif ".snapshots" in q and "ORDER BY committed_at ASC" in q:
                m.collect.return_value = [
                    SimpleNamespace(
                        snapshot_id=101,
                        parent_id=100,
                        operation="delete",
                        summary={"spark.app.id": self.APP_ID, "changed-partition-count": "3"},
                    )
                ]
            else:
                m.collect.return_value = []
            return m

        mock_spark.sql.side_effect = _sql

        run_retention(
            mock_spark, MagicMock(),
            stage="staging",
            lake_bucket="bucket",
            database="cms_staging_fwe_lake",
            retention_days=730,
            now=_utc(2024, 6, 15, 10, 0),
        )

        # Assert SQL content directly (not via build_delete_sql, so the test fails even
        # if build_delete_sql itself were mutated).
        for table, col in TABLE_PARTITION_COL.items():
            delete_sqls = [
                q for q in sql_calls
                if q.strip().startswith("DELETE FROM") and f".{table} " in q
            ]
            assert delete_sqls, (
                f"Table {table!r}: no DELETE FROM found in sql_calls. "
                f"All calls: {sql_calls}"
            )
            sql = delete_sqls[0]

            # R5 catch: correct partition column in the predicate
            assert f" {col} < TIMESTAMP" in sql or f"{col}<" in sql or f"WHERE {col} " in sql, (
                f"Table {table!r}: expected column {col!r} in DELETE SQL.\n"
                f"  Got: {sql!r}\n"
                f"  R5 catch: sample_errors must use received_time, not sample_time."
            )
            # Stronger R5 check: the wrong column must NOT appear in the WHERE clause
            other_cols = [c for c in TABLE_PARTITION_COL.values() if c != col]
            for bad_col in other_cols:
                # Only flag if the bad column appears in a WHERE predicate context
                if f"WHERE {bad_col} " in sql:
                    raise AssertionError(
                        f"Table {table!r}: WHERE clause uses {bad_col!r} instead of {col!r}.\n"
                        f"  Got: {sql!r}\n"
                        f"  R5 catch: sample_errors must use received_time."
                    )

            # R6 catch: operator must be strict '<', not '<='
            assert " <= TIMESTAMP" not in sql, (
                f"Table {table!r}: found '<=' operator in DELETE SQL; must be strict '<'.\n"
                f"  Got: {sql!r}\n"
                f"  R6 catch: partition-aligned delete requires strict less-than."
            )
            assert " < TIMESTAMP" in sql, (
                f"Table {table!r}: strict '<' not found in DELETE SQL.\n"
                f"  Got: {sql!r}\n"
                f"  R6 catch: operator must be '<', not '<='."
            )


# ---------------------------------------------------------------------------
# exit_for_glue — Warning 2
# ---------------------------------------------------------------------------


class TestExitForGlue:
    """Warning 2: exit like ADP's exit_for_glue (no bare SystemExit(0)).

    Mirrors ADP ``platform-foundation/source/optional/cms_ingest/tests/test_projections.py:2410``.
    """

    def test_zero_does_not_raise(self):
        """Clean run: exit_for_glue(0) must return normally, not raise SystemExit.

        ADP measured that any SystemExit (including 0) is reported as FAILED
        by Glue 4.0's runscript.py (jr_a6b4a7fe…, 2026-10-05).
        """
        exit_for_glue(0)  # must not raise

    def test_non_zero_raises_system_exit(self):
        """Failed run: non-zero code raises SystemExit with that code."""
        with pytest.raises(SystemExit) as exc_info:
            exit_for_glue(1)
        assert exc_info.value.code == 1

    def test_code_3_raises(self):
        with pytest.raises(SystemExit) as exc_info:
            exit_for_glue(3)
        assert exc_info.value.code == 3

    def test_code_2_raises(self):
        with pytest.raises(SystemExit) as exc_info:
            exit_for_glue(2)
        assert exc_info.value.code == 2


# ---------------------------------------------------------------------------
# AST test: entry point uses exit_for_glue, no bare sys.exit — Warning 2
# ---------------------------------------------------------------------------


def _function_named(tree: ast.AST, name: str) -> Optional[ast.FunctionDef]:
    """Return the top-level function node with the given name."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    return None


def test_entry_point_ends_through_exit_for_glue_not_bare_sys_exit():
    """Warning 2 AST test: the ``if __name__ == '__main__':`` block calls
    ``exit_for_glue(main())``, not ``sys.exit(main())``.

    Mirrors ADP ``test_projections.py:2421-2440``.
    """
    source_path = Path(_rjmod.__file__)
    tree = ast.parse(source_path.read_text())

    main_blocks = [
        node for node in tree.body
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Compare)
        and isinstance(node.test.left, ast.Name)
        and node.test.left.id == "__name__"
    ]
    assert len(main_blocks) == 1, "Expected exactly one __name__ == '__main__' block"

    calls = [n for n in ast.walk(main_blocks[0]) if isinstance(n, ast.Call)]
    called = {ast.unparse(c.func) for c in calls}
    assert "exit_for_glue" in called, (
        f"__main__ block must call exit_for_glue; found calls: {called}"
    )
    assert "sys.exit" not in called, (
        "sys.exit must not be called directly in __main__ block; use exit_for_glue"
    )

    # Also assert no bare sys.exit anywhere outside of exit_for_glue
    exit_for_glue_node = _function_named(tree, "exit_for_glue")
    exit_for_glue_nodes = set(ast.walk(exit_for_glue_node)) if exit_for_glue_node else set()
    bare_sys_exits = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and ast.unparse(n.func) == "sys.exit"
        and n not in exit_for_glue_nodes
    ]
    assert not bare_sys_exits, (
        f"sys.exit may only be called from exit_for_glue. "
        f"Found {len(bare_sys_exits)} bare sys.exit call(s) outside exit_for_glue."
    )


# ---------------------------------------------------------------------------
# AST test: main() calls _apply_required_configs before getOrCreate() — Warning 3
# ---------------------------------------------------------------------------


def test_main_uses_apply_required_configs_before_get_or_create():
    """Warning 3 / R13 catch: ``main()`` must call ``.getOrCreate()`` on the return
    value of ``_apply_required_configs(...)`` and must not call ``conf.set`` anywhere.

    Mutation R13 reverts ``main()`` to call ``.getOrCreate()`` on the builder directly
    and then loop over ``REQUIRED_SPARK_CONFIGS`` calling ``spark.conf.set(key, val)``.
    This breaks the static-config guarantee (``AnalysisException`` at startup) but all
    unit tests pass because they never exercise ``main()``.

    Two AST checks:
    1. ``.getOrCreate()`` is called on the result of ``_apply_required_configs(...)``.
    2. The module contains no ``conf.set`` call.
    """
    source_path = Path(_rjmod.__file__)
    tree = ast.parse(source_path.read_text())

    main_fn = _function_named(tree, "main")
    assert main_fn is not None, "main() not found in module"

    # --- Check 1: .getOrCreate() is called on _apply_required_configs(...) ---
    get_or_create_calls = [
        node for node in ast.walk(main_fn)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "getOrCreate"
    ]
    assert get_or_create_calls, (
        "main() must call .getOrCreate(). "
        "R13 catch: reverted main() calls .getOrCreate() on the builder directly."
    )
    for gor_call in get_or_create_calls:
        receiver_src = ast.unparse(gor_call.func.value)
        assert "_apply_required_configs" in receiver_src, (
            f"main(): .getOrCreate() must be called on the result of _apply_required_configs(...), "
            f"got: {receiver_src!r}. "
            "R13 catch: reverted main() bypasses _apply_required_configs entirely."
        )

    # --- Check 2: no conf.set anywhere in the module ---
    conf_set_calls = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "set"
        and "conf" in ast.unparse(n.func.value).lower()
    ]
    assert not conf_set_calls, (
        f"Module must not call conf.set anywhere (static Spark configs must go through "
        f"SparkSession.builder.config() before getOrCreate()). "
        f"Found {len(conf_set_calls)} conf.set call(s): "
        f"{[ast.unparse(c) for c in conf_set_calls]}. "
        "R13 catch: reverted main() calls spark.conf.set(...) in a loop → AnalysisException at runtime."
    )


# ---------------------------------------------------------------------------
# Group 2 review cycle 3: exact statements, literal Spark settings
# ---------------------------------------------------------------------------
#
# Mutation log (cycle 3, architect; accepted under the user's third-cycle rule, decisions.md):
#   R17  process_table builds the DELETE with cutoff + 1 day  -> test_exact_statements_per_table_literal FAILS (caught)
#   R17b run_retention passes cutoff + 1 day to process_table -> test_exact_statements_per_table_literal FAILS (caught)
#   R23  io-impl in REQUIRED_SPARK_CONFIGS set to HadoopFileIO  -> test_required_spark_configs_literal_values FAILS (caught)
#   R22  UTC pin removed from REQUIRED_SPARK_CONFIGS            -> test_required_spark_configs_literal_values FAILS (caught)


def test_exact_statements_per_table_literal():
    """Every statement run_retention sends, as literals, for a fixed clock (2024-06-15, 730 days -> 2022-06-16)."""
    from services.fwe_lake.retention.retention_job import TABLE_PARTITION_COL as _COLS

    app = "application_55555_0001"
    calls = []

    def _sql(q):
        calls.append(q)
        m = MagicMock()
        if ".refs" in q:
            m.collect.return_value = [SimpleNamespace(snapshot_id=100)]
        elif ".partitions" in q:
            m.collect.return_value = [SimpleNamespace(cnt=3)]
        elif ".snapshots" in q and "ORDER BY" in q:
            m.collect.return_value = [SimpleNamespace(
                snapshot_id=101, parent_id=100, operation="delete",
                summary={"spark.app.id": app, "changed-partition-count": "3"})]
        elif ".snapshots" in q:
            m.collect.return_value = [SimpleNamespace(snapshot_id=100)]
        else:
            m.collect.return_value = []
        return m

    spark = MagicMock()
    spark.sparkContext.applicationId = app
    spark.sql.side_effect = _sql
    run_retention(spark, MagicMock(), stage="staging", lake_bucket="b", database="db",
                  retention_days=730, now=datetime(2024, 6, 15, 10, 0, tzinfo=timezone.utc))

    expected = []
    for table, col in _COLS.items():
        q = f"glue_catalog.db.{table}"
        expected += [
            f"SELECT snapshot_id FROM {q}.refs WHERE name = 'main'",
            f"SELECT snapshot_id FROM {q}.snapshots",
            f"SELECT count(1) AS cnt FROM {q}.partitions WHERE partition.{col}_day < DATE '2022-06-16'",
            f"DELETE FROM {q} WHERE {col} < TIMESTAMP '2022-06-16 00:00:00'",
            f"SELECT snapshot_id, parent_id, operation, summary FROM {q}.snapshots ORDER BY committed_at ASC",
        ]
    assert calls == expected


def test_required_spark_configs_literal_values():
    """T2.2 Accept: UTC session time zone and S3FileIO, asserted as literals, not against the dict itself."""
    assert REQUIRED_SPARK_CONFIGS["spark.sql.session.timeZone"] == "UTC"
    assert REQUIRED_SPARK_CONFIGS["spark.sql.catalog.glue_catalog.io-impl"] == "org.apache.iceberg.aws.s3.S3FileIO"
    assert REQUIRED_SPARK_CONFIGS["spark.sql.catalog.glue_catalog.catalog-impl"] == "org.apache.iceberg.aws.glue.GlueCatalog"
    assert REQUIRED_SPARK_CONFIGS["spark.sql.extensions"] == (
        "org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions"
    )


# ---------------------------------------------------------------------------
# _resolve_args validation — security review Group 2 Cycle 1 suggestions
# (T3.1 implementation: format validation for --database, --lake-bucket,
#  --metric-namespace; choices=("true","false") for --dry-run)
# ---------------------------------------------------------------------------


class TestResolveArgs:
    """Validate that _resolve_args rejects badly-formed arguments before Spark starts.

    Mutation log (security review Group 2 Cycle 1 — fold-in item 1):

    VA1. **Validation removed for --database** (remove the ``_DATABASE_RE.match`` check):
       Test: ``test_invalid_database_raises`` — ValueError not raised → FAIL.
       Catch: a path-traversal-like string ``cms/../other_db`` is accepted silently,
       and ``build_delete_sql`` would embed it unescaped in the SQL statement.

    VA2. **Validation removed for --lake-bucket** (remove the ``_BUCKET_NAME_RE.match`` check):
       Test: ``test_invalid_bucket_raises`` — ValueError not raised → FAIL.
       Catch: a string with spaces / special chars is accepted and becomes the
       Spark catalog warehouse URI.

    VA3. **choices removed for --dry-run** (revert to free-string lowercasing):
       Test: ``test_dry_run_typo_rejected`` — argparse no longer validates; ``"treu"``
       lowercases to ``"treu"`` which is NOT in ``("true","1","yes")``, so it resolves
       to False and silently runs real DELETEs. With ``choices=``, argparse raises
       SystemExit(2) before any comparison is reached → test checks for SystemExit.

    VA4. **choices removed for --metric-namespace** (remove ``_NAMESPACE_RE.match`` check):
       Test: ``test_invalid_metric_namespace_raises`` — ValueError not raised → FAIL.
    """

    @staticmethod
    def _resolve(extra: list[str]) -> "argparse.Namespace":
        from services.fwe_lake.retention.retention_job import _resolve_args
        base = ["--stage", "staging", "--lake-bucket", "cms-staging-fwe-lake-us-west-2-123456789012",
                "--database", "cms_staging_fwe_lake"]
        return _resolve_args(base + extra)

    # --- Valid inputs pass ---

    def test_valid_args_pass(self):
        """All valid args should parse without error."""
        from services.fwe_lake.retention.retention_job import _resolve_args
        args = _resolve_args([
            "--stage", "staging",
            "--lake-bucket", "cms-staging-fwe-lake-us-west-2-123456789012",
            "--database", "cms_staging_fwe_lake",
            "--retention-days", "730",
            "--dry-run", "false",
            "--metric-namespace", "cms/staging/fwe-lake/retention",
        ])
        assert args.stage == "staging"
        assert args.lake_bucket == "cms-staging-fwe-lake-us-west-2-123456789012"
        assert args.database == "cms_staging_fwe_lake"
        assert args.retention_days == 730
        assert args.dry_run is False
        assert args.metric_namespace == "cms/staging/fwe-lake/retention"

    def test_dry_run_true_converts_to_bool_true(self):
        """--dry-run true resolves to Python True."""
        args = self._resolve(["--dry-run", "true"])
        assert args.dry_run is True

    def test_dry_run_false_converts_to_bool_false(self):
        """--dry-run false (the default) resolves to Python False."""
        args = self._resolve([])
        assert args.dry_run is False

    def test_dry_run_default_is_false(self):
        """When --dry-run is omitted, it defaults to False (never silently no-op)."""
        args = self._resolve([])
        assert args.dry_run is False

    # --- --dry-run choices enforcement ---

    def test_dry_run_typo_rejected(self):
        """A typo like 'treu' must be an argparse error, not a silent False.

        Mutation VA3: if choices= is removed and free-string lowercasing is used,
        'treu'.lower() is 'treu', not in ('true','1','yes') → resolves to False
        and silently runs real DELETEs. With choices=, argparse raises SystemExit.
        """
        import sys
        from services.fwe_lake.retention.retention_job import _resolve_args
        import io
        with pytest.raises(SystemExit) as exc_info:
            _resolve_args([
                "--stage", "staging",
                "--lake-bucket", "cms-staging-fwe-lake-us-west-2-123456789012",
                "--database", "cms_staging_fwe_lake",
                "--dry-run", "treu",
            ])
        assert exc_info.value.code != 0  # non-zero exit = error

    def test_dry_run_yes_rejected(self):
        """'yes' was accepted by the old free-string logic but is rejected by choices=."""
        with pytest.raises(SystemExit) as exc_info:
            self._resolve(["--dry-run", "yes"])
        assert exc_info.value.code != 0

    def test_dry_run_one_rejected(self):
        """'1' was accepted by the old free-string logic but is rejected by choices=."""
        with pytest.raises(SystemExit) as exc_info:
            self._resolve(["--dry-run", "1"])
        assert exc_info.value.code != 0

    # --- --database validation (Mutation VA1) ---

    def test_valid_database_passes(self):
        """Standard underscore-separated Glue database names pass."""
        from services.fwe_lake.retention.retention_job import _resolve_args
        args = _resolve_args([
            "--stage", "staging",
            "--lake-bucket", "cms-staging-fwe-lake-us-west-2-123456789012",
            "--database", "cms_staging_fwe_lake",
        ])
        assert args.database == "cms_staging_fwe_lake"

    def test_invalid_database_raises(self):
        """Path-traversal and special chars in --database must raise ValueError.

        Mutation VA1: without validation, 'cms/../other_db' passes through to
        build_delete_sql() where it becomes 'DELETE FROM glue_catalog.cms/../other_db.signal_samples …'.
        """
        from services.fwe_lake.retention.retention_job import _resolve_args
        with pytest.raises(ValueError, match="--database must match"):
            _resolve_args([
                "--stage", "staging",
                "--lake-bucket", "cms-staging-fwe-lake-us-west-2-123456789012",
                "--database", "cms/../other_db",
            ])

    def test_database_with_hyphens_rejected(self):
        """Hyphens are not valid Glue database name chars."""
        from services.fwe_lake.retention.retention_job import _resolve_args
        with pytest.raises(ValueError, match="--database must match"):
            _resolve_args([
                "--stage", "staging",
                "--lake-bucket", "cms-staging-fwe-lake-us-west-2-123456789012",
                "--database", "cms-staging-fwe-lake",  # hyphens not allowed
            ])

    def test_database_with_semicolon_rejected(self):
        """SQL injection attempt via semicolon in database name is rejected."""
        from services.fwe_lake.retention.retention_job import _resolve_args
        with pytest.raises(ValueError, match="--database must match"):
            _resolve_args([
                "--stage", "staging",
                "--lake-bucket", "cms-staging-fwe-lake-us-west-2-123456789012",
                "--database", "cms_staging; DROP TABLE signal_samples; --",
            ])

    # --- --lake-bucket validation (Mutation VA2) ---

    def test_valid_bucket_name_passes(self):
        """Standard bucket name with hyphens passes."""
        from services.fwe_lake.retention.retention_job import _resolve_args
        args = _resolve_args([
            "--stage", "staging",
            "--lake-bucket", "cms-staging-fwe-lake-us-west-2-123456789012",
            "--database", "cms_staging_fwe_lake",
        ])
        assert args.lake_bucket == "cms-staging-fwe-lake-us-west-2-123456789012"

    def test_invalid_bucket_raises(self):
        """Bucket names with spaces or special chars must raise ValueError.

        Mutation VA2: without validation, 's3://evil-bucket' becomes the
        Spark catalog warehouse URI, re-directing the job to an attacker's bucket.
        """
        from services.fwe_lake.retention.retention_job import _resolve_args
        with pytest.raises(ValueError, match="--lake-bucket is not a valid"):
            _resolve_args([
                "--stage", "staging",
                "--lake-bucket", "not a bucket name!",
                "--database", "cms_staging_fwe_lake",
            ])

    def test_bucket_with_uppercase_rejected(self):
        """Uppercase letters are not valid S3 bucket name chars."""
        from services.fwe_lake.retention.retention_job import _resolve_args
        with pytest.raises(ValueError, match="--lake-bucket is not a valid"):
            _resolve_args([
                "--stage", "staging",
                "--lake-bucket", "CMS-Staging-FWELake",
                "--database", "cms_staging_fwe_lake",
            ])

    # --- --metric-namespace validation (Mutation VA4) ---

    def test_valid_metric_namespace_passes(self):
        """Standard slash-separated CloudWatch namespace passes."""
        args = self._resolve(["--metric-namespace", "cms/staging/fwe-lake/retention"])
        assert args.metric_namespace == "cms/staging/fwe-lake/retention"

    def test_missing_metric_namespace_uses_none(self):
        """Omitting --metric-namespace keeps it None (run_retention picks the default)."""
        args = self._resolve([])
        assert args.metric_namespace is None

    def test_invalid_metric_namespace_raises(self):
        """Namespaces with control chars or angle brackets must raise ValueError.

        Mutation VA4: without validation, '<script>' could reach a CloudWatch
        API call as a namespace string.
        """
        from services.fwe_lake.retention.retention_job import _resolve_args
        with pytest.raises(ValueError, match="--metric-namespace must match"):
            _resolve_args([
                "--stage", "staging",
                "--lake-bucket", "cms-staging-fwe-lake-us-west-2-123456789012",
                "--database", "cms_staging_fwe_lake",
                "--metric-namespace", "<injection>",
            ])


# ---------------------------------------------------------------------------
# F21.1: --tables selector and live-table floor
# F22.1: floor on effective selection, literal floor tests, subset run dimensions
# ---------------------------------------------------------------------------
#
# Mutation log (F21.1):
#
# F21.1-M1. **selftest allowed with live tables** (the guard
#   ``if _SELFTEST_TABLE in table_names and len(table_names) > 1: raise ValueError``
#   is removed):
#   Test: ``TestTableSelector.test_selftest_with_live_table_refused`` — ValueError not
#   raised when "selftest_retention,signal_samples" is passed → assertion fails.
#   Catch: without the guard, "--tables selftest_retention,signal_samples" parses
#   successfully; the test's ``pytest.raises(ValueError)`` block exits without
#   the expected exception → AssertionError.
#
# F21.1-M2. **floor removed** (the guard
#   ``if live_selected and args.retention_days < _LIVE_TABLE_MIN_RETENTION_DAYS: raise ValueError``
#   is removed):
#   Test: ``TestTableSelector.test_live_table_below_floor_refused`` — ValueError not
#   raised when "--retention-days 29" is combined with a live table → assertion fails.
#   Catch: without the floor guard, "--tables signal_samples --retention-days 29"
#   parses without error; the test fails because no exception is raised.
#
# F21.1-M3. **run_retention ignoring tables** (``effective_table_map`` always equals
#   ``TABLE_PARTITION_COL`` regardless of the ``tables`` argument):
#   Test: ``TestTableSelector.test_run_retention_processes_only_selftest`` — when
#   ``tables=["selftest_retention"]``, the result should have exactly one table entry
#   for "selftest_retention"; the mutant produces three entries for the live tables.
#   Catch: ``len(record["tables"]) == 1`` → 3 ≠ 1 → AssertionError.
#   Secondary catch: SQL calls for the three live tables appear when they should not.
#
# F22.1-MF1. **constant set to 2** (``_LIVE_TABLE_MIN_RETENTION_DAYS = 2``):
#   Test: ``test_live_table_min_retention_days_constant_is_30`` → asserts the
#   constant == 30 (literal) → fails.
#   Secondary catch: ``test_live_table_below_floor_refused_all_live_tables`` uses
#   literal "29" for below and literal "30" in match; under MF1 the floor fires for
#   retention_days < 2, so "--retention-days 29" is ACCEPTED → pytest.raises fails.
#
# F22.1-MF2. **floor skips location_samples** (guard uses
#   ``set(table_names) & {"signal_samples", "sample_errors"}`` omitting
#   ``location_samples``):
#   Test: ``test_live_table_below_floor_refused_all_live_tables`` parametrized over
#   all three live tables → location_samples case is not refused → fails.
#
# F22.1-MF3. **floor skipped for tables=None** (the ``if tables is None`` branch in
#   ``_validate_table_selection`` sets ``effective_live = set()``):
#   Test: ``test_no_tables_below_floor_refused`` → no ValueError for
#   "--retention-days 2" alone → pytest.raises fails.
#
# F22.1-MF4. **Tables dimension dropped from subset run** (the
#   ``if tables is not None: run_succeeded_dimensions.append(...)`` block is removed):
#   Test: ``test_run_retention_subset_emits_tables_dimension`` → no Tables in dims →
#   assertion fails.
#   Secondary catch: alarm-contract test in test_fwe_lake_alarm_contracts.py
#   ``TestSubsetRunDimsDontMatchAlarm.test_selftest_run_dimensions_dont_match_alarm``.


class TestTableSelector:
    """Tests for the ``--tables`` argument and the ``tables`` keyword of ``run_retention``.

    Covers F21.1 Accept criteria:
    - ``--tables`` selects a subset of tables; default = three live tables.
    - Allowed names: live tables + ``selftest_retention``.
    - ``selftest_retention`` may only be passed alone (Mutant M1 catch).
    - Unknown name, duplicate, or empty list → ValueError/argparse error.
    - Live table selected + retention_days < 30 → ValueError (Mutant M2 catch).
    - ``run_retention(tables=...)`` processes only those tables (Mutant M3 catch).
    """

    APP_ID = "application_selector_test"

    @staticmethod
    def _resolve(extra: list) -> "argparse.Namespace":
        """Call _resolve_args with the standard live-safe base args plus extras."""
        from services.fwe_lake.retention.retention_job import _resolve_args
        base = [
            "--stage", "staging",
            "--lake-bucket", "cms-staging-fwe-lake-us-west-2-123456789012",
            "--database", "cms_staging_fwe_lake",
        ]
        return _resolve_args(base + extra)

    # ---- Valid selections ----

    def test_no_tables_arg_gives_none(self):
        """When --tables is omitted, args.tables is None → backward-compatible default."""
        args = self._resolve([])
        assert args.tables is None

    def test_selftest_alone_accepted(self):
        """--tables selftest_retention is valid when alone."""
        args = self._resolve(["--tables", "selftest_retention"])
        assert args.tables == ["selftest_retention"]

    def test_live_table_alone_accepted(self):
        """A single live table with the default retention_days is valid."""
        args = self._resolve(["--tables", "signal_samples"])
        assert args.tables == ["signal_samples"]

    def test_multiple_live_tables_accepted(self):
        """Two live tables with adequate retention_days are accepted."""
        args = self._resolve(["--tables", "signal_samples,location_samples"])
        assert args.tables == ["signal_samples", "location_samples"]

    def test_selftest_with_low_retention_allowed(self):
        """selftest_retention with --retention-days 2 is allowed (no live tables selected)."""
        args = self._resolve(["--tables", "selftest_retention", "--retention-days", "2"])
        assert args.tables == ["selftest_retention"]
        assert args.retention_days == 2

    def test_live_table_at_floor_accepted(self):
        """retention_days == 30 (the floor) is exactly at the boundary.

        F22.1-W2: use the literal 30, not the constant, so MF1 is caught.
        """
        args = self._resolve(["--tables", "signal_samples",
                              "--retention-days", "30"])
        assert args.tables == ["signal_samples"]

    # ---- Refusals ----

    def test_selftest_with_live_table_refused(self):
        """selftest_retention may not be combined with any live table.

        Mutant M1: guard removed → no ValueError raised → test fails.
        """
        with pytest.raises(ValueError, match="selftest_retention"):
            self._resolve(["--tables", "selftest_retention,signal_samples"])

    def test_selftest_with_live_table_other_order_refused(self):
        """Order doesn't matter: live first, selftest second is also refused."""
        with pytest.raises(ValueError, match="selftest_retention"):
            self._resolve(["--tables", "signal_samples,selftest_retention"])

    def test_unknown_table_refused(self):
        """Unknown table name is a ValueError before Spark starts."""
        with pytest.raises(ValueError, match="unknown"):
            self._resolve(["--tables", "not_a_real_table"])

    def test_duplicate_table_refused(self):
        """Duplicate table name in the comma list is a ValueError."""
        with pytest.raises(ValueError, match="duplicate"):
            self._resolve(["--tables", "signal_samples,signal_samples"])

    def test_empty_string_refused(self):
        """An empty --tables value is a ValueError."""
        with pytest.raises(ValueError, match="empty"):
            self._resolve(["--tables", ""])

    def test_tables_help_names_all_live_tables(self):
        """--tables argparse help must name every live table in TABLE_PARTITION_COL.

        Explicitly asserts active_dtc_snapshots (G5F.3 W2 fix) in addition to
        iterating TABLE_PARTITION_COL, so the test fails even if TABLE_PARTITION_COL
        itself is mutated.  Mutation: drop active_dtc_snapshots from the help string
        (revert to old literal) → assertion on 'active_dtc_snapshots' fails.
        """
        import io
        import sys
        from services.fwe_lake.retention.retention_job import TABLE_PARTITION_COL, _resolve_args
        buf = io.StringIO()
        old_stdout = sys.stdout
        sys.stdout = buf
        try:
            with pytest.raises(SystemExit) as exc_info:
                _resolve_args(["--help"])
        finally:
            sys.stdout = old_stdout
        assert exc_info.value.code == 0
        help_text = buf.getvalue()
        # Explicit check for the new table (not covered by the TABLE_PARTITION_COL loop
        # if that dict is mutated).
        assert "active_dtc_snapshots" in help_text, (
            f"--tables help must name 'active_dtc_snapshots'; got:\n{help_text}"
        )
        for table in TABLE_PARTITION_COL:
            assert table in help_text, (
                f"--tables help must name {table!r}; got:\n{help_text}"
            )

    def test_live_table_below_floor_refused(self):
        """retention_days < 30 with any live table → ValueError.

        F22.1-W2: literal "29" for below and "30" in match so MF1 is caught.
        Mutant M2: floor guard removed → no ValueError raised → test fails.
        """
        with pytest.raises(ValueError, match="30"):
            self._resolve(["--tables", "signal_samples", "--retention-days", "29"])

    def test_live_table_retention_days_one_refused(self):
        """retention_days=1 with a live table is refused (well below the floor).

        F22.1-W2: literal "1" and match "30".
        """
        with pytest.raises(ValueError, match="30"):
            self._resolve(["--tables", "sample_errors", "--retention-days", "1"])

    # ---- run_retention tables parameter ----

    def _make_tracking_spark(self, app_id: str) -> tuple:
        """Return (mock_spark, sql_calls_list) for a tracking mock."""
        sql_calls: list = []

        mock_spark = MagicMock()
        mock_spark.sparkContext.applicationId = app_id

        def _sql(q: str):
            sql_calls.append(q)
            m = MagicMock()
            if ".refs" in q and "name = 'main'" in q:
                m.collect.return_value = [SimpleNamespace(snapshot_id=100)]
            elif ".partitions" in q:
                m.collect.return_value = [SimpleNamespace(cnt=1)]
            elif ".snapshots" in q and "ORDER BY committed_at ASC" in q:
                m.collect.return_value = [SimpleNamespace(
                    snapshot_id=101,
                    parent_id=100,
                    operation="delete",
                    summary={"spark.app.id": app_id, "changed-partition-count": "1"},
                )]
            elif ".snapshots" in q:
                m.collect.return_value = [SimpleNamespace(snapshot_id=100)]
            else:
                m.collect.return_value = []
            return m

        mock_spark.sql.side_effect = _sql
        return mock_spark, sql_calls

    def test_run_retention_processes_only_selftest(self):
        """run_retention(tables=["selftest_retention"]) processes only selftest_retention.

        Mutant M3: tables ignored (effective_table_map always = TABLE_PARTITION_COL) →
        processes all three live tables → len(record["tables"]) == 3 ≠ 1 → fails.
        Secondary catch: SQL for the three live tables would appear in sql_calls.
        """
        mock_spark, sql_calls = self._make_tracking_spark(self.APP_ID)
        mock_cw = MagicMock()

        record = run_retention(
            mock_spark, mock_cw,
            stage="staging",
            lake_bucket="bucket",
            database="cms_staging_fwe_lake",
            retention_days=2,  # allowed for selftest (no live tables selected)
            now=_utc(2024, 6, 15, 10, 0),
            tables=["selftest_retention"],
        )

        assert record["succeeded"] is True
        assert len(record["tables"]) == 1, (
            f"Expected 1 table entry for selftest_retention, got {len(record['tables'])}. "
            "Mutant M3: tables ignored → 3 live tables processed instead."
        )
        assert record["tables"][0]["table"] == "selftest_retention", (
            f"Expected table='selftest_retention', got {record['tables'][0]['table']!r}. "
            "Mutant M3: live tables processed instead of selftest."
        )

        for live_table in ("signal_samples", "location_samples", "sample_errors"):
            live_sql = [q for q in sql_calls if f".{live_table}" in q]
            assert not live_sql, (
                f"No SQL expected for live table {live_table!r} when "
                f"tables=['selftest_retention']. "
                f"Mutant M3 catch: found {live_sql}."
            )

    def test_run_retention_default_processes_three_live_tables(self):
        """run_retention with tables=None processes exactly the three live tables.

        This confirms backward compatibility: a run without --tables behaves exactly as
        before F21.1.
        """
        mock_spark, sql_calls = self._make_tracking_spark(self.APP_ID)
        mock_cw = MagicMock()

        record = run_retention(
            mock_spark, mock_cw,
            stage="staging",
            lake_bucket="bucket",
            database="cms_staging_fwe_lake",
            retention_days=730,
            now=_utc(2024, 6, 15, 10, 0),
            tables=None,
        )

        processed = {r["table"] for r in record["tables"]}
        assert processed == {"signal_samples", "location_samples", "sample_errors", "active_dtc_snapshots"}, (
            f"Default (tables=None) must process exactly the four live tables. "
            f"Got: {processed}"
        )
        assert len(record["tables"]) == 4

        # selftest must NOT appear in SQL for a default run
        selftest_sql = [q for q in sql_calls if "selftest_retention" in q]
        assert not selftest_sql, (
            f"selftest_retention must not appear in a default (tables=None) run: {selftest_sql}"
        )

    def test_run_retention_selftest_uses_sample_time_column(self):
        """selftest_retention uses sample_time (same as the two sample tables).

        This verifies _ALL_ALLOWED_TABLE_PARTITION_COL maps selftest_retention → sample_time.
        """
        from services.fwe_lake.retention.retention_job import _ALL_ALLOWED_TABLE_PARTITION_COL
        assert _ALL_ALLOWED_TABLE_PARTITION_COL["selftest_retention"] == "sample_time"

        mock_spark, sql_calls = self._make_tracking_spark(self.APP_ID)
        run_retention(
            mock_spark, MagicMock(),
            stage="staging",
            lake_bucket="bucket",
            database="db",
            retention_days=2,
            now=_utc(2024, 6, 15, 10, 0),
            tables=["selftest_retention"],
        )

        delete_sqls = [q for q in sql_calls if q.strip().startswith("DELETE FROM")]
        assert delete_sqls, "Expected at least one DELETE FROM for selftest_retention"
        delete_sql = delete_sqls[0]
        assert "sample_time" in delete_sql, (
            f"selftest_retention's DELETE must use sample_time column, got: {delete_sql!r}"
        )
        assert "selftest_retention" in delete_sql, (
            f"DELETE must target selftest_retention table, got: {delete_sql!r}"
        )

# ---------------------------------------------------------------------------
# F22.1 — W1, W2, W5 tests (floor on effective selection, literals, dimensions)
# ---------------------------------------------------------------------------


class TestFloorAndDimensions:
    """F22.1: floor on effective selection (W1), literal floor values (W2),
    Tables dimension on subset runs (W5), shared validation function (Suggestion).
    """

    @staticmethod
    def _resolve(extra: list) -> "argparse.Namespace":
        """Call _resolve_args with the standard live-safe base args plus extras."""
        from services.fwe_lake.retention.retention_job import _resolve_args
        base = [
            "--stage", "staging",
            "--lake-bucket", "cms-staging-fwe-lake-us-west-2-123456789012",
            "--database", "cms_staging_fwe_lake",
        ]
        return _resolve_args(base + extra)

    # ---- W2: literal constant value ----

    def test_live_table_min_retention_days_constant_is_30(self):
        """The floor constant must be exactly 30, not any other value.

        F22.1-MF1 (constant set to 2): this assertion fails directly.
        Secondary MF1 catch: all literal-29 / literal-30 tests below rely on the
        constant being 30; under MF1 those tests would instead catch the wrong guard
        threshold, but this test is the clearest signal.
        """
        assert _LIVE_TABLE_MIN_RETENTION_DAYS == 30, (
            f"_LIVE_TABLE_MIN_RETENTION_DAYS must be 30; got "
            f"{_LIVE_TABLE_MIN_RETENTION_DAYS}. "
            "MF1 mutation: constant set to 2 → floor allows retention_days=2 on live "
            "tables → data deleted."
        )

    # ---- W2: parametrized literal-value tests over all three live tables ----

    @pytest.mark.parametrize("table", ["signal_samples", "location_samples", "sample_errors", "active_dtc_snapshots"])
    def test_live_table_below_floor_refused_all_live_tables(self, table):
        """retention_days=29 (literal) refused for each live table.

        F22.1-MF1 catch: under ``_LIVE_TABLE_MIN_RETENTION_DAYS = 2``, 29 >= 2 → no
        ValueError → pytest.raises fails.
        F22.1-MF2 catch: floor skips location_samples → that parametrized case is
        accepted → pytest.raises fails.
        """
        with pytest.raises(ValueError, match="30"):
            self._resolve(["--tables", table, "--retention-days", "29"])

    @pytest.mark.parametrize("table", ["signal_samples", "location_samples", "sample_errors", "active_dtc_snapshots"])
    def test_live_table_retention_days_two_refused(self, table):
        """retention_days=2 (literal) refused for each live table.

        Second literal point: ensures the floor is not somehow mis-applied only
        at the 29/30 boundary.
        """
        with pytest.raises(ValueError, match="30"):
            self._resolve(["--tables", table, "--retention-days", "2"])

    @pytest.mark.parametrize("table", ["signal_samples", "location_samples", "sample_errors", "active_dtc_snapshots"])
    def test_live_table_at_floor_accepted_all_live_tables(self, table):
        """retention_days=30 (literal floor) is accepted for each live table."""
        args = self._resolve(["--tables", table, "--retention-days", "30"])
        assert args.tables == [table]
        assert args.retention_days == 30

    # ---- W1: floor applies when --tables is absent ----

    def test_no_tables_below_floor_refused(self):
        """--retention-days 2 alone (no --tables) must be refused.

        F22.1-W1 and F22.1-MF3 catch: when ``_validate_table_selection`` uses
        ``effective_live = set()`` for the None path (instead of all live tables),
        no ValueError is raised → pytest.raises fails.
        """
        with pytest.raises(ValueError, match="30"):
            self._resolve(["--retention-days", "2"])

    def test_no_tables_at_floor_accepted(self):
        """Default selection (tables=None) with retention_days=30 is accepted."""
        args = self._resolve(["--retention-days", "30"])
        assert args.tables is None
        assert args.retention_days == 30

    def test_mistyped_table_arg_below_floor_refused(self):
        """--table-names (mistyped, dropped by parse_known_args) with low retention is refused.

        parse_known_args silently drops --table-names since only --tables is registered.
        tables stays None → effective selection = all three live tables → floor fires.
        F22.1-W1: before this fix, the floor only applied inside 'if args.tables is not
        None', so this case slipped through.
        """
        with pytest.raises(ValueError, match="30"):
            self._resolve(["--table-names", "selftest_retention", "--retention-days", "2"])

    def test_scheduled_run_730_unaffected(self):
        """The scheduled run (default args, 730 days) must still be accepted."""
        args = self._resolve([])
        assert args.tables is None
        assert args.retention_days == 730

    # ---- W5: Tables dimension on subset runs ----

    APP_ID = "application_f22_dim_test"

    def _make_tracking_spark(self, app_id: str) -> tuple:
        """Return (mock_spark, sql_calls_list)."""
        sql_calls: list = []
        mock_spark = MagicMock()
        mock_spark.sparkContext.applicationId = app_id

        def _sql(q: str):
            sql_calls.append(q)
            m = MagicMock()
            if ".refs" in q and "name = 'main'" in q:
                m.collect.return_value = [SimpleNamespace(snapshot_id=100)]
            elif ".partitions" in q:
                m.collect.return_value = [SimpleNamespace(cnt=1)]
            elif ".snapshots" in q and "ORDER BY committed_at ASC" in q:
                m.collect.return_value = [SimpleNamespace(
                    snapshot_id=101, parent_id=100, operation="delete",
                    summary={"spark.app.id": app_id, "changed-partition-count": "1"},
                )]
            elif ".snapshots" in q:
                m.collect.return_value = [SimpleNamespace(snapshot_id=100)]
            else:
                m.collect.return_value = []
            return m

        mock_spark.sql.side_effect = _sql
        return mock_spark, sql_calls

    def test_run_retention_subset_emits_tables_dimension(self):
        """run_retention(tables=['selftest_retention']) emits a Tables= dimension.

        F22.1-W5 and F22.1-MF4 catch: Tables dimension dropped → no Tables in the
        emitted RunSucceeded dims → assertion fails.
        """
        mock_spark, _ = self._make_tracking_spark(self.APP_ID)
        mock_cw = MagicMock()

        run_retention(
            mock_spark, mock_cw,
            stage="staging",
            lake_bucket="bucket",
            database="db",
            retention_days=2,
            tables=["selftest_retention"],
            now=_utc(2024, 6, 15, 10, 0),
        )

        succeeded_dims: list[dict] | None = None
        for call in mock_cw.put_metric_data.call_args_list:
            kwargs = call.kwargs if call.kwargs else {}
            for md in kwargs.get("MetricData", []):
                if md["MetricName"] == "RunSucceeded":
                    dims = md.get("Dimensions", [])
                    # Non-dry selftest run: no DryRun dimension.
                    if not any(d["Name"] == "DryRun" for d in dims):
                        succeeded_dims = dims

        assert succeeded_dims is not None, "run_retention must emit RunSucceeded"
        dims_map = {d["Name"]: d["Value"] for d in succeeded_dims}
        assert dims_map.get("Tables") == "selftest_retention", (
            f"Subset run must emit Tables=selftest_retention; got dims: {dims_map!r}. "
            "MF4: Tables dimension dropped → selftest run falsely counted as daily run."
        )

    def test_run_retention_default_no_tables_dimension(self):
        """Default run (tables=None) must NOT emit a Tables dimension.

        Only a full default run contributes to the missing-data alarm's Stage= series.
        If Tables were added unconditionally, the alarm would never see matching data.
        """
        mock_spark, _ = self._make_tracking_spark(self.APP_ID)
        mock_cw = MagicMock()

        run_retention(
            mock_spark, mock_cw,
            stage="staging",
            lake_bucket="bucket",
            database="db",
            retention_days=730,
            tables=None,
            now=_utc(2024, 6, 15, 10, 0),
        )

        for call in mock_cw.put_metric_data.call_args_list:
            kwargs = call.kwargs if call.kwargs else {}
            for md in kwargs.get("MetricData", []):
                if md["MetricName"] == "RunSucceeded":
                    dims = md.get("Dimensions", [])
                    names = {d["Name"] for d in dims}
                    assert "Tables" not in names, (
                        f"Default run must not emit a Tables dimension; got dims: {dims!r}"
                    )

    def test_run_retention_subset_multiple_tables_dimension(self):
        """run_retention(tables=['signal_samples','sample_errors']) emits Tables with both."""
        mock_spark, _ = self._make_tracking_spark(self.APP_ID)
        mock_cw = MagicMock()

        run_retention(
            mock_spark, mock_cw,
            stage="staging",
            lake_bucket="bucket",
            database="db",
            retention_days=730,
            tables=["signal_samples", "sample_errors"],
            now=_utc(2024, 6, 15, 10, 0),
        )

        tables_dim_value: str | None = None
        for call in mock_cw.put_metric_data.call_args_list:
            kwargs = call.kwargs if call.kwargs else {}
            for md in kwargs.get("MetricData", []):
                if md["MetricName"] == "RunSucceeded":
                    dims = md.get("Dimensions", [])
                    if not any(d["Name"] == "DryRun" for d in dims):
                        for d in dims:
                            if d["Name"] == "Tables":
                                tables_dim_value = d["Value"]

        assert tables_dim_value is not None, (
            "Subset run with two tables must emit Tables dimension"
        )
        assert set(tables_dim_value.split(",")) == {"signal_samples", "sample_errors"}, (
            f"Tables dimension must list both tables; got {tables_dim_value!r}"
        )

    # ---- Suggestion: shared validation in run_retention ----

    def test_run_retention_validates_unknown_table_name(self):
        """run_retention raises ValueError for unknown table names.

        Before F22.1 this raised KeyError (from _ALL_ALLOWED_TABLE_PARTITION_COL[t]).
        After F22.1 _validate_table_selection raises ValueError before any metric.
        """
        mock_spark, _ = self._make_tracking_spark(self.APP_ID)
        mock_cw = MagicMock()

        with pytest.raises(ValueError, match="[Uu]nknown"):
            run_retention(
                mock_spark, mock_cw,
                stage="staging",
                lake_bucket="bucket",
                database="db",
                retention_days=730,
                tables=["not_a_real_table"],
                now=_utc(2024, 6, 15, 10, 0),
            )

        # RunSucceeded=0 is emitted so the alarm fires on this error too.
        succeeded_zero = []
        for call in mock_cw.put_metric_data.call_args_list:
            for md in (call.kwargs or {}).get("MetricData", []):
                if md["MetricName"] == "RunSucceeded" and md.get("Value") == 0.0:
                    succeeded_zero.append(md)
        assert succeeded_zero, (
            "An unknown-table ValueError must still emit RunSucceeded=0 so the alarm fires."
        )

    def test_run_retention_validates_live_table_floor_directly(self):
        """run_retention raises ValueError when called with live tables + low retention_days.

        Covers the direct-call path (_resolve_args not in the picture).
        """
        mock_spark, _ = self._make_tracking_spark(self.APP_ID)
        mock_cw = MagicMock()

        with pytest.raises(ValueError, match="30"):
            run_retention(
                mock_spark, mock_cw,
                stage="staging",
                lake_bucket="bucket",
                database="db",
                retention_days=2,
                tables=["signal_samples"],  # live table, below floor
                now=_utc(2024, 6, 15, 10, 0),
            )

    def test_run_retention_empty_tables_refused_before_metric(self):
        """run_retention(tables=[]) raises ValueError before any metric is emitted.

        Suggestion: empty-list check moved into _validate_table_selection so the
        direct-call path (no _resolve_args) is also protected.
        Previously tables=[] passed validation, processed nothing, then failed
        at PutMetricData with ParamValidationError (empty Tables dimension).
        """
        mock_spark, _ = self._make_tracking_spark(self.APP_ID)
        mock_cw = MagicMock()

        with pytest.raises(ValueError, match="[Ee]mpty|empty"):
            run_retention(
                mock_spark, mock_cw,
                stage="staging",
                lake_bucket="bucket",
                database="db",
                retention_days=730,
                tables=[],
                now=_utc(2024, 6, 15, 10, 0),
            )

        # RunSucceeded=0 is emitted so the alarm fires on this validation error too.
        succeeded_zero = []
        for c in mock_cw.put_metric_data.call_args_list:
            for md in (c.kwargs or {}).get("MetricData", []):
                if md["MetricName"] == "RunSucceeded" and md.get("Value") == 0.0:
                    succeeded_zero.append(md)
        assert succeeded_zero, (
            "An empty-tables ValueError must still emit RunSucceeded=0 so the alarm fires."
        )

    def test_run_retention_selftest_with_live_table_refused_before_metric(self):
        """run_retention(tables=['selftest_retention', 'signal_samples']) raises ValueError.

        Suggestion: selftest-alone enforcement moved into _validate_table_selection
        so the direct-call path is protected and no metric is emitted.
        """
        mock_spark, _ = self._make_tracking_spark(self.APP_ID)
        mock_cw = MagicMock()

        with pytest.raises(ValueError, match="selftest_retention"):
            run_retention(
                mock_spark, mock_cw,
                stage="staging",
                lake_bucket="bucket",
                database="db",
                retention_days=730,
                tables=["selftest_retention", "signal_samples"],
                now=_utc(2024, 6, 15, 10, 0),
            )

        # RunSucceeded=0 is emitted so the alarm fires on this validation error too.
        succeeded_zero = []
        for c in mock_cw.put_metric_data.call_args_list:
            for md in (c.kwargs or {}).get("MetricData", []):
                if md["MetricName"] == "RunSucceeded" and md.get("Value") == 0.0:
                    succeeded_zero.append(md)
        assert succeeded_zero, (
            "A selftest-with-others ValueError must still emit RunSucceeded=0 so the alarm fires."
        )

# ---------------------------------------------------------------------------
# G5F.3 — active_dtc_snapshots added to retention job
# ---------------------------------------------------------------------------


class TestActiveDtcSnapshotsRetention:
    """G5F.3: active_dtc_snapshots (partitioned by snapshot_time) is covered by
    the retention job.

    Mutants required by brief:
    - table left out of the default --tables: caught by test_table_partition_col_exact
    - partition column ``sample_time`` for active_dtc_snapshots: caught by
      test_active_dtc_snapshots_uses_snapshot_time_in_delete_sql
    """

    APP_ID = "application_g5f3"

    @staticmethod
    def _make_tracking_spark(app_id: str):
        sql_calls: list = []
        mock_spark = MagicMock()
        mock_spark.sparkContext.applicationId = app_id

        def _sql(q: str):
            sql_calls.append(q)
            m = MagicMock()
            if ".refs" in q and "name = 'main'" in q:
                m.collect.return_value = [SimpleNamespace(snapshot_id=100)]
            elif ".snapshots" in q and "ORDER BY committed_at ASC" not in q and "count" not in q.lower():
                m.collect.return_value = [SimpleNamespace(snapshot_id=100)]
            elif ".partitions" in q:
                m.collect.return_value = [SimpleNamespace(cnt=3)]
            elif ".snapshots" in q and "ORDER BY committed_at ASC" in q:
                m.collect.return_value = [
                    SimpleNamespace(
                        snapshot_id=101,
                        parent_id=100,
                        operation="delete",
                        summary={"spark.app.id": app_id, "changed-partition-count": "3"},
                    )
                ]
            else:
                m.collect.return_value = []
            return m

        mock_spark.sql.side_effect = _sql
        return mock_spark, sql_calls

    def test_table_partition_col_exact(self):
        """TABLE_PARTITION_COL must equal exactly the four live-table entries.

        G5F.3 MUT-1 catch: active_dtc_snapshots left out → dict is missing the key
        → this == assertion fails.
        """
        expected = {
            "signal_samples": "sample_time",
            "location_samples": "sample_time",
            "sample_errors": "received_time",
            "active_dtc_snapshots": "snapshot_time",
        }
        assert TABLE_PARTITION_COL == expected, (
            f"TABLE_PARTITION_COL mismatch.\n"
            f"  expected: {expected}\n"
            f"  got:      {dict(TABLE_PARTITION_COL)}\n"
            "G5F.3 MUT-1: active_dtc_snapshots absent → table grows without limit."
        )

    def test_all_allowed_table_partition_col_exact(self):
        """_ALL_ALLOWED_TABLE_PARTITION_COL must include active_dtc_snapshots (live) and
        selftest_retention.
        """
        expected = {
            "signal_samples": "sample_time",
            "location_samples": "sample_time",
            "sample_errors": "received_time",
            "active_dtc_snapshots": "snapshot_time",
            "selftest_retention": "sample_time",
        }
        assert _ALL_ALLOWED_TABLE_PARTITION_COL == expected, (
            f"_ALL_ALLOWED_TABLE_PARTITION_COL mismatch.\n"
            f"  expected: {expected}\n"
            f"  got:      {dict(_ALL_ALLOWED_TABLE_PARTITION_COL)}"
        )

    def test_active_dtc_snapshots_uses_snapshot_time_in_delete_sql(self):
        """active_dtc_snapshots's DELETE SQL uses snapshot_time, not sample_time.

        G5F.3 MUT-2 catch: partition column set to sample_time for this table →
        DELETE SQL contains sample_time instead of snapshot_time → assertion fails.
        """
        mock_spark, sql_calls = self._make_tracking_spark(self.APP_ID)
        run_retention(
            mock_spark, MagicMock(),
            stage="staging",
            lake_bucket="bucket",
            database="cms_staging_fwe_lake",
            retention_days=730,
            now=_utc(2024, 6, 15, 10, 0),
            tables=["active_dtc_snapshots"],
        )

        delete_sqls = [q for q in sql_calls if q.strip().startswith("DELETE FROM") and "active_dtc_snapshots" in q]
        assert delete_sqls, (
            "No DELETE FROM found for active_dtc_snapshots. "
            f"All SQL calls: {sql_calls}"
        )
        sql = delete_sqls[0]
        assert "snapshot_time" in sql, (
            f"active_dtc_snapshots DELETE must use snapshot_time column; got: {sql!r}\n"
            "G5F.3 MUT-2: sample_time used instead → wrong partitions deleted."
        )
        assert "sample_time" not in sql, (
            f"active_dtc_snapshots DELETE must NOT use sample_time; got: {sql!r}\n"
            "G5F.3 MUT-2: sample_time is the wrong column for active_dtc_snapshots."
        )

    def test_active_dtc_snapshots_in_default_run(self):
        """tables=None includes active_dtc_snapshots in the default run.

        G5F.3 MUT-1 (default-list variant): removing the entry from TABLE_PARTITION_COL
        means tables=None skips it → this assert fires.
        """
        mock_spark, sql_calls = self._make_tracking_spark(self.APP_ID)
        record = run_retention(
            mock_spark, MagicMock(),
            stage="staging",
            lake_bucket="bucket",
            database="cms_staging_fwe_lake",
            retention_days=730,
            now=_utc(2024, 6, 15, 10, 0),
            tables=None,
        )
        processed = {r["table"] for r in record["tables"]}
        assert "active_dtc_snapshots" in processed, (
            f"active_dtc_snapshots must be in the default (tables=None) run; "
            f"got: {processed}"
        )

    def test_unknown_table_still_refused(self):
        """An unknown table name is still rejected (unchanged behaviour)."""
        mock_spark, _ = self._make_tracking_spark(self.APP_ID)
        with pytest.raises(ValueError, match="Unknown"):
            run_retention(
                mock_spark, MagicMock(),
                stage="staging",
                lake_bucket="bucket",
                database="db",
                retention_days=730,
                now=_utc(2024, 6, 15, 10, 0),
                tables=["not_a_real_table"],
            )

    def test_selftest_alone_still_accepted(self):
        """selftest_retention alone is still accepted (unchanged behaviour)."""
        mock_spark, sql_calls = self._make_tracking_spark(self.APP_ID)
        # retention_days=2 is allowed for selftest only
        run_retention(
            mock_spark, MagicMock(),
            stage="staging",
            lake_bucket="bucket",
            database="db",
            retention_days=2,
            now=_utc(2024, 6, 15, 10, 0),
            tables=["selftest_retention"],
        )
        # selftest must appear in SQL, live tables must not
        selftest_sqls = [q for q in sql_calls if "selftest_retention" in q]
        assert selftest_sqls, "Expected SQL for selftest_retention"
        for live in ("signal_samples", "location_samples", "sample_errors", "active_dtc_snapshots"):
            live_sqls = [q for q in sql_calls if f".{live} " in q or f".{live}\n" in q]
            assert not live_sqls, (
                f"selftest-alone run must not touch live table {live!r}; found: {live_sqls}"
            )
