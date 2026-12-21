"""Tests for services/vehicle_snapshot/job.py (task 4.1, stage 2).

Tests:
  1. DDB scan follows LastEvaluatedKey paging (managed cars).
  2. Athena NextToken followed to completion; lost cursor hits max_rows cap.
  3. One StartQueryExecution call per ADP product reader call.
  4. No VIN appears in any QueryString.
  5. ExecutionParameters set; the as_of date not interpolated into the SQL.
  6. Failed read → that value null not 0.
  7. UnprocessedItems from BatchWriteItem retried.
  8. A run that writes 0 cars raises so the alarm fires.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest

from services.vehicle_snapshot import job


# ── shared fakes ─────────────────────────────────────────────────────────────

class _FakeTable:
    """DDB resource Table: two pages when two_pages=True, otherwise one."""
    _CAR = lambda vid, vin: {  # noqa: E731
        "vehicleId": vid, "vin": vin,
        "startingFacts": {
            "startOdometerMi": Decimal("1000"),
            "inServiceDate": "2025-01-01",
            "batteryCapacityKwh": Decimal("100"),
            "batteryStartSohPct": Decimal("100"),
        },
    }
    CARS = [_CAR("VEH-001", "MRDN001"), _CAR("VEH-002", "MRDN002")]

    def __init__(self, two_pages: bool = False) -> None:
        self._two_pages = two_pages

    def scan(self, **kw: Any) -> dict:
        has_start = "ExclusiveStartKey" in kw
        if self._two_pages and not has_start:
            return {"Items": self.CARS[:1],
                    "LastEvaluatedKey": {"vehicleId": "VEH-001"}}
        return {"Items": self.CARS[1:] if self._two_pages else self.CARS}


# ── item 1: DDB paging ────────────────────────────────────────────────────────

class TestManagedCarsPaging:
    def test_two_pages_all_returned(self):
        """scan_managed_cars follows LastEvaluatedKey across two pages."""
        cars = job.scan_managed_cars(_FakeTable(two_pages=True))
        assert len(cars) == 2
        assert {c["vehicleId"] for c in cars} == {"VEH-001", "VEH-002"}

    def test_single_page(self):
        """scan_managed_cars works with no LastEvaluatedKey."""
        cars = job.scan_managed_cars(_FakeTable(two_pages=False))
        assert len(cars) == 2


# ── shared Athena fake ────────────────────────────────────────────────────────

class _FakeAthena:
    """Records start_query_execution calls; serves paginated results."""

    def __init__(self, *, rows: list = None, cols: list = None,
                 page_size: int = 1, always_next: bool = False) -> None:
        self.calls: list[dict] = []
        self._rows = rows or []
        self._cols = cols or ["vin", "usage_date", "miles_driven"]
        self._page_size = page_size
        self._always_next = always_next

    def start_query_execution(self, **kw: Any) -> dict:
        self.calls.append(kw)
        return {"QueryExecutionId": "0"}

    def get_query_execution(self, QueryExecutionId: str) -> dict:
        return {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}

    def get_query_results(self, QueryExecutionId: str = "0",
                          MaxResults: int = 1000,
                          NextToken: str | None = None) -> dict:
        start = int(NextToken or 0)
        page = self._rows[start:start + self._page_size]
        header = [{"Data": [{"VarCharValue": c} for c in self._cols]}]
        data = [{"Data": [{"VarCharValue": str(v)} for v in r]} for r in page]
        out: dict[str, Any] = {"ResultSet": {"Rows": (header if not start else []) + data}}
        end = start + len(page)
        if self._always_next or end < len(self._rows):
            out["NextToken"] = str(end)
        return out

    def stop_query_execution(self, **_kw: Any) -> dict:
        return {}


def _daily_athena(n: int = 2, **kw: Any) -> _FakeAthena:
    # aggregated monthly format: {vin, usage_month, month_miles} — one row per (vin, month)
    rows = [["MRDN00" + str(i), f"2026-10-01", f"100.{i}"]
            for i in range(1, n + 1)]
    return _FakeAthena(rows=rows, cols=["vin", "usage_month", "month_miles"], **kw)


# ── items 2-5: Athena readers ─────────────────────────────────────────────────

# _ATHENA_KWARGS removed (item 11): tests re-pointed to SQL builders or _run_adp_batch.
# _BATCH_KWARGS (below) is still used for _run_adp_batch tests.


def _empty_adp_batch(*, failed_keys: tuple = (), managed_vins: list | None = None) -> tuple:
    """Fake ADP batch: all 7 products succeed with zero rows, unless in failed_keys.

    managed_vins defaults to the two default test VINs (MRDN001, MRDN002) from _FakeTable.
    Pass managed_vins explicitly for W4-specific tests.
    """
    raw: dict = {k: [] for k in job._ADP_KEYS}
    raw["managed_vins"] = managed_vins if managed_vins is not None else [
        {"vin": "MRDN001"}, {"vin": "MRDN002"},
    ]
    failed: dict = {}
    for k in failed_keys:
        raw[k] = None
        failed[k] = True
    return raw, failed


def _empty_readers() -> dict:
    """Non-ADP readers returning [] (success). avx_actions takes fleet_ids."""
    return {
        "avx_actions": (lambda fleet_ids: []),
        "dms_ros": (lambda: []),
        "cms_svc_history": (lambda: []),
    }


class TestAthenaPaging:
    def test_next_token_followed(self):
        """_run_adp_batch follows NextToken pages to collect all rows per product."""
        a = _FakeAthena(rows=[["MRDN001", "100.0", "2026-10-22"],
                               ["MRDN002", "200.0", "2026-10-22"],
                               ["MRDN003", "300.0", "2026-10-22"]],
                         cols=["vin", "total_miles", "last_date"], page_size=1)
        raw, _ = job._run_adp_batch(athena=a, **_BATCH_KWARGS)
        assert raw["daily_usage"] is not None and len(raw["daily_usage"]) == 3

    def test_lost_cursor_fails_fast(self):
        """Athena that never stops (always_next=True) hits the max_rows cap → failed read."""
        a = _FakeAthena(rows=[["MRDN00" + str(i), str(i), "2026-10-22"] for i in range(5)],
                         cols=["vin", "total_miles", "last_date"], always_next=True)
        raw, failed = job._run_adp_batch(athena=a, max_rows=3, **_BATCH_KWARGS)
        assert any(failed.values()), "max_rows cap must produce a failed read"


class TestOneQueryPerProduct:
    def test_one_start_query_execution(self):
        """_run_adp_batch calls StartQueryExecution exactly once per ADP product (7 total)."""
        a = _LoggingAthena()
        job._run_adp_batch(athena=a, **_BATCH_KWARGS)
        starts = [e for e in a.log if e == "start"]
        assert len(starts) == 7, f"Expected exactly 7 start calls, got {len(starts)}"


class TestNoVinInQueryString:
    def test_no_vin_literal_in_daily_usage_sql(self):
        """QueryString must not contain a literal VIN — only a subquery filter is allowed.
        The managed-VIN IN (SELECT ...) subquery is expected; an IN list of VINs is not.
        Mutation: add WHERE vin IN ('MRDN001') → this test fails.
        """
        sql, _params = job._daily_usage_sql("staging", "2026-10-22")
        assert "MRDN" not in sql
        import re
        assert not re.search(r"IN\s*\(\s*'[A-Z0-9]", sql, re.IGNORECASE), \
            "SQL must not contain a literal VIN IN list"


class TestExecutionParameters:
    def test_as_of_is_parameter_not_interpolated(self):
        """The as_of date is in ExecutionParameters, not formatted into the SQL."""
        sql, params = job._daily_usage_sql("staging", "2026-10-22")
        assert params and len(params) >= 1
        assert "2026-10-22" not in sql
        assert any("2026-10-22" in p for p in params)


# ── item 6: failed read → null ────────────────────────────────────────────────

def _one_car() -> dict:
    from decimal import Decimal
    return {
        "vehicleId": "VEH-001", "vin": "MRDN001",
        "startingFacts": {
            "startOdometerMi": Decimal("1000"),
            "inServiceDate": "2025-01-01",
            "batteryCapacityKwh": Decimal("100"),
            "batteryStartSohPct": Decimal("100"),
        },
    }




class TestFailedReadYieldsNull:
    def test_faults_reader_none_gives_null_open(self):
        """When faults is a failed ADP read, _build_snapshot_item gives null faults.open.
        (run() will not write when any read fails after item 8; test the builder directly.)
        Mutation: remove failed guard in _build_snapshot_item → faults.open is 0 not None.
        """
        car = _one_car()
        data = {k: {} for k in ("daily_usage", "energy_usage", "tire_health", "pm_status",
                                  "service_records", "avx_actions", "dms_ros", "cms_svc_history")}
        item = job._build_snapshot_item(car, "2026-10-22", data, {"faults": True})
        assert item["faults"]["open"] is None

    def test_faults_reader_empty_gives_zero_open(self):
        """When faults returns [] (success, zero rows), faults.open is 0."""
        written = []

        def writer(items: list) -> int:
            written.extend(items)
            return len(items)

        readers = {"cars": lambda: [_one_car()], **_empty_readers()}
        result = job.run("2026-10-22", _empty_adp_batch(), readers, writer)

        assert result["failed_reads"].get("faults") is not True
        assert written[0]["faults"]["open"] == 0


# ── item 7: UnprocessedItems retried ─────────────────────────────────────────

class _FakeDDB:
    """Fake low-level DDB client. Returns UnprocessedItems on first call if fail_first."""

    def __init__(self, *, fail_first: bool = False, table_name: str = "t") -> None:
        self.calls: list[dict] = []
        self._fail_first = fail_first
        self._table = table_name

    def batch_write_item(self, RequestItems: dict) -> dict:
        self.calls.append(RequestItems)
        items = RequestItems.get(self._table, [])
        if self._fail_first and len(self.calls) == 1 and items:
            return {"UnprocessedItems": {self._table: items[:1]}}
        return {"UnprocessedItems": {}}


class TestUnprocessedItemsRetried:
    def test_retry_on_unprocessed(self):
        """A batch write that returns 1 UnprocessedItem triggers a second call."""
        ddb = _FakeDDB(fail_first=True, table_name="snap")
        writer = job._make_writer(ddb, "snap")
        writer([{"vehicleId": "VEH-001"}, {"vehicleId": "VEH-002"}])
        assert len(ddb.calls) >= 2

    def test_no_retry_when_all_processed(self):
        """No retry when UnprocessedItems is empty."""
        ddb = _FakeDDB(fail_first=False, table_name="snap")
        writer = job._make_writer(ddb, "snap")
        writer([{"vehicleId": "VEH-001"}])
        assert len(ddb.calls) == 1


# ── item 1b: batch_write uses TypeSerializer (moto) ─────────────────────────

class TestBatchWriterTypeSerializer:
    def test_decimal_nested_dict_survives_roundtrip(self):
        """_batch_write must serialize items via TypeSerializer; plain Python dicts
        fail batch_write_item (DDB requires typed AttributeValues).
        Mutation: remove TypeSerializer → ParamValidationError on put.
        """
        import moto, boto3
        from decimal import Decimal
        with moto.mock_aws():
            client = boto3.client("dynamodb", region_name="us-east-1",
                                  aws_access_key_id="x", aws_secret_access_key="x")
            client.create_table(
                TableName="snap",
                KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
            writer = job._make_writer(client, "snap")
            written = writer([{
                "vehicleId": "VEH-001",
                "odometer": {"value": Decimal("1000.5"), "basis": "history"},
            }])
            assert written == 1
            resp = client.get_item(
                TableName="snap", Key={"vehicleId": {"S": "VEH-001"}}
            )
            assert "Item" in resp, "item must have been written to the table"
            assert resp["Item"]["vehicleId"] == {"S": "VEH-001"}


class TestAvxDmsMapping:
    """Item 10: AVX actions and DMS repair orders are same-account; real reads required."""

    def test_dms_ros_grouped_by_vehicle_vin(self):
        """DMS repair orders carry vehicle_vin; grouping must use that field.
        Mutation: group by vehicleId → MRDN001 not found → completed count wrong.
        """
        rows = [
            {"ro_id": "RO-1", "vehicle_vin": "MRDN001", "closed_at": "2026-10-01"},
            {"ro_id": "RO-2", "vehicle_vin": "MRDN002", "closed_at": None},
        ]
        grouped = job._group_by_vin(rows, "vehicle_vin")
        assert "MRDN001" in grouped, "DMS ROs must be keyed by vehicle_vin"
        assert grouped["MRDN001"][0]["ro_id"] == "RO-1"
        assert "MRDN002" in grouped

    def test_avx_dms_none_is_failed_not_masked(self):
        """avx_actions/dms_ros are same-account tables; a None return IS a failed_read.
        Mutation: restore _UNAVAILABLE_SOURCES → avx/dms None masked as unavailable.
        """
        readers = {
            "cars": lambda: [_one_car()],
            **_empty_readers(),
            "avx_actions": lambda _: None,
            "dms_ros": lambda: None,
        }
        result = job.run("2026-10-22", _empty_adp_batch(), readers, lambda items: len(items))
        assert "avx_actions" in result["failed_reads"], \
            "avx_actions returning None must be a failed_read (same-account table)"
        assert "dms_ros" in result["failed_reads"], \
            "dms_ros returning None must be a failed_read (same-account table)"

    def test_dms_ros_in_snapshot_via_vin(self):
        """Closed DMS ROs count as completed; grouped by vehicle_vin, looked up by vin.
        Mutation: look up by vehicleId instead of vin → completed stays 0.
        """
        written = []
        car = {
            "vehicleId": "VEH-001", "vin": "MRDN001",
            "startingFacts": {
                "startOdometerMi": None,
                "inServiceDate": "2025-01-01",
            },
        }
        readers = {
            "cars": lambda: [car],
            **_empty_readers(),
            "dms_ros": lambda: [
                {"ro_id": "RO-1", "vehicle_vin": "MRDN001", "closed_at": "2026-10-01"},
            ],
        }
        job.run("2026-10-22", _empty_adp_batch(), readers,
                lambda items: written.extend(items) or len(items))
        assert written
        svc = written[0].get("service", {})
        assert svc.get("completed") == 1


# ── item 4: managed-VIN filter in every ADP SQL query ────────────────────────

_ADP_SQL_BUILDERS = [
    (lambda: job._daily_usage_sql("staging", "2026-10-22")[0],    "daily_usage"),
    (lambda: job._energy_usage_sql("staging", "2026-10-22")[0],   "energy_usage"),
    (lambda: job._tire_health_sql("staging", "2026-10-22")[0],    "tire_health"),
    (lambda: job._pm_status_sql("staging", "2026-10-22")[0],                    "pm_status"),
    (lambda: job._faults_sql("staging", "2026-10-22")[0],         "faults"),
    (lambda: job._service_records_sql("staging", "2026-10-22")[0],"service_records"),
    (lambda: job._managed_vins_sql("staging")[0],                 "managed_vins"),
]


class TestManagedVINFilter:
    @pytest.mark.parametrize("get_sql,name", _ADP_SQL_BUILDERS)
    def test_adp_reader_uses_cv_managed_filter(self, get_sql, name):
        """Every ADP SQL must restrict to managed VINs via the cv CTE (D-S3).
        Mutation: drop the cv filter → whole population scanned → AthenaResultTooLargeError.
        """
        sql = get_sql()
        assert "WITH cv AS" in sql or "cv" in sql, \
            f"{name} SQL must use the cv managed CTE (D-S3)"
        assert "cms_ingest" in sql and "vehicles" in sql, \
            f"{name} SQL must source cv from cms_ingest.vehicles"

    def test_daily_usage_sql_aggregates_per_vin(self):
        """daily_usage SQL must aggregate (SUM + GROUP BY) to one row per VIN."""
        sql, _ = job._daily_usage_sql("staging", "2026-10-22")
        assert "SUM(" in sql.upper()
        assert "GROUP BY" in sql.upper()
        assert "TOTAL_MILES" in sql.upper()
        assert "LAST_DATE" in sql.upper()

    def test_service_records_sql_aggregates_per_vin(self):
        """FG24: service_records SQL uses per-record window function (not GROUP BY aggregate).

        Old test checked COUNT+GROUP BY; new SQL returns per-record rows via ROW_NUMBER().
        Mutation: revert to GROUP BY aggregate → per-record detail absent.
        """
        sql, _ = job._service_records_sql("staging", "2026-10-22")
        assert "ROW_NUMBER()" in sql.upper(), (
            "service_records SQL must use ROW_NUMBER() per-VIN window function"
        )
        # COUNT OVER (window) is still present for per_vin_count — but not GROUP BY
        assert "GROUP BY" not in sql.upper(), (
            "service_records SQL must not use GROUP BY (use ROW_NUMBER instead)"
        )


# ── item 5: date parameter type ───────────────────────────────────────────────

class TestDateCast:
    def test_daily_usage_uses_cast_for_date(self):
        """SQL must use CAST(? AS DATE) so Trino doesn't fail on date <= varchar."""
        sql, _ = job._daily_usage_sql("staging", "2026-10-22")
        assert "CAST(? AS DATE)" in sql.upper()

    def test_execution_parameter_has_no_quotes(self):
        """ExecutionParameters must wrap the date in single quotes (Athena string binding).
        Mutation: remove quotes → Athena sees 20261022 (int) → type error.
        """
        _, params = job._daily_usage_sql("staging", "2026-10-22")
        assert params, "ExecutionParameters must be set"
        assert all("'" in p for p in params)
        assert any(p == "'2026-10-22'" for p in params)


# ── item 6: PM view location ──────────────────────────────────────────────────

class TestPMViewLocation:
    def test_pm_status_uses_snapshot_runs_and_daily(self):
        """PM SQL queries snapshot_runs for the marker and pm_vehicle_status_daily."""
        sql, _ = job._pm_status_sql("staging", "2026-10-22")
        assert "snapshot_runs" in sql
        assert "pm_vehicle_status_daily" in sql
        assert "pm_vehicle_status.pm" not in sql

    def test_pm_no_marker_row_is_failed_read(self):
        """No rows (no marker in snapshot_runs) → failed read → (None, True)."""
        result, failed = job._postprocess_daily_copy([], "2026-10-22")
        assert result is None

    def test_pm_marker_without_its_rows_is_failed_read(self):
        """F17 review C1, PM side: marker row_count 5 but the copy holds 0 rows that date."""
        rows = [{"vin": None, "task_code": None, "status": None, "data_as_of": None,
                 "snapshot_date": "2026-10-23", "row_count": 5, "copy_rows": 0}]
        result, failed = job._postprocess_daily_copy(rows, "2026-10-22")
        assert (result, failed) == (None, True)

    def test_pm_stale_marker_is_failed_read(self):
        """Marker snapshot_date earlier than as_of → failed read.
        Mutation: drop the staleness check → stale PM data used as fresh.
        """
        rows = [{"vin": "MRDN001", "task_code": "OIL_CHANGE", "status": "due",
                 "data_as_of": "2026-10-20", "snapshot_date": "2026-10-20", "row_count": 5}]
        result, failed = job._postprocess_daily_copy(rows, "2026-10-22")
        assert result is None

    def test_pm_zero_row_count_is_empty_list_not_failed(self):
        """Marker with row_count=0 → [] (success, no PM tasks).
        Mutation: treat row_count=0 as failed → open count becomes null.
        """
        rows = [{"vin": None, "task_code": None, "status": None,
                 "data_as_of": None, "snapshot_date": "2026-10-22", "row_count": 0,
                 "copy_rows": 0}]
        result, failed = job._postprocess_daily_copy(rows, "2026-10-22")
        assert result == []
        assert failed is False


# ── item 8: 0-car run raises ──────────────────────────────────────────────────

class TestZeroCarRunRaises:
    def test_run_zero_cars_returns_zero(self):
        """run() with no managed cars returns written=0."""
        result = job.run("2026-10-22", _empty_adp_batch(),
                         {"cars": lambda: []},
                         lambda items: len(items))
        assert result["written"] == 0
        assert result["cars"] == 0

    def test_handler_raises_on_zero_written(self, monkeypatch, capsys):
        """handler() raises with message naming written=0."""
        monkeypatch.setattr(job, "run",
                            lambda *_a, **_kw: {"cars": 0, "written": 0,
                                                "failed_reads": {},
                                                "unavailable_sources": []})
        monkeypatch.setattr(job, "_build_clients",
                            lambda: {
                                "stage": "staging", "adp_stage": "staging",
                                "workgroup": "w", "results_s3": "s3://x/",
                                "athena": None, "vehicles_table": None,
                                "snapshot_table_name": "s", "ddb_client": None,
                                "svc_history_table": None,
                                "avx_findings_table": None,
                                "avx_actions_table": None, "dms_ro_table": None,
                            })
        with pytest.raises(RuntimeError, match="written=0"):
            job.handler({}, None)

    def test_handler_raises_on_failed_read(self, monkeypatch):
        """handler() raises naming the failed source."""
        monkeypatch.setattr(job, "run",
                            lambda *_a, **_kw: {"cars": 5, "written": 5,
                                                "failed_reads": {"faults": True},
                                                "unavailable_sources": []})
        monkeypatch.setattr(job, "_build_clients",
                            lambda: {
                                "stage": "staging", "adp_stage": "staging",
                                "workgroup": "w", "results_s3": "s3://x/",
                                "athena": None, "vehicles_table": None,
                                "snapshot_table_name": "s", "ddb_client": None,
                                "svc_history_table": None,
                                "avx_findings_table": None,
                                "avx_actions_table": None, "dms_ro_table": None,
                            })
        with pytest.raises(RuntimeError, match="faults"):
            job.handler({}, None)


# ── items 7-9: tire pressure, D5 source-line inputs, no-or-zero ─────────────

class TestTirePressureAndDFiveInputs:
    def test_tire_health_sql_includes_pressure(self):
        """tire_health query must include pressure_psi_avg (spec § D2: pressure column).
        Mutation: remove pressure_psi_avg → snapshot has no pressure.
        """
        sql, _ = job._tire_health_sql("staging", "2026-10-22")
        assert "pressure_psi_avg" in sql

    def test_snapshot_item_has_vin(self):
        """Snapshot item must include vin (§ D5 source-line input)."""
        written = []
        readers = {"cars": lambda: [_one_car()], **_empty_readers()}
        job.run("2026-10-22", _empty_adp_batch(), readers,
                lambda items: written.extend(items) or len(items))
        assert written and "vin" in written[0]

    def test_snapshot_item_has_data_source(self):
        """Snapshot item must include dataSource (§ D5 source-line input from car record)."""
        written = []
        car = {**_one_car(), "dataSource": "vehicle-telemetry"}
        readers = {"cars": lambda: [car], **_empty_readers()}
        job.run("2026-10-22", _empty_adp_batch(), readers,
                lambda items: written.extend(items) or len(items))
        assert written and "dataSource" in written[0]


class TestNoOrZeroFallback:
    def test_no_or_zero_in_build_snapshot_item(self):
        """_build_snapshot_item must not use `or 0` (spec Constraints: no fallback).
        Mutation: re-add `or 0` → code inspection fails.
        """
        import inspect
        source = inspect.getsource(job._build_snapshot_item)
        assert "or 0" not in source, \
            "_build_snapshot_item uses banned `or 0` fallback (spec Constraints)"

    def test_odometer_null_when_start_odometer_absent(self):
        """startOdometerMi absent → odometer null, not 0."""
        written = []
        car = {"vehicleId": "VEH-001", "vin": "MRDN001",
               "startingFacts": {"inServiceDate": "2025-01-01"}}
        readers = {"cars": lambda: [car], **_empty_readers()}
        job.run("2026-10-22", _empty_adp_batch(), readers,
                lambda items: written.extend(items) or len(items))
        assert written
        odo = written[0].get("odometer", {})
        assert odo.get("value") is None


# ── item 11: table names from env vars ───────────────────────────────────────

class TestTableNamesFromEnvVars:
    def test_build_clients_reads_all_three_table_env_vars(self):
        """_build_clients must read SERVICE_HISTORY_TABLE_NAME, AVX_ACTIONS_TABLE_NAME,
        DMS_REPAIR_ORDERS_TABLE_NAME from env; no hand-built table name strings.
        Mutation: restore f'cms-{stage}-service-history' → KeyError not hit.
        """
        import inspect
        src = inspect.getsource(job._build_clients)
        assert "SERVICE_HISTORY_TABLE_NAME" in src, \
            "_build_clients must read SERVICE_HISTORY_TABLE_NAME from env"
        assert "AVX_FINDINGS_TABLE_NAME" in src, \
            "_build_clients must read AVX_FINDINGS_TABLE_NAME from env"
        assert "AVX_ACTIONS_TABLE_NAME" in src, \
            "_build_clients must read AVX_ACTIONS_TABLE_NAME from env"
        assert "DMS_REPAIR_ORDERS_TABLE_NAME" in src, \
            "_build_clients must read DMS_REPAIR_ORDERS_TABLE_NAME from env"

    def test_handler_wires_real_avx_dms_readers_not_none(self):
        """handler() must call read_avx_action_items and read_dms_repair_orders.
        Mutation: restore lambda: None stubs → avx/dms always fail → handler always raises.
        """
        import inspect
        src = inspect.getsource(job.handler)
        assert "read_fi_queue_items" in src, \
            "handler must call read_fi_queue_items (not read_avx_action_items)"
        assert "read_dms_repair_orders" in src, \
            "handler must call read_dms_repair_orders (not a lambda: None stub)"


# ── item 12: float → Decimal before TypeSerializer ───────────────────────────

class TestFloatToDecimalConversion:
    def test_run_output_through_real_writer_roundtrip(self):
        """derive.py returns Python floats; writer must convert them before TypeSerializer.
        Test: run() with a real car (startOdometerMi=Decimal, per-VIN daily usage) writes one item;
        read it back via moto and confirm vehicleId is present (no ParamValidationError).
        Mutation: remove float→Decimal conversion → TypeSerializer raises on floats.
        """
        import moto, boto3
        from decimal import Decimal
        with moto.mock_aws():
            client = boto3.client("dynamodb", region_name="us-east-1",
                                  aws_access_key_id="x", aws_secret_access_key="x")
            client.create_table(
                TableName="snap",
                KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
            writer = job._make_writer(client, "snap")
            car = {
                "vehicleId": "VEH-001", "vin": "MRDN001",
                "startingFacts": {
                    "startOdometerMi": Decimal("1000"),
                    "inServiceDate": "2025-01-01",
                    "batteryCapacityKwh": Decimal("100"),
                    "batteryStartSohPct": Decimal("100"),
                },
            }
            adp_batch = ({"daily_usage": [{"vin": "MRDN001", "total_miles": 500.5,
                                             "last_date": "2026-10-22"}],
                           **{k: [] for k in ("energy_usage", "tire_health", "pm_status",
                                              "faults", "service_records")},
                           "managed_vins": [{"vin": "MRDN001"}]}, {})
            readers = {"cars": lambda: [car], **_empty_readers()}
            result = job.run("2026-10-22", adp_batch, readers, writer)
            assert result["written"] == 1, f"expected 1 written, got {result}"
            resp = client.get_item(
                TableName="snap", Key={"vehicleId": {"S": "VEH-001"}}
            )
            assert "Item" in resp, "run() output item must survive the writer roundtrip"
            assert resp["Item"]["vehicleId"] == {"S": "VEH-001"}


# ── item 13: odometer must not count days before in-service date ─────────────

class TestOdometerExcludesPreInServiceDays:
    def test_daily_usage_sql_uses_in_service_date_filter(self):
        """SQL must filter usage_date >= in-service date via cv.starting_facts (D-S3 + F-S5).
        Mutation: drop the json_extract_scalar filter → pre-service miles count.
        """
        sql, _ = job._daily_usage_sql("staging", "2026-10-22")
        assert "json_extract_scalar" in sql.lower() or "INSERVICEDATE" in sql.upper(), \
            "SQL must filter by in-service date from cv.starting_facts"
        assert "TOTAL_MILES" in sql.upper()
        assert "LAST_DATE" in sql.upper()

    def test_pre_in_service_miles_excluded_via_sql_aggregate(self):
        """Per-VIN aggregate already excludes pre-service miles (SQL does the filtering).
        _build_snapshot_item receives one row {total_miles, last_date} per VIN.
        Mutation: expect 1300.0 → test passes even if pre-service miles counted.
        """
        from decimal import Decimal
        car = {
            "vehicleId": "VEH-001", "vin": "MRDN001",
            "startingFacts": {
                "startOdometerMi": Decimal("1000"),
                "inServiceDate": "2025-06-01",
            },
        }
        # Per-VIN aggregate: SQL filtered out pre-service miles already; 100 miles remain.
        data = {
            "daily_usage": {"MRDN001": [
                {"vin": "MRDN001", "total_miles": 100.0, "last_date": "2025-07-15"},
            ]},
            "energy_usage": {}, "tire_health": {}, "pm_status": {},
            "faults": {}, "service_records": {}, "avx_actions": {},
            "dms_ros": {}, "cms_svc_history": {},
        }
        item = job._build_snapshot_item(car, "2026-10-22", data, {})
        odo = item.get("odometer", {})
        assert odo.get("value") == 1100.0, (
            f"expected 1100 (start 1000 + total_miles 100), got {odo.get('value')}"
        )


# ── item 2: split runner (F-S2) ───────────────────────────────────────────────


class _LoggingAthena:
    """Records all calls in order; SUCCEEDED immediately; empty results."""
    def __init__(self, *, state_seq: list | None = None) -> None:
        self.log: list[str] = []
        # state_seq: per-eid state to return on get_query_execution; cycles RUNNING then SUCCEEDED
        self._state_seq = state_seq or []
        self._state_counts: dict[str, int] = {}
        self._stopped: list[str] = []

    def start_query_execution(self, **kw: Any) -> dict:
        self.log.append("start")
        return {"QueryExecutionId": f"eid-{len(self.log)}"}

    def get_query_execution(self, QueryExecutionId: str, **_kw: Any) -> dict:
        self.log.append(f"poll:{QueryExecutionId}")
        count = self._state_counts.get(QueryExecutionId, 0)
        self._state_counts[QueryExecutionId] = count + 1
        if self._state_seq:
            state = self._state_seq[min(count, len(self._state_seq) - 1)]
        else:
            state = "SUCCEEDED"
        return {"QueryExecution": {"Status": {"State": state}}}

    def get_query_results(self, QueryExecutionId: str = "0", **_kw: Any) -> dict:
        self.log.append(f"fetch:{QueryExecutionId}")
        return {"ResultSet": {"Rows": []}}

    def stop_query_execution(self, QueryExecutionId: str, **_kw: Any) -> dict:
        self._stopped.append(QueryExecutionId)
        return {}


_BATCH_KWARGS = dict(
    adp_stage="staging", data_through="2026-10-22",
    workgroup="w", results_s3="s3://x/",
    sleep_fn=lambda _: None,  # no-op sleep for tests
    deadline=10.0,
)


class TestAthenaBatchStartBeforeWait:
    def test_all_starts_before_first_get_results(self):
        """_run_adp_batch starts ALL 6 ADP queries before waiting on any.
        Mutation: use sequential _run_athena per reader → starts and fetches interleave.
        """
        a = _LoggingAthena()
        job._run_adp_batch(athena=a, **_BATCH_KWARGS)
        # All "start" entries must come before the first "fetch:..." entry
        first_fetch_idx = next(
            (i for i, e in enumerate(a.log) if e.startswith("fetch:")),
            len(a.log),
        )
        start_indices = [i for i, e in enumerate(a.log) if e == "start"]
        assert len(start_indices) == 7, \
            f"Expected 7 start calls (one per ADP product); got {len(start_indices)}"
        assert all(i < first_fetch_idx for i in start_indices), (
            "All start_query_execution calls must precede the first get_query_results.\n"
            f"Call log: {a.log}"
        )

    def test_sleep_fn_is_called_between_polls(self):
        """sleep_fn receives the interval arg (injectable; default 2 s)."""
        sleeps: list[float] = []
        a = _LoggingAthena(state_seq=["RUNNING", "RUNNING", "SUCCEEDED"])
        job._run_adp_batch(
            athena=a,
            adp_stage="staging", data_through="2026-10-22",
            workgroup="w", results_s3="s3://x/",
            sleep_fn=lambda s: sleeps.append(s),
            deadline=60.0,
        )
        assert sleeps, "sleep_fn must be called between polls"
        assert all(s >= 0 for s in sleeps), "sleep interval must be non-negative"


class TestAthenaBatchTimeoutAndErrors:
    def test_timeout_stops_query_and_is_failed_read(self):
        """Timeout: stop_query_execution called; product is a failed read."""
        class AlwaysRunningAthena:
            def start_query_execution(self, **_kw: Any) -> dict:
                return {"QueryExecutionId": "eid-1"}
            def get_query_execution(self, **_kw: Any) -> dict:
                return {"QueryExecution": {"Status": {"State": "RUNNING"}}}
            def stop_query_execution(self, QueryExecutionId: str, **_kw: Any) -> dict:
                self.stopped = getattr(self, "stopped", [])
                self.stopped.append(QueryExecutionId)
                return {}
            def get_query_results(self, **_kw: Any) -> dict:
                return {"ResultSet": {"Rows": []}}

        a = AlwaysRunningAthena()
        # deadline=0.0: immediate timeout on the first poll
        raw, failed = job._run_adp_batch(
            athena=a, **{**_BATCH_KWARGS, "deadline": 0.0}
        )
        assert any(f for f in failed.values()), \
            "At least one product should be a failed read on timeout"
        assert hasattr(a, "stopped") and a.stopped, \
            "stop_query_execution must be called on timeout"

    def test_failed_state_is_failed_read(self):
        """FAILED state → that product is a failed read."""
        a = _LoggingAthena(state_seq=["FAILED"])
        raw, failed = job._run_adp_batch(athena=a, **_BATCH_KWARGS)
        assert any(v for v in failed.values()), \
            "FAILED Athena state must produce a failed_read for that product"

    def test_cancelled_state_is_failed_read(self):
        """CANCELLED state → that product is a failed read."""
        a = _LoggingAthena(state_seq=["CANCELLED"])
        raw, failed = job._run_adp_batch(athena=a, **_BATCH_KWARGS)
        assert any(v for v in failed.values()), \
            "CANCELLED Athena state must produce a failed_read for that product"

    def test_max_rows_exceeded_is_failed_read_not_crash(self):
        """max_rows exceeded → failed read for that product, not an exception from run().
        Mutation: re-raise AthenaResultTooLargeError → calling code crashes instead of recording a failed read.
        """
        class LargeResultAthena:
            def start_query_execution(self, **_kw: Any) -> dict:
                return {"QueryExecutionId": "eid-1"}
            def get_query_execution(self, **_kw: Any) -> dict:
                return {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
            def get_query_results(self, **_kw: Any) -> dict:
                # 200 rows of 10-column data
                header = [{"Data": [{"VarCharValue": f"c{i}"} for i in range(10)]}]
                data = [{"Data": [{"VarCharValue": "v"} for _ in range(10)]}
                        for _ in range(200)]
                return {"ResultSet": {"Rows": header + data}}
            def stop_query_execution(self, **_kw: Any) -> dict:
                return {}

        raw, failed = job._run_adp_batch(
            athena=LargeResultAthena(),
            **{**_BATCH_KWARGS, "max_rows": 5},
        )
        assert any(v for v in failed.values()), \
            "max_rows exceeded must be a failed read, not a crash"
        # run() must not raise
        job.run("2026-10-22", _empty_adp_batch(failed_keys=("daily_usage",)),
                {"cars": lambda: [], "avx_actions": lambda _: [],
                 "dms_ros": lambda: [], "cms_svc_history": lambda: []},
                lambda items: len(items))


# ── item 3: typed row values (F-S4) ──────────────────────────────────────────


class TestTypedRows:
    """Readers must convert VarCharValue strings to typed Python values."""

    def test_energy_soh_string_to_float(self):
        """state_of_health_pct '95.2' → 95.2 (float, not str).
        Mutation: skip _to_float → SoH stored as '95.2'.
        """
        row = job._convert_energy_row({"vin": "MRDN001", "usage_date": "2026-10-22",
                                        "state_of_health_pct": "95.2", "end_soc_pct": "64.0",
                                        "battery_age_days": "592"})
        assert row["state_of_health_pct"] == 95.2
        assert isinstance(row["state_of_health_pct"], float)

    def test_energy_nan_string_to_none(self):
        """state_of_health_pct 'NaN' → None (non-finite → null).
        Mutation: skip nan check → float('NaN') stored.
        """
        row = job._convert_energy_row({"vin": "MRDN001", "usage_date": "2026-10-22",
                                        "state_of_health_pct": "NaN", "end_soc_pct": "64.0",
                                        "battery_age_days": "592"})
        assert row["state_of_health_pct"] is None

    def test_tire_needs_replacement_true_to_bool(self):
        """needs_replacement 'true' → True (bool, not str).
        Mutation: skip _to_bool → 'true' stored as string.
        """
        row = job._convert_tire_row({"vin": "MRDN001", "tire_position": "FL",
                                      "tread_depth_mm": "5.2", "wear_category": "ok",
                                      "needs_replacement": "true", "pressure_psi_avg": "35.0",
                                      "event_date": "2026-10-22"})
        assert row["needs_replacement"] is True

    def test_daily_usage_total_miles_to_float(self):
        """total_miles '150.5' → 150.5 (float).
        Mutation: skip _to_float → miles stay as string → derive_odometer sum fails.
        """
        row = job._convert_daily_usage_row({"vin": "MRDN001", "total_miles": "150.5",
                                             "last_date": "2026-10-22"})
        assert row["total_miles"] == 150.5
        assert isinstance(row["total_miles"], float)


# ── item 4: cv managed CTE (D-S3 + F-S5) ─────────────────────────────────────


class TestManagedCte:
    def test_managed_cte_sources_cms_ingest_vehicles(self):
        """_managed_cte(stage) must reference cms_ingest.vehicles with starting_facts filter.
        Mutation: source from vin_cms_fleet instead → cv misses persona/CS-demo cars.
        """
        cte = job._managed_cte("staging")
        assert "WITH cv AS" in cte, "_managed_cte must return a 'WITH cv AS' prefix"
        assert "cms_ingest.vehicles" in cte, \
            "_managed_cte must source from cms_ingest.vehicles"
        assert "starting_facts IS NOT NULL" in cte, \
            "_managed_cte must filter WHERE starting_facts IS NOT NULL"
        assert "ROW_NUMBER()" in cte.upper() or "row_number()" in cte, \
            "_managed_cte must deduplicate with ROW_NUMBER to pick lowest vehicle_id"

    def test_daily_usage_sql_joins_cv_not_vin_cms_fleet(self):
        """daily_usage SQL body must use cv, not vin_cms_fleet directly.
        vin_cms_fleet is inside the cv CTE (W4); the body joins cv.
        Mutation: reference vin_cms_fleet in body directly → bypasses cv.
        """
        sql, _ = job._daily_usage_sql("staging", "2026-10-22")
        body = sql[sql.find(") SELECT"):]
        assert "vin_cms_fleet" not in body.lower(),             "daily_usage body must not reference vin_cms_fleet directly (use cv)"

    def test_daily_usage_per_vin_one_row_in_build(self):
        """_build_snapshot_item must pass one {usage_date, miles_driven} row to derive_odometer.
        Mutation: pass monthly rows instead → derive_odometer filters by in-service date again
        (double-filtering) and may exclude valid miles.
        """
        from decimal import Decimal
        car = {
            "vehicleId": "VEH-001", "vin": "MRDN001",
            "startingFacts": {
                "startOdometerMi": Decimal("1000"),
                "inServiceDate": "2025-01-01",
            },
        }
        data = {
            "daily_usage": {"MRDN001": [
                {"vin": "MRDN001", "total_miles": 200.0, "last_date": "2026-10-22"},
            ]},
            "energy_usage": {}, "tire_health": {}, "pm_status": {},
            "faults": {}, "service_records": {}, "avx_actions": {},
            "dms_ros": {}, "cms_svc_history": {},
        }
        item = job._build_snapshot_item(car, "2026-10-22", data, {})
        odo = item.get("odometer", {})
        assert odo.get("value") == 1200.0, (
            f"Expected odometer 1000+200=1200, got {odo.get('value')}"
        )
        assert odo.get("asOf") == "2026-10-22", \
            "asOf must be the last_date from the per-VIN row"


# ── item 5: PM reader tests are in TestPMViewLocation (see replaced section above) ──


# ── item 6: car-scan projection (F-S9) ───────────────────────────────────────


class TestScanManagedCarsProjection:
    def test_scan_uses_projection_expression(self):
        """scan_managed_cars must project vehicleId, vin, fleetId, dataSource, startingFacts.
        Mutation: remove ProjectionExpression → full item transferred (wasteful + slow).
        """
        scan_kwargs: list[dict] = []

        class CapturingTable:
            def scan(self, **kw):
                scan_kwargs.append(kw)
                return {"Items": []}

        job.scan_managed_cars(CapturingTable())
        assert scan_kwargs, "scan must be called at least once"
        kw = scan_kwargs[0]
        assert "ProjectionExpression" in kw, \
            "scan_managed_cars must pass a ProjectionExpression"
        proj = kw["ProjectionExpression"]
        assert "vehicleId" in proj, "ProjectionExpression must include vehicleId"
        assert "fleetId" in proj, "ProjectionExpression must include fleetId"
        assert "dataSource" in proj, "ProjectionExpression must include dataSource"
        assert "startingFacts" in proj, "ProjectionExpression must include startingFacts"
        # 'vin' is a reserved word; it must appear via ExpressionAttributeNames
        assert "ExpressionAttributeNames" in kw, \
            "scan_managed_cars must use ExpressionAttributeNames for reserved-word 'vin'"
        ean = kw["ExpressionAttributeNames"]
        assert any(v == "vin" for v in ean.values()), \
            "ExpressionAttributeNames must map a placeholder to 'vin'"


# ── item 11: one production path (no legacy adp_batch_fn) ────────────────────

class TestOnlyBatchPath:
    def test_run_accepts_adp_batch_positional(self):
        """run() must accept adp_batch as the second positional arg (no legacy branch).
        Mutation: re-add adp_batch_fn kwarg → this fails.
        """
        import inspect
        sig = inspect.signature(job.run)
        params = list(sig.parameters)
        assert "adp_batch" in params, "run() must accept adp_batch as positional arg"
        assert "adp_batch_fn" not in params, "run() must not have adp_batch_fn (legacy path removed)"


# ── item 12: data_through naming; handler utc now ────────────────────────────

class TestDateThroughNaming:
    def test_handler_uses_utc_now_not_date_today(self):
        """handler must use datetime.now(timezone.utc), not date.today() (local time).
        Mutation: restore date.today() → handler uses local time, not UTC.
        """
        import inspect
        src = inspect.getsource(job.handler)
        assert "date.today()" not in src, "handler must not use date.today() (local time)"
        assert "timezone.utc" in src, "handler must use datetime.now(timezone.utc)"

    def test_run_param_named_data_through(self):
        """run()'s date parameter must be named data_through (not as_of).
        Mutation: keep as_of name → _postprocess_daily_copy comparison uses wrong variable.
        """
        import inspect
        params = list(inspect.signature(job.run).parameters)
        assert "data_through" in params, "run() first param must be data_through"
        assert "as_of" not in params, "run() must not have as_of parameter"


# ── item 8: no write on a failed read (D-S1) ─────────────────────────────────

class TestNoWriteOnFailedRead:
    def test_writer_not_called_when_adp_read_fails(self):
        """run() must not call the writer when any ADP read is failed.
        Mutation: remove the early-return guard → writer gets called → assertion fails.
        """
        writer_calls: list = []
        result = job.run(
            "2026-10-22",
            _empty_adp_batch(failed_keys=("faults",)),
            {"cars": lambda: [_one_car()], **_empty_readers()},
            lambda items: writer_calls.append(items) or len(items),
        )
        assert result["written"] == 0, "written must be 0 when a read fails"
        assert "faults" in result["failed_reads"]
        assert writer_calls == [], "writer must not be called when any read fails"

    def test_writer_not_called_when_non_adp_read_fails(self):
        """run() must not call the writer when a non-ADP read (avx_actions) fails."""
        writer_calls: list = []
        result = job.run(
            "2026-10-22",
            _empty_adp_batch(),
            {"cars": lambda: [_one_car()], **_empty_readers(), "avx_actions": lambda _: None},
            lambda items: writer_calls.append(items) or len(items),
        )
        assert result["written"] == 0
        assert "avx_actions" in result["failed_reads"]
        assert writer_calls == []

    def test_writer_not_called_when_cars_empty(self):
        """run() must not call the writer when the car list is empty."""
        writer_calls: list = []
        result = job.run(
            "2026-10-22",
            _empty_adp_batch(),
            {"cars": lambda: [], **_empty_readers()},
            lambda items: writer_calls.append(items) or len(items),
        )
        assert result["written"] == 0
        assert writer_calls == []


# ── item 9: pinned snapshot item shape ───────────────────────────────────────

_PINNED_TOP_KEYS = frozenset({
    "vehicleId", "vin", "schemaVersion", "runDate", "dataThrough",
    "computedAt", "dataSource", "odometer", "batteryAge",
    "batteryHealth", "batteryCharge", "tires", "service", "faults",
})


class TestSnapshotItemShape:
    def _run_one(self, **car_overrides):
        """Helper: run with one car, return the written item."""
        written = []
        car = {**_one_car(), **car_overrides}
        job.run("2026-10-22", _empty_adp_batch(),
                {"cars": lambda: [car], **_empty_readers()},
                lambda items: written.extend(items) or len(items))
        assert written, "run() must write one item"
        return written[0]

    def test_top_level_keys_exactly_pinned(self):
        """Snapshot item must have exactly the 14 pinned top-level keys (set equality).
        Mutation: add an extra key or remove one → assertion fails.
        """
        item = self._run_one()
        assert set(item.keys()) == _PINNED_TOP_KEYS, (
            f"Key mismatch.\nExtra: {set(item.keys()) - _PINNED_TOP_KEYS}\n"
            f"Missing: {_PINNED_TOP_KEYS - set(item.keys())}"
        )

    def test_schema_version_is_1(self):
        """schemaVersion must be 1.
        Mutation: change to 2 → assertion fails.
        """
        item = self._run_one()
        assert item["schemaVersion"] == 1

    def test_run_date_is_string(self):
        """runDate must be a date string matching YYYY-MM-DD."""
        item = self._run_one()
        assert isinstance(item["runDate"], str)
        import re
        assert re.match(r"^\d{4}-\d{2}-\d{2}$", item["runDate"])

    def test_data_through_matches_arg(self):
        """dataThrough in the item must equal the data_through passed to run()."""
        item = self._run_one()
        assert item["dataThrough"] == "2026-10-22"

    def test_computed_at_is_iso_utc(self):
        """computedAt must be ISO-8601 UTC (ends with Z)."""
        item = self._run_one()
        assert isinstance(item["computedAt"], str)
        assert item["computedAt"].endswith("Z")

    def test_tires_structure(self):
        """tires must have asOf, basis='history', positions dict."""
        item = self._run_one()
        tires = item.get("tires", {})
        assert "asOf" in tires
        assert tires.get("basis") == "history"
        assert isinstance(tires.get("positions"), dict)

    def test_tires_position_has_required_fields(self):
        """Each tire position must have treadDepthMm, pressurePsi, wearCategory,
        needsReplacement, asOf (from event_date).
        Mutation: remove pressurePsi → test fails.
        """
        from decimal import Decimal
        adp = ({
            "daily_usage": [], "energy_usage": [], "pm_status": [],
            "faults": [], "service_records": [],
            "managed_vins": [{"vin": "MRDN001"}],
            "tire_health": [{"vin": "MRDN001", "tire_position": "FL",
                              "tread_depth_mm": 6.1, "pressure_psi_avg": 35.2,
                              "wear_category": "ok", "needs_replacement": False,
                              "event_date": "2026-10-22"}],
        }, {})
        written = []
        job.run("2026-10-22", adp,
                {"cars": lambda: [_one_car()], **_empty_readers()},
                lambda items: written.extend(items) or len(items))
        assert written
        fl = written[0]["tires"]["positions"].get("FL", {})
        assert "treadDepthMm" in fl
        assert "pressurePsi" in fl
        assert "wearCategory" in fl
        assert "needsReplacement" in fl
        assert "asOf" in fl
        assert fl["asOf"] == "2026-10-22"


# ── item J-b-7: FI-queue booking items per VIN (F-S6) ────────────────────────


class TestFiQueueItems:
    """Item J-b-7 (F-S6): FI booking items per VIN, replacing the actions Scan."""

    @staticmethod
    def _make_finding(*, finding_id: str = "FID-001", fleet_id: str = "FLT-001",
                       action_kind: str = "book_fleet_service", vin: str = "MRDN001",
                       expires_at: str | None = None) -> dict:
        f: dict = {
            "finding_id": finding_id,
            "fleet_id": fleet_id,
            "recommended_action": {"action_kind": action_kind},
            "scope": {"vin": vin},
        }
        if expires_at is not None:
            f["expires_at"] = expires_at
        return f

    @staticmethod
    def _make_action(finding_id: str, *, decision: str = "approved",
                      status: str = "pending_execution",
                      updated_at: str | None = None) -> dict:
        a: dict = {
            "action_id": job._fiq.decision_id(finding_id),
            "finding_id": finding_id,
            "decision": decision,
            "status": status,
            "fleet_id": "FLT-001",
        }
        if updated_at is not None:
            a["updated_at"] = updated_at
        return a

    @staticmethod
    def _fake_tables(findings: list, actions: list):
        """Return (findings_table, actions_table) serving items by fleet_id via query."""
        class _FT:
            def __init__(self, items: list) -> None:
                self._items = items
                self.queries: list = []

            def query(self, **kw: Any) -> dict:
                self.queries.append(kw)
                pk_val = kw.get("ExpressionAttributeValues", {}).get(":pk", "")
                return {"Items": [i for i in self._items if i.get("fleet_id") == pk_val]}

        return _FT(findings), _FT(actions)

    def test_booking_no_action_is_pending(self):
        """Booking Finding with no matching action → queue_status 'pending' (open).
        Mutation: skip the no-action branch → pending status not set.
        """
        import datetime as _dt
        finding = self._make_finding()
        ft, at = self._fake_tables([finding], [])
        now = _dt.datetime(2026, 10, 22, 12, 0, tzinfo=_dt.timezone.utc)
        result = job.read_fi_queue_items(["FLT-001"], findings_table=ft, actions_table=at, now=now)
        assert result is not None
        row = next((r for r in result if r.get("vin") == "MRDN001"), None)
        assert row is not None, "expected item for MRDN001"
        assert row["status"] == "pending"

    def test_approved_pending_recent_is_approved(self):
        """Approved + pending_execution < 15 min ago → status 'approved' (not stalled).
        Mutation: invert the stall-time check → 'stalled' instead.
        """
        import datetime as _dt
        finding = self._make_finding(finding_id="FID-A")
        now = _dt.datetime(2026, 10, 22, 12, 0, tzinfo=_dt.timezone.utc)
        recently = (now - _dt.timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
        action = self._make_action("FID-A", status="pending_execution", updated_at=recently)
        ft, at = self._fake_tables([finding], [action])
        result = job.read_fi_queue_items(["FLT-001"], findings_table=ft, actions_table=at, now=now)
        assert result is not None
        row = next((r for r in result if r.get("vin") == "MRDN001"), None)
        assert row is not None
        assert row["status"] == "approved", f"expected 'approved', got {row['status']!r}"

    def test_stalled_after_15min_is_stalled(self):
        """Approved + pending_execution > 15 min ago → status 'stalled' (still open).
        Mutation: use 0 stall window → 'approved' instead of 'stalled'.
        """
        import datetime as _dt
        finding = self._make_finding(finding_id="FID-B")
        now = _dt.datetime(2026, 10, 22, 12, 0, tzinfo=_dt.timezone.utc)
        stale_ts = (now - _dt.timedelta(minutes=20)).isoformat().replace("+00:00", "Z")
        action = self._make_action("FID-B", status="pending_execution", updated_at=stale_ts)
        ft, at = self._fake_tables([finding], [action])
        result = job.read_fi_queue_items(["FLT-001"], findings_table=ft, actions_table=at, now=now)
        assert result is not None
        row = next((r for r in result if r.get("vin") == "MRDN001"), None)
        assert row is not None
        assert row["status"] == "stalled", f"expected 'stalled', got {row['status']!r}"

    def test_executed_action_not_open(self):
        """Action with status 'executed' → queue_status 'executed', not in open set.
        Mutation: swap 'executed' for 'approved' → service.open increments wrongly.
        """
        import datetime as _dt
        from services.vehicle_snapshot.derive import _AVX_OPEN_STATUSES
        finding = self._make_finding(finding_id="FID-C")
        now = _dt.datetime(2026, 10, 22, 12, 0, tzinfo=_dt.timezone.utc)
        action = self._make_action("FID-C", status="executed")
        ft, at = self._fake_tables([finding], [action])
        result = job.read_fi_queue_items(["FLT-001"], findings_table=ft, actions_table=at, now=now)
        assert result is not None
        row = next((r for r in result if r.get("vin") == "MRDN001"), None)
        assert row is not None
        assert row["status"] not in _AVX_OPEN_STATUSES, \
            f"'executed' must not be in open statuses; got {row['status']!r}"

    def test_expired_finding_no_action_not_open(self):
        """Expired Finding with no action → status 'expired', not in open set.
        Mutation: ignore expires_at → 'pending' (open) instead.
        """
        import datetime as _dt
        from services.vehicle_snapshot.derive import _AVX_OPEN_STATUSES
        now = _dt.datetime(2026, 10, 22, 12, 0, tzinfo=_dt.timezone.utc)
        finding = self._make_finding(expires_at="2026-10-20T00:00:00Z")
        ft, at = self._fake_tables([finding], [])
        result = job.read_fi_queue_items(["FLT-001"], findings_table=ft, actions_table=at, now=now)
        assert result is not None
        row = next((r for r in result if r.get("vin") == "MRDN001"), None)
        assert row is not None
        assert row["status"] not in _AVX_OPEN_STATUSES, \
            f"expired finding must not be open; got {row['status']!r}"

    def test_non_booking_finding_ignored(self):
        """A non-booking action_kind (e.g. acknowledge_only) is not emitted.
        Mutation: emit all findings → non-booking items pollute the open tally.
        """
        import datetime as _dt
        finding = {
            "finding_id": "FID-D", "fleet_id": "FLT-001",
            "recommended_action": {"action_kind": "acknowledge_only"},
            "scope": {"vin": "MRDN001"},
        }
        ft, at = self._fake_tables([finding], [])
        now = _dt.datetime(2026, 10, 22, 12, 0, tzinfo=_dt.timezone.utc)
        result = job.read_fi_queue_items(["FLT-001"], findings_table=ft, actions_table=at, now=now)
        assert result is not None
        assert len(result) == 0, "non-booking finding must produce no item"

    def test_unknown_status_yields_service_open_none(self):
        """Action whose queue_status is 'unknown' → service.open is None.
        Mutation: skip unknown guard in derive_service → open is 0 instead.
        """
        import datetime as _dt
        finding = self._make_finding(finding_id="FID-E")
        now = _dt.datetime(2026, 10, 22, 12, 0, tzinfo=_dt.timezone.utc)
        # A status not in queue_status's table → falls through to 'unknown'
        action = {
            "action_id": job._fiq.decision_id("FID-E"),
            "finding_id": "FID-E",
            "decision": "approved",
            "status": "_synthetic_unknown_for_test",
            "fleet_id": "FLT-001",
        }
        ft, at = self._fake_tables([finding], [action])
        result = job.read_fi_queue_items(["FLT-001"], findings_table=ft, actions_table=at, now=now)
        assert result is not None
        # Drive _build_snapshot_item directly with the VIN-keyed data
        car = _one_car()  # vin=MRDN001
        data = {k: {} for k in ("daily_usage", "energy_usage", "tire_health", "pm_status",
                                  "service_records", "faults", "dms_ros", "cms_svc_history")}
        data["avx_actions"] = {"MRDN001": result}
        item = job._build_snapshot_item(car, "2026-10-22", data, {})
        assert item["service"]["open"] is None, \
            "unknown queue status must yield service.open=None"

    def test_read_failed_returns_none(self):
        """_ReadFailed from _fleet_findings → read_fi_queue_items returns None.
        Mutation: catch _ReadFailed and return [] → caller never marks it failed.
        """
        import datetime as _dt

        class _ErrorTable:
            def query(self, **_kw: Any) -> dict:
                raise job._fiq._ReadFailed("queue_unreadable")

        now = _dt.datetime(2026, 10, 22, 12, 0, tzinfo=_dt.timezone.utc)
        result = job.read_fi_queue_items(
            ["FLT-001"], findings_table=_ErrorTable(), actions_table=_ErrorTable(), now=now,
        )
        assert result is None, "_ReadFailed must return None (failed read)"

    def test_by_fleet_index_once_per_fleet(self):
        """By-fleet index queried exactly once per fleet for findings and actions; no Scan.
        Mutation: scan the table instead → Scan calls detected; len(queries) != 2.
        """
        import datetime as _dt
        ft, at = self._fake_tables([], [])
        now = _dt.datetime(2026, 10, 22, 12, 0, tzinfo=_dt.timezone.utc)
        job.read_fi_queue_items(["FLT-001", "FLT-002"], findings_table=ft, actions_table=at, now=now)
        assert len(ft.queries) == 2, \
            f"Expected 1 findings query per fleet (2 fleets → 2); got {len(ft.queries)}"
        assert len(at.queries) == 2, \
            f"Expected 1 actions query per fleet; got {len(at.queries)}"
        assert all("IndexName" in q for q in ft.queries), "must use index query, not Scan"
        assert all("IndexName" in q for q in at.queries), "must use index query, not Scan"

    def test_pins_module_queue_status(self):
        """read_fi_queue_items calls _fiq.queue_status (module fn), not a local copy.
        Mutation: inline queue_status in job.py → patching _fiq has no effect.
        """
        import datetime as _dt
        called: list = []
        orig = job._fiq.queue_status
        job._fiq.queue_status = lambda *a, **kw: (called.append(True), orig(*a, **kw))[1]
        try:
            finding = self._make_finding()
            ft, at = self._fake_tables([finding], [])
            now = _dt.datetime(2026, 10, 22, 12, 0, tzinfo=_dt.timezone.utc)
            job.read_fi_queue_items(["FLT-001"], findings_table=ft, actions_table=at, now=now)
            assert called, "read_fi_queue_items must call _fiq.queue_status (not a copy)"
        finally:
            job._fiq.queue_status = orig


# ── J-c-1: manual dataThrough in event ───────────────────────────────────────

class TestHandlerManualDate:
    def test_bad_data_through_raises_before_build_clients(self, monkeypatch):
        """handler: dataThrough > yesterday raises ValueError before _build_clients.
        Mutation: move parse after _build_clients → clients built despite bad input.
        """
        clients_built: list = []
        monkeypatch.setattr(job, "_build_clients", lambda: clients_built.append(True) or {})
        with pytest.raises(ValueError):
            job.handler({"dataThrough": "2099-12-31"}, None)
        assert clients_built == [], "_build_clients must not be called for a bad dataThrough"


# ── J-c-2: DMS completed statuses (F-S10) ────────────────────────────────────

class TestDmsCompletedStatuses:
    """read_dms_repair_orders returns only Ready/Delivered/Invoiced rows."""

    @staticmethod
    def _table(rows):
        class _T:
            def scan(self, **_kw: Any) -> dict:
                return {"Items": rows}
        return _T()

    def test_closed_status_not_counted(self):
        """'Closed' is not in the ADP closed list; row must be dropped.
        Mutation: include all statuses → Closed rows count as completed.
        """
        t = self._table([
            {"ro_id": "R1", "vehicle_vin": "V1", "status": "Closed",
             "closed_at": "2026-10-01", "updated_at": "2026-10-01"},
        ])
        assert job.read_dms_repair_orders(dms_table=t) == []

    def test_inprogress_not_counted(self):
        """'InProgress' is not in the ADP closed list."""
        t = self._table([
            {"ro_id": "R2", "vehicle_vin": "V2", "status": "InProgress",
             "closed_at": None, "updated_at": "2026-10-01"},
        ])
        assert job.read_dms_repair_orders(dms_table=t) == []

    def test_completed_not_counted(self):
        """'COMPLETED' is not in the ADP closed list (different from CMS svc history).
        Mutation: add COMPLETED to the status set → COMPLETED ROs count.
        """
        t = self._table([
            {"ro_id": "R3", "vehicle_vin": "V3", "status": "COMPLETED",
             "closed_at": "2026-10-01", "updated_at": None},
        ])
        assert job.read_dms_repair_orders(dms_table=t) == []

    def test_invoiced_with_updated_at_counted_and_dated(self):
        """'Invoiced' with only updated_at → row returned, closed_at = updated_at.
        Mutation: require closed_at to be non-None → Invoiced+updated_at rows dropped.
        """
        t = self._table([
            {"ro_id": "R4", "vehicle_vin": "V4", "status": "Invoiced",
             "closed_at": None, "updated_at": "2026-10-15"},
        ])
        result = job.read_dms_repair_orders(dms_table=t)
        assert len(result) == 1
        assert result[0]["closed_at"] == "2026-10-15", \
            "closed_at must fall back to updated_at when closed_at is None"


# ── J-c-3: CMS service history completed rows only (F-S11) ───────────────────

class TestCmsServiceHistoryCompletedOnly:
    """read_cms_service_history returns only COMPLETED rows."""

    @staticmethod
    def _table(rows):
        class _T:
            def scan(self, **_kw: Any) -> dict:
                return {"Items": rows}
        return _T()

    def test_scheduled_row_not_counted(self):
        """'scheduled' (AVX booking) rows must be filtered out.
        Mutation: return all rows → scheduled rows count as service history.
        """
        t = self._table([
            {"vehicleId": "VEH-1", "serviceDate": "2026-09-01", "status": "scheduled"},
        ])
        result = job.read_cms_service_history(svc_table=t)
        assert result == [], f"scheduled rows must be dropped; got {result}"

    def test_completed_row_counted(self):
        """'COMPLETED' rows are returned (case-insensitive).
        Mutation: filter case-sensitively → 'completed' rows missed.
        """
        t = self._table([
            {"vehicleId": "VEH-1", "serviceDate": "2026-09-01", "status": "COMPLETED"},
            {"vehicleId": "VEH-2", "serviceDate": "2026-09-02", "status": "completed"},
        ])
        result = job.read_cms_service_history(svc_table=t)
        assert len(result) == 2, f"both COMPLETED variants must be returned; got {result}"


# ── J-d-1: job's own by_fleet pager (F-S13, page cap 500) ───────────────────

class TestFiQueuePager:
    """J-d-1: replace _fleet_findings/_fleet_actions with job-owned pager; cap 500."""

    @staticmethod
    def _paged_ft(total_pages: int, fleet_id: str = "FLT-001") -> object:
        """Fake findings table: total_pages pages, one booking finding each."""
        class _T:
            def __init__(self) -> None:
                self.calls: int = 0
            def query(self, **_kw: Any) -> dict:
                page = self.calls
                self.calls += 1
                if page >= total_pages:
                    return {"Items": []}
                item = {
                    "finding_id": f"FID-{page:04d}", "fleet_id": fleet_id,
                    "recommended_action": {"action_kind": "book_fleet_service"},
                    "scope": {"vin": f"VIN-{page:04d}"},
                }
                out: dict = {"Items": [item]}
                if page < total_pages - 1:
                    out["LastEvaluatedKey"] = {"token": str(page)}
                return out
        return _T()

    @staticmethod
    def _empty_at() -> object:
        class _AT:
            def query(self, **_kw: Any) -> dict:
                return {"Items": []}
        return _AT()

    def test_eleven_pages_read_in_full(self):
        """11 pages of findings read to completion; all items collected.
        Mutation: cap at 10 → 11th page not read → fewer than 11 items.
        """
        import datetime as _dt
        now = _dt.datetime(2026, 10, 22, tzinfo=_dt.timezone.utc)
        result = job.read_fi_queue_items(
            ["FLT-001"],
            findings_table=self._paged_ft(11),
            actions_table=self._empty_at(),
            now=now,
        )
        assert result is not None, "11 pages must not exceed the page cap"
        assert len(result) == 11, f"expected 11 items (one per page), got {len(result)}"

    def test_501_pages_is_failed_read(self):
        """501 pages of findings (page cap 500) → failed read (None).
        Mutation: raise cap to 501 → result is not None (reads succeed).
        """
        import datetime as _dt
        class _Inf:
            def query(self, **_kw: Any) -> dict:
                return {"Items": [], "LastEvaluatedKey": {"token": "x"}}
        now = _dt.datetime(2026, 10, 22, tzinfo=_dt.timezone.utc)
        result = job.read_fi_queue_items(
            ["FLT-001"],
            findings_table=_Inf(),
            actions_table=self._empty_at(),
            now=now,
        )
        assert result is None, "501 pages must be a failed read"

    def test_findings_query_kwargs_pinned(self):
        """Findings query must use by_fleet index, booking FilterExpression, projection.
        Mutation: remove FilterExpression → non-booking items returned from DDB.
        """
        import datetime as _dt
        captured: list[dict] = []
        class _Cap:
            def query(self, **kw: Any) -> dict:
                captured.append(kw)
                return {"Items": []}
        now = _dt.datetime(2026, 10, 22, tzinfo=_dt.timezone.utc)
        job.read_fi_queue_items(
            ["FLT-001"],
            findings_table=_Cap(),
            actions_table=_Cap(),
            now=now,
        )
        assert captured, "findings query must be called"
        kw = captured[0]
        assert kw.get("IndexName") == "by_fleet", "must use by_fleet index"
        assert "FilterExpression" in kw, "findings must have a FilterExpression"
        assert "action_kind" in kw["FilterExpression"], "FilterExpression must filter action_kind"
        assert "ProjectionExpression" in kw, "findings must have a ProjectionExpression"
        proj = kw["ProjectionExpression"]
        for field in ("finding_id", "expires_at", "recommended_action"):
            assert field in proj, f"ProjectionExpression must include {field}"


# ── J-d-2: out-of-range readings set to None (F-S14) ─────────────────────────

class TestOutOfRangeReadings:
    """J-d-2: F-S14 values outside valid range → None; counted in rejected_counts."""

    def test_soc_above_100_set_to_none(self):
        """end_soc_pct 700.0 (live edge case) → None; rejection counted.
        Mutation: skip range check → 700.0 stored in snapshot.
        """
        raw = {
            "energy_usage": [{"vin": "V1", "state_of_health_pct": 95.2,
                               "end_soc_pct": 700.0, "battery_age_days": 100}],
            "tire_health": [], "daily_usage": [],
        }
        rejected = job._apply_range_checks(raw)
        assert raw["energy_usage"][0]["end_soc_pct"] is None, \
            "end_soc_pct 700.0 must be set to None (out of [0,100])"
        assert rejected.get("end_soc_pct", 0) == 1, \
            "one end_soc_pct rejection must be counted"

    def test_negative_total_miles_set_to_none(self):
        """total_miles below 0 → None; rejection counted.
        Mutation: skip lower-bound check → negative miles stored.
        """
        raw = {
            "daily_usage": [{"vin": "V1", "total_miles": -5.0, "last_date": "2026-10-22"}],
            "energy_usage": [], "tire_health": [],
        }
        rejected = job._apply_range_checks(raw)
        assert raw["daily_usage"][0]["total_miles"] is None, \
            "total_miles -5.0 must be set to None (below 0)"
        assert rejected.get("total_miles", 0) == 1

    def test_in_range_values_unchanged(self):
        """Values within valid range are not modified or counted.
        Mutation: reject all values → valid readings wiped.
        """
        raw = {
            "energy_usage": [{"vin": "V1", "state_of_health_pct": 95.2,
                               "end_soc_pct": 80.0, "battery_age_days": 100}],
            "tire_health": [{"vin": "V1", "tread_depth_mm": 6.0, "pressure_psi_avg": 35.0}],
            "daily_usage": [{"vin": "V1", "total_miles": 100.0}],
        }
        rejected = job._apply_range_checks(raw)
        assert raw["energy_usage"][0]["state_of_health_pct"] == 95.2
        assert raw["tire_health"][0]["tread_depth_mm"] == 6.0
        assert rejected == {}

    def test_run_result_includes_rejected_counts(self):
        """run() result includes rejected_counts when range violations occur.
        Mutation: omit rejected_counts from result → EMF has no RejectedValues.
        """
        adp_batch = ({
            "energy_usage": [{"vin": "MRDN001", "usage_date": "2026-10-22",
                               "state_of_health_pct": 95.2,
                               "end_soc_pct": 700.0, "battery_age_days": 100}],
            **{k: [] for k in ("daily_usage", "tire_health", "pm_status",
                               "faults", "service_records")},
            "managed_vins": [{"vin": "MRDN001"}],
        }, {})
        result = job.run("2026-10-22", adp_batch,
                         {"cars": lambda: [_one_car()], **_empty_readers()},
                         lambda items: len(items))
        assert "rejected_counts" in result, "run() must return rejected_counts"
        assert result["rejected_counts"].get("end_soc_pct", 0) == 1, \
            "end_soc_pct rejection must appear in rejected_counts"


# ── J-d-3: completed dates normalized to YYYY-MM-DD (F-S15) ─────────────────

class TestCompletedDateNormalization:
    """J-d-3: F-S15 CMS serviceDate and DMS closed_at/updated_at are ISO timestamps;
    must be truncated to YYYY-MM-DD; unparsable rows dropped and counted."""

    def test_cms_service_date_normalized_to_date_string(self):
        """CMS serviceDate ISO timestamp → YYYY-MM-DD; completedAsOf is a date string.
        Mutation: skip normalization → completedAsOf is a full ISO timestamp.
        """
        written = []
        readers = {
            "cars": lambda: [_one_car()],
            **_empty_readers(),
            "cms_svc_history": lambda: [
                {"vehicleId": "VEH-001",
                 "serviceDate": "2024-12-19T15:38:09.765384+00:00",
                 "status": "COMPLETED"},
            ],
        }
        job.run("2026-10-22", _empty_adp_batch(), readers,
                lambda items: written.extend(items) or len(items))
        assert written
        svc = written[0].get("service", {})
        caf = svc.get("completedAsOf")
        assert caf is not None, "completedAsOf must not be None"
        import re
        assert re.match(r"^\d{4}-\d{2}-\d{2}$", str(caf)), \
            f"completedAsOf must be YYYY-MM-DD; got {caf!r}"

    def test_dms_unparsable_date_row_dropped(self):
        """DMS row with unparsable closed_at → row dropped, completed stays 0.
        Mutation: keep unparsable rows → completedAsOf is garbage string.
        """
        written = []
        readers = {
            "cars": lambda: [_one_car()],
            **_empty_readers(),
            "dms_ros": lambda: [
                {"ro_id": "R1", "vehicle_vin": "MRDN001",
                 "status": "Invoiced", "closed_at": "NOT_A_DATE"},
            ],
        }
        job.run("2026-10-22", _empty_adp_batch(), readers,
                lambda items: written.extend(items) or len(items))
        assert written
        svc = written[0].get("service", {})
        assert svc.get("completed") == 0, \
            f"unparsable DMS date must drop the row; completed={svc.get('completed')}"

    def test_rejected_counts_include_unparsable_dms_date(self):
        """run() rejected_counts includes count of dropped DMS date rows.
        Mutation: skip counting → rejected_counts is empty.
        """
        readers = {
            "cars": lambda: [_one_car()],
            **_empty_readers(),
            "dms_ros": lambda: [
                {"ro_id": "R1", "vehicle_vin": "MRDN001",
                 "status": "Invoiced", "closed_at": "BAD"},
            ],
        }
        result = job.run("2026-10-22", _empty_adp_batch(), readers,
                         lambda items: len(items))
        assert result.get("rejected_counts", {}).get("dms_date", 0) >= 1, \
            "unparsable DMS date must be counted in rejected_counts"


# ── J-d-4: failure logging and run report line (F-S12) ───────────────────────

class TestFailureLogging:
    """J-d-4: F-S12 every failed read logged; run ends with a report line."""

    def test_failed_adp_read_logs_source_and_reason(self, capsys):
        """ADP FAILED state → log line with 'vehicleSnapshot read failed', source=, reason=.
        Mutation: remove log call → no output; operator can't diagnose failure.
        """
        a = _LoggingAthena(state_seq=["FAILED"])
        job._run_adp_batch(athena=a, **_BATCH_KWARGS)
        out = capsys.readouterr().out
        assert "vehicleSnapshot read failed" in out, \
            "failed ADP read must print a log line"
        assert "source=" in out, "log line must name the source"
        assert "reason=" in out, "log line must state the reason"

    def test_run_ends_with_report_line(self, capsys):
        """run() always ends with a vehicleSnapshot report line.
        Mutation: remove report call → operator can't see run stats.
        """
        readers = {"cars": lambda: [], **_empty_readers()}
        job.run("2026-10-22", _empty_adp_batch(), readers, lambda _: 0)
        out = capsys.readouterr().out
        assert "vehicleSnapshot report" in out, "run() must emit a report line"
        assert "cars=" in out
        assert "written=" in out
        assert "dataThrough=" in out

    def test_report_line_includes_failed_keys(self, capsys):
        """Report line names the failed sources.
        Mutation: report empty failed list → operator can't tell what failed.
        """
        readers = {
            "cars": lambda: [_one_car()],
            **_empty_readers(),
            "dms_ros": lambda: None,
        }
        job.run("2026-10-22", _empty_adp_batch(), readers, lambda _: 0)
        out = capsys.readouterr().out
        lines = [l for l in out.splitlines() if "vehicleSnapshot report" in l]
        assert lines, "report line must be emitted"
        assert "dms_ros" in lines[0], "failed source must appear in the report line"

    def test_no_vin_in_log_output(self, capsys):
        """Log and report output must never contain VIN values.
        Mutation: add vin to report → VINs appear in CloudWatch logs (spec Constraints).
        """
        readers = {"cars": lambda: [_one_car()], **_empty_readers()}
        job.run("2026-10-22", _empty_adp_batch(), readers,
                lambda items: len(items))
        out = capsys.readouterr().out
        assert "MRDN001" not in out, "VIN values must never appear in log output"


# ── Fix1 W7: actions query kwargs pinned; declined+guardrail → blocked ────────

class TestActionsQueryKwargsPinned:
    """W7: _fi_fleet_actions query kwargs (index, key condition, projection incl audit_trail)
    are pinned so J10 (drop audit_trail) fails.
    """

    @staticmethod
    def _cap_actions() -> tuple:
        """Return (captured list, fake actions table) that records query kwargs."""
        captured: list[dict] = []

        class _Cap:
            def query(self, **kw: Any) -> dict:
                captured.append(kw)
                return {"Items": []}

        return captured, _Cap()

    def test_actions_query_kwargs_pinned(self):
        """_fi_fleet_actions must use by_fleet index and project audit_trail.
        Mutation J10: drop audit_trail → projection no longer contains it → test fails.
        """
        import datetime as _dt
        captured, at = self._cap_actions()

        class _EmptyFT:
            def query(self, **_kw: Any) -> dict:
                return {"Items": []}

        now = _dt.datetime(2026, 10, 22, 12, 0, tzinfo=_dt.timezone.utc)
        job.read_fi_queue_items(["FLT-X"], findings_table=_EmptyFT(), actions_table=at, now=now)
        assert captured, "actions query must be called"
        kw = captured[0]
        assert kw.get("IndexName") == "by_fleet", "actions must use by_fleet index"
        assert "KeyConditionExpression" in kw, "actions must have KeyConditionExpression"
        proj = kw.get("ProjectionExpression", "")
        assert "audit_trail" in proj, (
            "ProjectionExpression must include audit_trail so "
            "guardrail-blocked declined actions are classified as 'blocked' not 'refused'"
        )
        assert "action_id" in proj
        assert "decision" in proj

    def test_declined_guardrail_g1_is_blocked(self):
        """A declined-status action whose last audit entry has guardrail='G1'
        is open ('blocked'), not closed ('refused').
        Mutation J10: drop audit_trail from projection → action has no trail → 'refused'.
        """
        import datetime as _dt

        class _FakeFindingsTable:
            def query(self, **_kw: Any) -> dict:
                finding = {
                    "finding_id": "FID-G1",
                    "fleet_id": "FLT-G",
                    "recommended_action": {"action_kind": "book_fleet_service"},
                    "scope": {"vin": "VIN-G1"},
                }
                return {"Items": [finding]}

        class _FakeActionsTable:
            def query(self, **_kw: Any) -> dict:
                action = {
                    "action_id": job._fiq.decision_id("FID-G1"),
                    "fleet_id": "FLT-G",
                    "decision": "approved",
                    "status": "declined",
                    "audit_trail": [{"guardrail": "G1", "failure_reason": None}],
                }
                return {"Items": [action]}

        now = _dt.datetime(2026, 10, 22, 12, 0, tzinfo=_dt.timezone.utc)
        result = job.read_fi_queue_items(
            ["FLT-G"],
            findings_table=_FakeFindingsTable(),
            actions_table=_FakeActionsTable(),
            now=now,
        )
        assert result is not None
        row = next((r for r in result if r.get("vin") == "VIN-G1"), None)
        assert row is not None, "guardrail-blocked finding must produce an item"
        assert row["status"] == "blocked", (
            f"declined action with guardrail G1 must be 'blocked' (open); got {row['status']!r}"
        )


# ── Fix1 S7: empty dataThrough means yesterday ───────────────────────────────

class TestHandlerEmptyDataThrough:
    """S7: empty or missing dataThrough means yesterday; test both."""

    def _monkeypatched_handler(self, monkeypatch, event):
        """Run handler with monkeypatched run/_build_clients; return data_through used."""
        captured: list[str] = []

        def _fake_run(dt, *_a, **_kw):
            captured.append(dt)
            return {"cars": 1, "written": 1, "failed_reads": {}, "rejected_counts": {}}

        monkeypatch.setattr(job, "run", _fake_run)
        monkeypatch.setattr(job, "_run_adp_batch",
                            lambda **_kw: ({k: [] for k in job._ADP_KEYS}, {}))
        monkeypatch.setattr(job, "_build_clients",
                            lambda: {
                                "stage": "staging", "adp_stage": "staging",
                                "workgroup": "w", "results_s3": "s3://x/",
                                "athena": None, "vehicles_table": None,
                                "snapshot_table_name": "s", "ddb_client": None,
                                "svc_history_table": None,
                                "avx_findings_table": None,
                                "avx_actions_table": None, "dms_ro_table": None,
                            })
        job.handler(event, None)
        return captured[0] if captured else None

    def test_missing_data_through_uses_yesterday(self, monkeypatch):
        """handler({}) → data_through = yesterday (UTC).
        Mutation: use date.today() → wrong date on Lambda running near midnight UTC.
        """
        import datetime as _dt
        dt_used = self._monkeypatched_handler(monkeypatch, {})
        yesterday = (_dt.datetime.now(_dt.timezone.utc).date() - _dt.timedelta(days=1)).isoformat()
        assert dt_used == yesterday, f"missing dataThrough must use yesterday; got {dt_used!r}"

    def test_empty_data_through_uses_yesterday(self, monkeypatch):
        """handler({'dataThrough': ''}) → data_through = yesterday (not ValueError).
        Mutation: keep `is not None` check → fromisoformat('') raises ValueError.
        """
        import datetime as _dt
        dt_used = self._monkeypatched_handler(monkeypatch, {"dataThrough": ""})
        yesterday = (_dt.datetime.now(_dt.timezone.utc).date() - _dt.timedelta(days=1)).isoformat()
        assert dt_used == yesterday, f"empty dataThrough must use yesterday; got {dt_used!r}"


# ── Fix1 S2: failed vehicles Scan logs source=cars and re-raises ─────────────

class TestVehiclesScanFailureLogs:
    """S2: a failed cars Scan logs 'vehicleSnapshot read failed source=cars reason=...'
    and then re-raises so the alarm fires.
    """

    def test_scan_exception_logs_source_cars(self, capsys):
        """run(): when scan_managed_cars raises, log line has source=cars.
        Mutation: remove log call → no log line emitted before the raise.
        """
        def _bad_scan():
            raise RuntimeError("DDB unavailable")

        readers = {"cars": _bad_scan, **_empty_readers()}
        with pytest.raises(Exception):
            job.run("2026-10-22", _empty_adp_batch(), readers, lambda _: 0)
        out = capsys.readouterr().out
        assert "vehicleSnapshot read failed" in out, "must log failure"
        assert "source=cars" in out, "must name source=cars"
        assert "reason=" in out, "must state reason"

    def test_scan_exception_re_raises(self):
        """run(): cars Scan exception propagates out of run().
        Mutation: swallow the exception → alarm never fires.
        """
        def _bad_scan():
            raise RuntimeError("DDB unavailable")

        readers = {"cars": _bad_scan, **_empty_readers()}
        with pytest.raises(RuntimeError, match="DDB unavailable"):
            job.run("2026-10-22", _empty_adp_batch(), readers, lambda _: 0)




# ── Fix1 S3: _batch_write caps retries at 8 and raises with remaining count ──

class TestBatchWriteRetryCap:
    """S3: _batch_write caps UnprocessedItems retries at 8 rounds; raises with count."""

    @staticmethod
    def _always_unprocessed(table_name: str) -> object:
        """Fake DDB client: always returns 1 UnprocessedItem per call."""
        class _C:
            def batch_write_item(self, RequestItems=None, **_kw):
                return {"UnprocessedItems": {table_name: [RequestItems[table_name][0]]}}
        return _C()

    def test_raises_after_8_retry_rounds(self, monkeypatch):
        """After 8 retry rounds of UnprocessedItems, _batch_write raises RuntimeError.
        Mutation: remove cap → infinite retry under throttling.
        """
        monkeypatch.setattr(job.time, "sleep", lambda _: None)
        ddb = self._always_unprocessed("snap")
        writer = job._make_writer(ddb, "snap")
        with pytest.raises(RuntimeError, match="UnprocessedItems"):
            writer([{"vehicleId": "VEH-001"}])

    def test_raises_with_remaining_count(self, monkeypatch):
        """RuntimeError message includes the number of items still unprocessed.
        Mutation: raise with count=0 → operator can't tell how many were lost.
        """
        monkeypatch.setattr(job.time, "sleep", lambda _: None)
        ddb = self._always_unprocessed("snap")
        writer = job._make_writer(ddb, "snap")
        try:
            writer([{"vehicleId": "VEH-001"}])
            assert False, "should have raised"
        except RuntimeError as exc:
            assert "1" in str(exc), \
                f"error message must include remaining item count; got {exc!r}"

    def test_no_cap_when_all_written_first_try(self):
        """No retry and no error when all items are written on the first attempt."""
        class _C:
            def batch_write_item(self, **_kw):
                return {"UnprocessedItems": {}}

        writer = job._make_writer(_C(), "snap")
        result = writer([{"vehicleId": "VEH-001"}])
        assert result == 1


# ── Fix1 S1: null value → null asOf in every {value, asOf} block ─────────────

class TestNullValueNullAsOf:
    """S1: a value block with value=None has asOf=None (pinned item contract).
    Post-processed in _build_snapshot_item after derive_*.
    """

    def test_range_rejected_charge_has_null_asof(self):
        """end_soc_pct range-rejected (700 → None) → batteryCharge.asOf is None.
        Mutation: skip post-process → batteryCharge.asOf is the usage_date (non-null).
        """
        written = []
        car = _one_car()
        # energy row with out-of-range charge (will be nulled by _apply_range_checks)
        adp_batch = ({
            "energy_usage": [{"vin": "MRDN001", "usage_date": "2026-09-25",
                               "state_of_health_pct": 95.2,
                               "end_soc_pct": 700.0,   # out-of-range → None
                               "battery_age_days": 100}],
            **{k: [] for k in ("daily_usage", "tire_health", "pm_status",
                               "faults", "service_records")},
            "managed_vins": [{"vin": "MRDN001"}],
        }, {})
        readers = {"cars": lambda: [car], **_empty_readers()}
        job.run("2026-10-22", adp_batch, readers,
                lambda items: written.extend(items) or len(items))
        assert written
        bc = written[0].get("batteryCharge", {})
        assert bc.get("value") is None, "end_soc_pct 700 must be nulled"
        assert bc.get("asOf") is None, (
            f"batteryCharge.asOf must be None when value is None; got {bc.get('asOf')!r}"
        )


# ── Fix1 S8: unparsable service-record count → failed read for service_records ─

class TestUnparsableServiceRecordCount:
    """S8: when a service_records row has an unparsable count (None after _to_int),
    the service_records product is a failed read, not completed=0.
    """

    def test_unparsable_count_is_failed_read(self):
        """service_records row with count=None (unparsable) → failed read → run writes nothing.
        Mutation: use count=0 instead → run proceeds and writes 0 completed (wrong).
        """
        # Inject a service_records row whose count is None (as if _to_int('NOT_A_NUM') returned None)
        adp_batch = ({
            **{k: [] for k in ("daily_usage", "energy_usage", "tire_health",
                               "pm_status", "faults")},
            "service_records": [{"vin": "MRDN001", "count": None, "last_date": "2026-10-22"}],
            "managed_vins": [{"vin": "MRDN001"}],
        }, {})
        readers = {"cars": lambda: [_one_car()], **_empty_readers()}
        result = job.run("2026-10-22", adp_batch, readers, lambda items: len(items))
        # A failed read means written=0 (D-S1)
        assert result.get("failed_reads", {}).get("service_records"), (
            "unparsable service-record count must be a failed read"
        )
        assert result["written"] == 0, "failed read must prevent writing"


# ── Fix1 W2: negative miles handled; NULL total_miles → null odometer ─────────

class TestNegativeMilesHandling:
    """W2: daily_usage sums only non-negative rows; NULL sum → null odometer; run completes.
    """

    def test_daily_usage_sql_uses_case_for_negative_rows(self):
        """daily_usage SQL must filter negative rows via CASE WHEN miles_driven >= 0.
        Mutation: revert to SUM(miles_driven) → negative miles included in sum.
        """
        sql, _ = job._daily_usage_sql("staging", "2026-10-22")
        sql_upper = sql.upper()
        assert "CASE" in sql_upper, "must use CASE to exclude negative rows"
        assert ">= 0" in sql_upper, "must filter miles_driven >= 0 in CASE"
        assert "MILES_DRIVEN" in sql_upper, "CASE must reference miles_driven"

    def test_daily_usage_sql_counts_negative_rows(self):
        """daily_usage SQL must count negative rows in negative_rows column.
        Mutation: remove COUNT_IF → negative_rows not in rejected_counts.
        """
        sql, _ = job._daily_usage_sql("staging", "2026-10-22")
        sql_upper = sql.upper()
        assert "NEGATIVE_ROWS" in sql_upper, "must include negative_rows column"
        # Should use COUNT or COUNT_IF
        assert "COUNT" in sql_upper

    def test_run_bad_car_null_odometer_good_car_written(self):
        """One car with total_miles=-5 (→ None after range check) and one good car.
        run() completes; bad car has null odometer; good car is written with a value.
        Mutation: crash on None total_miles → run raises, nothing written.
        """
        from decimal import Decimal
        bad_car = {
            "vehicleId": "VEH-BAD", "vin": "BAD001",
            "startingFacts": {
                "startOdometerMi": Decimal("1000"),
                "inServiceDate": "2025-01-01",
                "batteryCapacityKwh": Decimal("100"),
                "batteryStartSohPct": Decimal("100"),
            },
        }
        good_car = _one_car()  # vin=MRDN001
        adp_batch = ({
            "daily_usage": [
                {"vin": "BAD001", "total_miles": -5.0, "last_date": "2026-10-22",
                 "negative_rows": 1},
                {"vin": "MRDN001", "total_miles": 200.0, "last_date": "2026-10-22",
                 "negative_rows": 0},
            ],
            **{k: [] for k in ("energy_usage", "tire_health", "pm_status",
                               "faults", "service_records")},
            "managed_vins": [{"vin": "BAD001"}, {"vin": "MRDN001"}],
        }, {})
        written = []
        readers = {"cars": lambda: [bad_car, good_car], **_empty_readers()}
        result = job.run("2026-10-22", adp_batch, readers,
                         lambda items: written.extend(items) or len(items))
        assert result["written"] == 2, f"both cars must be written; got {result['written']}"
        by_vin = {item["vin"]: item for item in written}
        bad = by_vin.get("BAD001", {})
        good = by_vin.get("MRDN001", {})
        assert bad.get("odometer", {}).get("value") is None, \
            f"bad car odometer must be null; got {bad.get('odometer')}"
        assert bad.get("odometer", {}).get("asOf") is None, \
            "bad car odometer.asOf must be null when value is null"
        assert good.get("odometer", {}).get("value") is not None, \
            f"good car odometer must have a value; got {good.get('odometer')}"


# ── Fix1 W3: drop DMS and CMS rows dated after data_through ─────────────────

class TestDataThroughBoundingCompletedRows:
    """W3: after date normalization, DMS and CMS rows dated after data_through are dropped."""

    def test_dms_row_after_data_through_dropped(self):
        """DMS row closed_at after data_through → not counted (D-S2: reads end at yesterday).
        Mutation: skip bounding → future RO counted as completed.
        """
        written = []
        readers = {
            "cars": lambda: [_one_car()],
            **_empty_readers(),
            "dms_ros": lambda: [
                {"ro_id": "R1", "vehicle_vin": "MRDN001",
                 "status": "Invoiced", "closed_at": "2026-10-24"},  # after data_through
            ],
        }
        job.run("2026-10-22", _empty_adp_batch(), readers,
                lambda items: written.extend(items) or len(items))
        assert written
        svc = written[0].get("service", {})
        assert svc.get("completed") == 0, \
            f"DMS row after data_through must be dropped; completed={svc.get('completed')}"

    def test_cms_row_after_data_through_dropped(self):
        """CMS serviceDate after data_through → not counted.
        Mutation: skip bounding → future service appointment counted.
        """
        written = []
        readers = {
            "cars": lambda: [_one_car()],
            **_empty_readers(),
            "cms_svc_history": lambda: [
                {"vehicleId": "VEH-001", "serviceDate": "2026-10-30",
                 "status": "COMPLETED"},  # after data_through
            ],
        }
        job.run("2026-10-22", _empty_adp_batch(), readers,
                lambda items: written.extend(items) or len(items))
        assert written
        svc = written[0].get("service", {})
        assert svc.get("completed") == 0, \
            f"CMS row after data_through must be dropped; completed={svc.get('completed')}"

    def test_row_on_data_through_included(self):
        """A DMS row exactly on data_through IS included (≤ not <).
        Mutation: use < instead of ≤ → same-day rows dropped.
        """
        written = []
        readers = {
            "cars": lambda: [_one_car()],
            **_empty_readers(),
            "dms_ros": lambda: [
                {"ro_id": "R2", "vehicle_vin": "MRDN001",
                 "status": "Invoiced", "closed_at": "2026-10-22"},  # == data_through
            ],
        }
        job.run("2026-10-22", _empty_adp_batch(), readers,
                lambda items: written.extend(items) or len(items))
        assert written
        svc = written[0].get("service", {})
        assert svc.get("completed") == 1, \
            f"DMS row on data_through must be included; completed={svc.get('completed')}"


# ── Fix1 W1: per-builder cv restriction in body; no-VIN-literal for all builders ─

class TestManagedCVRestrictionInBody:
    """W1: each ADP query must restrict to managed VINs via cv in the query BODY
    (not only in the CTE definition), so J14 (drop energy cv) and J15 (drop PM cv) fail.
    """

    @pytest.mark.parametrize("get_sql,name", _ADP_SQL_BUILDERS)
    def test_cv_restriction_in_query_body(self, get_sql, name):
        """SQL must restrict to managed VINs via cv: inner JOIN cv, or vin IN (SELECT vin FROM cv),
        or direct SELECT FROM cv (managed_vins). Outer joins (LEFT/RIGHT/FULL) must not appear.
        Mutations J14/J15: drop the cv filter → whole-population read.
        Mutation W1d: faults JOIN cv → LEFT JOIN cv → outer-join assertion fails.
        """
        import re
        sql = get_sql()
        # Any of these forms is acceptable
        has_inner_join_cv = bool(re.search(r'\bJOIN\s+cv\b', sql, re.IGNORECASE))
        has_vin_in_cv = bool(re.search(
            r'\bvin\s+IN\s*\(\s*SELECT\s+vin\s+FROM\s+cv\s*\)', sql, re.IGNORECASE))
        has_from_cv = bool(re.search(r'\bFROM\s+cv\b', sql, re.IGNORECASE))
        # Outer joins to cv are NOT acceptable
        has_outer_join_cv = bool(re.search(
            r'\b(LEFT|RIGHT|FULL)\s+(OUTER\s+)?JOIN\s+cv\b', sql, re.IGNORECASE))
        assert has_inner_join_cv or has_vin_in_cv or has_from_cv, (
            f"{name}: SQL must restrict to cv-managed VINs via "
            f"JOIN cv, vin IN (SELECT vin FROM cv), or FROM cv"
        )
        assert not has_outer_join_cv, (
            f"{name}: outer JOIN cv (LEFT/RIGHT/FULL) is not acceptable; "
            f"must be an inner join or subquery"
        )

    # Per-builder exact restriction patterns (W1e-g).
    # Pin the exact clause on each builder's own alias so CROSS JOIN, NOT IN, EXISTS survive.
    _BUILDER_RESTRICTION_PATTERNS = [
        (lambda: job._daily_usage_sql("staging", "2026-10-22")[0],
         "daily_usage",   r"JOIN cv ON cv\.vin = du\.vin"),
        (lambda: job._energy_usage_sql("staging", "2026-10-22")[0],
         "energy_usage",  r"e2\.vin IN \(SELECT vin FROM cv\)"),
        (lambda: job._tire_health_sql("staging", "2026-10-22")[0],
         "tire_health",   r"t2\.vin IN \(SELECT vin FROM cv\)"),
        (lambda: job._faults_sql("staging", "2026-10-22")[0],
         "faults",        r"f\.vin IN \(SELECT vin FROM cv\)"),
        (lambda: job._service_records_sql("staging", "2026-10-22")[0],
         "service_records", r"JOIN cv ON cv\.vin = s2\.vin"),
        (lambda: job._pm_status_sql("staging", "2026-10-22")[0],
         "pm_status",     r"p\.vin IN \(SELECT vin FROM cv\)"),
    ]

    @pytest.mark.parametrize("get_sql,name,pattern", _BUILDER_RESTRICTION_PATTERNS)
    def test_exact_cv_restriction_per_builder(self, get_sql, name, pattern):
        """Each builder must use its exact table-alias restriction on cv.
        Mutations W1e (NOT IN), W1f (CROSS JOIN), W1g (EXISTS) must all fail.
        """
        import re
        sql = get_sql()
        assert re.search(pattern, sql, re.IGNORECASE), (
            f"{name}: exact cv restriction '{pattern}' not found in SQL"
        )

    @pytest.mark.parametrize("get_sql,name", _ADP_SQL_BUILDERS)
    def test_no_vin_literal_in_all_builders(self, get_sql, name):
        """No ADP builder must contain a literal VIN IN list.
        Mutation: add WHERE vin IN ('MRDN001') → this test fails.
        """
        import re
        sql = get_sql()
        assert not re.search(r"IN\s*\(\s*'[A-Z0-9]", sql, re.IGNORECASE), (
            f"{name} SQL must not contain a literal VIN IN list"
        )


# ── Fix1 W4: cv restricted to managed tier; managed_vins product; run() skips non-managed ─

class TestManagedVinsProduct:
    """W4 (option a): cv CTE joins vin_cms_fleet tier='managed'; managed_vins = SELECT vin FROM cv.
    run() writes only cars whose VIN is in managed_vins; others skipped and counted.
    """

    def test_managed_cte_joins_vin_cms_fleet(self):
        """_managed_cte must join vin_cms_fleet and filter tier='managed'.
        Mutation: remove the tier filter → fact cars outside managed set included.
        """
        cte = job._managed_cte("staging")
        cte_upper = cte.upper()
        assert "VIN_CMS_FLEET" in cte_upper, (
            "_managed_cte must join vin_cms_fleet to restrict to managed tier"
        )
        assert "MANAGED" in cte_upper, (
            "_managed_cte must filter tier='managed'"
        )

    def test_managed_vins_sql_is_select_vin_from_cv(self):
        """managed_vins SQL must be SELECT vin FROM cv.
        Mutation: SELECT * → extra columns cause converter to miss vins.
        """
        sql, params = job._managed_vins_sql("staging")
        assert "SELECT" in sql.upper()
        assert "VIN" in sql.upper()
        assert "FROM cv" in sql or "FROM CV" in sql.upper()
        assert params is None or not params, "managed_vins needs no execution parameter"

    def test_fact_car_outside_managed_not_written(self):
        """A car with startingFacts but VIN not in managed_vins → not written; counted.
        Mutation: skip managed_vins filter → non-managed cars written.
        """
        # Two cars: one managed (in managed_vins), one not
        managed_car = _one_car()       # vin=MRDN001
        non_managed = {
            "vehicleId": "VEH-002", "vin": "NM0002",
            "startingFacts": {
                "startOdometerMi": 1000,
                "inServiceDate": "2025-01-01",
            },
        }
        adp_batch = ({
            **{k: [] for k in ("daily_usage", "energy_usage", "tire_health",
                               "pm_status", "faults", "service_records")},
            "managed_vins": [{"vin": "MRDN001"}],  # only MRDN001 is managed
        }, {})
        written = []
        readers = {"cars": lambda: [managed_car, non_managed], **_empty_readers()}
        result = job.run("2026-10-22", adp_batch, readers,
                         lambda items: written.extend(items) or len(items))
        assert result["written"] == 1, f"only managed car must be written; got {result}"
        assert written and written[0]["vin"] == "MRDN001", "written car must be MRDN001"
        assert result.get("excluded_cars", 0) == 1, (
            f"non-managed car must be counted as excludedCars; got {result}"
        )

    def test_failed_managed_vins_is_failed_read(self):
        """A failed managed_vins read is a failed read → nothing written (D-S1).
        Mutation: ignore failed managed_vins → run proceeds with unfiltered cars.
        """
        adp_batch = ({
            **{k: [] for k in ("daily_usage", "energy_usage", "tire_health",
                               "pm_status", "faults", "service_records")},
            "managed_vins": None,  # will be in failed_keys via adp_failed
        }, {"managed_vins": True})
        readers = {"cars": lambda: [_one_car()], **_empty_readers()}
        result = job.run("2026-10-22", adp_batch, readers, lambda items: len(items))
        assert result["written"] == 0, "failed managed_vins must prevent writing"
        assert result.get("failed_reads", {}).get("managed_vins"), (
            "managed_vins failure must be in failed_reads"
        )


# ── Fix2 Warning: excluded cars in report line and EMF record ─────────────────

class TestExcludedCarsReporting:
    """Warning: excluded-car count must appear in the report line and the EMF record."""

    @staticmethod
    def _batch_with_one_managed():
        return ({
            **{k: [] for k in ("daily_usage", "energy_usage", "tire_health",
                               "pm_status", "faults", "service_records")},
            "managed_vins": [{"vin": "MRDN001"}],
        }, {})

    def test_report_line_includes_excluded_cars(self, capsys):
        """Report line must include excludedCars=N when a non-managed car is skipped.
        Mutation: omit excludedCars from report → silent exclusion.
        """
        managed = _one_car()          # vin=MRDN001
        non_managed = {"vehicleId": "VEH-NM", "vin": "NM0099",
                       "startingFacts": {"startOdometerMi": 1000,
                                         "inServiceDate": "2025-01-01"}}
        readers = {"cars": lambda: [managed, non_managed], **_empty_readers()}
        job.run("2026-10-22", self._batch_with_one_managed(), readers,
                lambda items: len(items))
        out = capsys.readouterr().out
        report_lines = [l for l in out.splitlines() if "vehicleSnapshot report" in l]
        assert report_lines, "run() must emit a report line"
        assert "excludedCars=1" in report_lines[0], (
            f"report line must carry excludedCars=1; got: {report_lines[0]!r}"
        )

    def test_emf_record_includes_excluded_cars(self, capsys):
        """_emit_metrics must include ExcludedCars in the EMF record.
        Mutation: omit ExcludedCars from EMF → metric is invisible to alarms.
        """
        import json
        job._emit_metrics(stage="staging", cars=2, written=1,
                          failed_reads={}, excluded_cars=1)
        out = capsys.readouterr().out
        record = json.loads(out.strip())
        assert record.get("ExcludedCars") == 1, (
            f"EMF record must have ExcludedCars=1; got {record.get('ExcludedCars')!r}"
        )
        metrics = record["_aws"]["CloudWatchMetrics"][0]["Metrics"]
        names = [m["Name"] for m in metrics]
        assert "ExcludedCars" in names, (
            f"EMF Metrics list must include ExcludedCars; got {names}"
        )

    def test_handler_emf_line_includes_excluded_cars(self, monkeypatch, capsys):
        """handler() must pass excluded_cars to _emit_metrics so ExcludedCars appears in EMF.
        Mutation EX1: drop excluded_cars= from handler's _emit_metrics call → ExcludedCars=0.
        """
        import json

        monkeypatch.setattr(job, "run",
                            lambda *_a, **_kw: {
                                "cars": 3, "written": 2,
                                "failed_reads": {}, "unavailable_sources": [],
                                "excluded_cars": 1,
                            })
        monkeypatch.setattr(job, "_build_clients",
                            lambda: {
                                "stage": "staging", "adp_stage": "staging",
                                "workgroup": "w", "results_s3": "s3://x/",
                                "athena": None, "vehicles_table": None,
                                "snapshot_table_name": "s", "ddb_client": None,
                                "svc_history_table": None,
                                "avx_findings_table": None,
                                "avx_actions_table": None, "dms_ro_table": None,
                            })
        job.handler({}, None)
        out = capsys.readouterr().out
        emf_lines = [l for l in out.splitlines()
                     if l.strip().startswith("{") and "_aws" in l]
        assert emf_lines, "handler must emit an EMF record line"
        record = json.loads(emf_lines[0])
        assert record.get("ExcludedCars") == 1, (
            f"EMF ExcludedCars must equal 1 (excluded_cars from run result); "
            f"got {record.get('ExcludedCars')!r}"
        )


# ── Fix2 W2c/W2d/odometerNulled: SQL uses COUNT_IF(<0); run-level rejection counts ─

class TestNegativeMilesRunLevel:
    """W2c: run-level test for negative-row counting; W2d: exact COUNT_IF syntax;
    odometerNulled: cars whose total_miles is None are counted in rejected_counts.
    """

    def test_daily_usage_sql_uses_count_if_less_than_zero(self):
        """daily_usage SQL must use COUNT_IF(... < 0) to count negative rows exactly.
        Mutation W2d: COUNT_IF(... > 0) → negative rows counted as positive rows.
        """
        sql, _ = job._daily_usage_sql("staging", "2026-10-22")
        sql_upper = sql.upper()
        assert "COUNT_IF(" in sql_upper, (
            "must use COUNT_IF to count negative-mileage rows"
        )
        assert "< 0" in sql_upper, (
            "COUNT_IF condition must be '< 0' to count negative rows"
        )

    def test_run_rejected_counts_total_miles_equals_negative_rows(self):
        """rejected_counts['total_miles'] reflects negative_rows from daily_usage.
        Mutation W2c: negative_rows not added to rejected_counts → count stays 0.
        """
        # One car with 3 negative rows in the SQL count
        adp_batch = ({
            "daily_usage": [{"vin": "MRDN001", "total_miles": 500.0,
                             "last_date": "2026-10-22", "negative_rows": 3}],
            **{k: [] for k in ("energy_usage", "tire_health", "pm_status",
                               "faults", "service_records")},
            "managed_vins": [{"vin": "MRDN001"}],
        }, {})
        readers = {"cars": lambda: [_one_car()], **_empty_readers()}
        result = job.run("2026-10-22", adp_batch, readers,
                         lambda items: len(items))
        assert result.get("rejected_counts", {}).get("total_miles", 0) == 3, (
            f"rejected_counts['total_miles'] must equal negative_rows=3 exactly; "
            f"got {result.get('rejected_counts')}"
        )

    def test_odometer_nulled_counted_in_rejected_counts(self):
        """Cars whose total_miles is None (all-negative SUM) increment odometerNulled.
        Mutation: skip odometerNulled tracking → silent null odometers.
        """
        bad_car = {
            "vehicleId": "VEH-BAD", "vin": "BAD001",
            "startingFacts": {
                "startOdometerMi": 1000,
                "inServiceDate": "2025-01-01",
            },
        }
        adp_batch = ({
            "daily_usage": [{"vin": "BAD001", "total_miles": None,
                             "last_date": "2026-10-22", "negative_rows": 0}],
            **{k: [] for k in ("energy_usage", "tire_health", "pm_status",
                               "faults", "service_records")},
            "managed_vins": [{"vin": "BAD001"}],
        }, {})
        readers = {"cars": lambda: [bad_car], **_empty_readers()}
        result = job.run("2026-10-22", adp_batch, readers,
                         lambda items: len(items))
        assert result.get("rejected_counts", {}).get("odometerNulled", 0) == 1, (
            f"odometerNulled must equal 1 for exactly one car with total_miles=None; "
            f"got {result.get('rejected_counts')}"
        )


# ── Fix2 W3d: CMS serviceDate == dataThrough must be kept ────────────────────

class TestCMSRowOnDataThroughIncluded:
    """W3d: a CMS service-history row with serviceDate exactly == data_through is kept.
    Mutation W3d: CMS bound uses '<' instead of '<=' → same-day rows dropped.
    """

    def test_cms_row_on_data_through_included(self):
        """CMS serviceDate == data_through → included (≤ not <).
        Mutation W3d: change ≤ to < → this row is dropped → completed=0.
        """
        written = []
        readers = {
            "cars": lambda: [_one_car()],
            **_empty_readers(),
            "cms_svc_history": lambda: [
                {"vehicleId": "VEH-001", "serviceDate": "2026-10-22",
                 "status": "COMPLETED"},  # == data_through
            ],
        }
        job.run("2026-10-22", _empty_adp_batch(), readers,
                lambda items: written.extend(items) or len(items))
        assert written, "run must write the car"
        svc = written[0].get("service", {})
        assert svc.get("completed") == 1, (
            f"CMS row on data_through must be included (≤ not <); "
            f"completed={svc.get('completed')}"
        )


# ── Fix2 Sg3: consecutive no-progress retry cap of 8 ────────────────────────

class TestBatchWriteConsecutiveNoProgressCap:
    """Sg3: retry cap counts consecutive no-progress rounds; resets after progress.
    Cap is 8: a 9th consecutive no-progress round raises with exactly 9 batch_write_item calls;
    5 no-progress + 1 partly-successful + 5 no-progress does not raise (reset).
    """

    def test_9th_consecutive_no_progress_raises(self, monkeypatch):
        """9 consecutive rounds with no progress → RuntimeError after exactly 9 calls.
        Mutation Sg3: cap 8 → 1000 → raise never happens within the test's window.
        """
        monkeypatch.setattr(job.time, "sleep", lambda _: None)
        call_count = [0]

        class _AlwaysFull:
            def batch_write_item(self, RequestItems=None, **_kw):
                call_count[0] += 1
                tn = list(RequestItems.keys())[0]
                return {"UnprocessedItems": {tn: RequestItems[tn]}}

        writer = job._make_writer(_AlwaysFull(), "snap")
        with pytest.raises(RuntimeError, match="consecutive rounds with no progress"):
            writer([{"vehicleId": "VEH-001"}])
        assert call_count[0] == 9, (
            f"writer must call batch_write_item exactly 9 times (1 initial + 8 retries) "
            f"before raising; got {call_count[0]}"
        )

    def test_5_no_progress_1_partial_5_no_progress_no_raise(self, monkeypatch):
        """5 no-progress rounds, 1 partly-successful round, then 5 more no-progress → no raise.
        The partly-successful round resets the consecutive counter to 0.
        Mutation Sg3b: no reset on partly-successful → counter reaches 9 and raises.
        """
        monkeypatch.setattr(job.time, "sleep", lambda _: None)
        call_count = [0]

        class _WriteOnRound6And12:
            """Rounds 1-5: both items unprocessed; round 6: writes first, returns second;
            rounds 7-11: second item unprocessed; round 12: writes second item.
            """
            def batch_write_item(self, RequestItems=None, **_kw):
                call_count[0] += 1
                n = call_count[0]
                tn = list(RequestItems.keys())[0]
                items = RequestItems[tn]
                if n == 6 and len(items) >= 2:
                    # Partly-successful: write first, return rest as unprocessed
                    return {"UnprocessedItems": {tn: items[1:]}}
                if n == 12 and len(items) == 1:
                    # Write the last remaining item
                    return {"UnprocessedItems": {}}
                return {"UnprocessedItems": {tn: items}}

        items = [{"vehicleId": "VEH-A"}, {"vehicleId": "VEH-B"}]
        writer = job._make_writer(_WriteOnRound6And12(), "snap", batch_size=25)
        # Must NOT raise — reset on round 6 means 5 more rounds (7-11) < 8 cap
        written = writer(items)
        assert written == 2, (
            f"both items must be written; got written={written}"
        )

    def test_8_no_progress_then_progress_does_not_raise(self, monkeypatch):
        """8 consecutive no-progress rounds then 1 progress round: no raise.
        Mutation Sg3: counter never resets → raises after 8 even with progress.
        """
        monkeypatch.setattr(job.time, "sleep", lambda _: None)
        call_count = [0]

        class _FailThenSucceed:
            def batch_write_item(self, RequestItems=None, **_kw):
                call_count[0] += 1
                tn = list(RequestItems.keys())[0]
                items = RequestItems[tn]
                # First 8 calls: return all items unprocessed (no progress)
                # 9th call: return no unprocessed items (success)
                if call_count[0] <= 8:
                    return {"UnprocessedItems": {tn: items}}
                return {"UnprocessedItems": {}}

        writer = job._make_writer(_FailThenSucceed(), "snap")
        # Must NOT raise — 8 no-progress rounds then success
        written = writer([{"vehicleId": "VEH-001"}])
        assert written == 1, f"item must be written on the 9th round; got written={written}"

    def test_progress_between_no_progress_rounds_resets_cap(self, monkeypatch):
        """Interleaved progress resets the consecutive-no-progress counter.
        9 batches, each with partial progress (writes 1 of 2) → total retries=9,
        but each round had some progress, so no_progress stays 0 → no raise.
        With unfixed code (count all retries): retries > 8 → raises.
        """
        monkeypatch.setattr(job.time, "sleep", lambda _: None)

        class _AlwaysPartial:
            """Every batch: writes first item, returns second as unprocessed."""
            def batch_write_item(self, RequestItems=None, **_kw):
                tn = list(RequestItems.keys())[0]
                items = RequestItems[tn]
                if len(items) >= 2:
                    # Write first, return rest as unprocessed
                    return {"UnprocessedItems": {tn: items[1:]}}
                # Single item: succeed (prevents infinite loop)
                return {"UnprocessedItems": {}}

        # 20 items in batches of 2 = 10 batches; each batch writes 1, leaves 1
        # → 10 total partial-progress rounds; no_progress never increments
        items = [{"vehicleId": f"VEH-{i:03d}"} for i in range(20)]
        writer = job._make_writer(_AlwaysPartial(), "snap", batch_size=2)
        # Must NOT raise — every round had progress
        written = writer(items)
        assert written == 20, f"all 20 items must be written; got {written}"


# ── Fix2 S8/S2 paths: log lines for service_records failure and cars scan ─────

class TestS8ServiceRecordsLogLine:
    """S8 path: when a service_records row has an unparsable count,
    _log_read_fail must be called for service_records before marking it failed.
    """

    def test_s8_unparsable_count_logs_read_failed(self, capsys):
        """Unparsable service-record count logs 'read failed source=service_records reason=…'.
        Mutation: remove _log_read_fail call → silent failure, no log line.
        """
        adp_batch = ({
            **{k: [] for k in ("daily_usage", "energy_usage", "tire_health",
                               "pm_status", "faults")},
            "service_records": [{"vin": "MRDN001", "count": None,
                                  "last_date": "2026-10-22"}],
            "managed_vins": [{"vin": "MRDN001"}],
        }, {})
        readers = {"cars": lambda: [_one_car()], **_empty_readers()}
        job.run("2026-10-22", adp_batch, readers, lambda items: len(items))
        out = capsys.readouterr().out
        lines = [l for l in out.splitlines() if "read failed" in l]
        assert lines, "must log a 'read failed' line for service_records"
        assert any("source=service_records" in l for l in lines), (
            f"must name source=service_records in log; got: {lines}"
        )
        assert any("reason=" in l for l in lines), (
            f"must state reason= in log; got: {lines}"
        )


class TestS2CarsFailureReportLine:
    """S2 path: when the cars scan raises, run() logs the report line before re-raising."""

    def test_scan_exception_prints_report_line(self, capsys):
        """Cars scan exception → run() logs report line before re-raising.
        Mutation: skip report line → operator sees no summary on alarm firing.
        """
        def _bad_scan():
            raise RuntimeError("DDB unavailable")

        readers = {"cars": _bad_scan, **_empty_readers()}
        with pytest.raises(RuntimeError):
            job.run("2026-10-22", _empty_adp_batch(), readers, lambda _: 0)
        out = capsys.readouterr().out
        assert "vehicleSnapshot report" in out, (
            "run() must emit a report line even when the cars scan fails"
        )
        assert "cars=0" in out, "report must show cars=0 when scan failed"


# ── Fix2 PM manual re-runs: bound marker snapshot_date to dataThrough + 1 day ─

class TestPMMarkerBound:
    """PM builder now takes data_through and bounds the marker to snapshot_date <=
    date_add('day', 1, CAST(? AS DATE)) so a manual re-run reads the correct snapshot.
    The staleness rule (marker < dataThrough → failed) is unchanged.
    """

    def test_pm_sql_contains_date_add_bound(self):
        """PM SQL marker CTE must contain exact clause:
        AND snapshot_date <= date_add('day', 1, CAST(? AS DATE)).
        Mutations PM2 (+0), PM3 (<), PM4 (>=), PM5 (-1) must all fail.
        """
        sql, params = job._pm_status_sql("staging", "2026-10-22")
        assert "AND snapshot_date <= date_add('day', 1, CAST(? AS DATE))" in sql, (
            f"PM marker CTE must contain exact bound clause "
            f"\"AND snapshot_date <= date_add('day', 1, CAST(? AS DATE))\"; "
            f"got sql fragment: {sql[sql.lower().find('marker'):sql.lower().find('marker')+200]!r}"
        )

    def test_pm_sql_parameter_is_quoted_date(self):
        """PM SQL execution parameter is the quoted dataThrough date.
        Mutation: pass unquoted date → Athena parameter type mismatch.
        """
        _, params = job._pm_status_sql("staging", "2026-10-22")
        assert params is not None and len(params) >= 1, (
            "PM builder must return an execution parameter"
        )
        assert params[0] == "'2026-10-22'", (
            f"PM parameter must be the quoted dataThrough; got {params[0]!r}"
        )

    def test_pm_sql_builder_in_adp_sql_builders(self):
        """_ADP_SQL_BUILDERS must call _pm_status_sql with data_through argument."""
        # The parametrized fixture must pass data_through so the SQL is callable
        for get_sql, name in _ADP_SQL_BUILDERS:
            if name == "pm_status":
                # Should not raise (signature now requires data_through)
                sql = get_sql()
                assert sql, "pm_status SQL must be non-empty"
                return
        assert False, "_ADP_SQL_BUILDERS must include pm_status"

    @pytest.mark.parametrize("get_sql,name", [
        (lambda: (job._daily_usage_sql("staging", "2026-10-22")),    "daily_usage"),
        (lambda: (job._energy_usage_sql("staging", "2026-10-22")),   "energy_usage"),
        (lambda: (job._tire_health_sql("staging", "2026-10-22")),    "tire_health"),
        (lambda: (job._pm_status_sql("staging", "2026-10-22")),      "pm_status"),
        (lambda: (job._faults_sql("staging", "2026-10-22")),         "faults"),
        (lambda: (job._service_records_sql("staging", "2026-10-22")),"service_records"),
        (lambda: (job._managed_vins_sql("staging")),                  "managed_vins"),
    ])
    def test_builder_question_mark_count_matches_params(self, get_sql, name):
        """For every builder, sql.count('?') must equal len(params).
        A mismatch means Athena receives too few or too many execution parameters.
        """
        sql, params = get_sql()
        n_q = sql.count("?")
        n_p = len(params) if params else 0
        assert n_q == n_p, (
            f"{name}: SQL has {n_q} '?' placeholders but {n_p} execution parameter(s); "
            f"counts must match"
        )


# ── F17 (5.2 C1, user's answer (a)): faults follow the fault-status view's rule ─
# The job reads ADP's daily copy of vehicle_fault_status (the view FI reads), at the
# same marker rule as PM. C3: tires use FI's 90-day window and FI's latest-row order.

class _RoutedAthena:
    """Serves each product's rows by a marker string in its QueryString."""

    def __init__(self, routes: dict[str, tuple[list[str], list[list]]]) -> None:
        self._routes = routes
        self._by_eid: dict[str, tuple[list[str], list[list]]] = {}
        self.sql: dict[str, str] = {}

    def start_query_execution(self, **kw: Any) -> dict:
        eid = str(len(self._by_eid))
        q = kw["QueryString"]
        cols, rows = ["vin"], []
        for marker, served in self._routes.items():
            if marker in q:
                cols, rows = served
                self.sql[marker] = q
        self._by_eid[eid] = (cols, rows)
        return {"QueryExecutionId": eid}

    def get_query_execution(self, QueryExecutionId: str) -> dict:
        return {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}

    def get_query_results(self, QueryExecutionId: str, **_kw: Any) -> dict:
        cols, rows = self._by_eid[QueryExecutionId]
        header = [{"Data": [{"VarCharValue": c} for c in cols]}]
        data = [{"Data": [({} if v is None else {"VarCharValue": str(v)}) for v in r]}
                for r in rows]
        return {"ResultSet": {"Rows": header + data}}

    def stop_query_execution(self, **_kw: Any) -> dict:
        return {}


_FAULT_COLS = ["vin", "code", "status", "last_seen", "snapshot_date", "row_count",
               "copy_rows"]


def _fault_batch(rows: list[list]) -> tuple[dict, dict]:
    """Rows without a copy_rows value get copy_rows = row_count (an intact copy)."""
    rows = [r if len(r) == len(_FAULT_COLS) else r + [r[5]] for r in rows]
    a = _RoutedAthena({"vehicle_fault_status_daily": (_FAULT_COLS, rows)})
    raw, failed = job._run_adp_batch(athena=a, **_BATCH_KWARGS)
    return raw, failed


class TestFaultsReadTheViewCopy:
    def test_faults_sql_reads_the_daily_copy_not_fleet_ops_faults(self):
        """Mutation: read fleet_ops.faults again → the repaired-code rule is lost."""
        sql, _ = job._faults_sql("staging", "2026-10-22")
        assert "FROM adp_staging_fleet_health.snapshot_runs" in sql
        assert "WHERE table_key = 'vehicle_fault_status_daily'" in sql
        assert "LEFT JOIN adp_staging_fleet_health.vehicle_fault_status_daily f" in sql
        assert "ON f.snapshot_date = m.snapshot_date" in sql
        assert "fleet_ops" not in sql
        assert "cleared_at" not in sql

    def test_faults_marker_bound_is_data_through_plus_one(self):
        """Same marker bound as PM. Mutations (+0, <, >=, -1) fail the exact clause."""
        sql, params = job._faults_sql("staging", "2026-10-22")
        assert "AND snapshot_date <= date_add('day', 1, CAST(? AS DATE))" in sql
        assert "ORDER BY snapshot_date DESC" in sql and "LIMIT 1" in sql
        assert params == ["'2026-10-22'"]

    def test_faults_select_carries_code_status_last_seen(self):
        sql, _ = job._faults_sql("staging", "2026-10-22")
        assert ("SELECT f.vin, f.code, f.status, f.last_seen,"
                "  m.snapshot_date AS snapshot_date, m.row_count AS row_count") in sql

    def test_fresh_marker_rows_are_typed_and_null_vin_dropped(self):
        raw, failed = _fault_batch([
            ["MRDN001", "P0420", "open", "2026-10-15", "2026-10-23", "12"],
            ["MRDN001", "C0035", "cleared", "2026-10-18", "2026-10-23", "12"],
            [None, None, None, None, "2026-10-23", "12"],
        ])
        assert failed["faults"] is False
        assert raw["faults"] == [
            {"vin": "MRDN001", "code": "P0420", "status": "open", "last_seen": "2026-10-15",
             "snapshot_date": "2026-10-23", "row_count": 12, "copy_rows": 12},
            {"vin": "MRDN001", "code": "C0035", "status": "cleared",
             "last_seen": "2026-10-18", "snapshot_date": "2026-10-23", "row_count": 12,
             "copy_rows": 12},
        ]

    def test_stale_marker_is_a_failed_read(self):
        """A copy older than dataThrough (the 02:00Z job didn't run) → failed read.
        Mutation: skip the daily-copy postprocess for faults → stale faults written.
        """
        raw, failed = _fault_batch([["MRDN001", "P0420", "open", "2026-10-15",
                                     "2026-10-21", "12"]])
        assert failed["faults"] is True
        assert raw["faults"] is None

    def test_no_marker_is_a_failed_read(self):
        raw, failed = _fault_batch([])
        assert failed["faults"] is True
        assert raw["faults"] is None

    def test_zero_row_copy_is_an_empty_successful_read(self):
        raw, failed = _fault_batch([[None, None, None, None, "2026-10-22", "0"]])
        assert failed["faults"] is False
        assert raw["faults"] == []

    @pytest.mark.parametrize("status", ["OPEN", "Cleared", "", None, "unknown"])
    def test_a_status_fi_refuses_fails_the_read(self, status):
        """FI's parse_fault refuses a status outside open/cleared and FI shows faults
        unavailable; the snapshot fails the read the same way (F17 review S1).
        Mutation K12 (lower-case the status) makes 'OPEN' pass: caught here.
        """
        raw, failed = _fault_batch([["MRDN001", "P0420", status, "2026-10-15",
                                     "2026-10-23", "1"]])
        assert failed["faults"] is True
        assert raw["faults"] is None

    def test_a_duplicate_vin_code_fails_the_read(self):
        """FI's read_faults refuses a duplicate (vin, code); so does the snapshot."""
        raw, failed = _fault_batch([
            ["MRDN001", "P0420", "open", "2026-10-15", "2026-10-23", "3"],
            ["MRDN001", "P0420", "cleared", "2026-10-14", "2026-10-23", "3"],
            ["MRDN002", "P0420", "open", "2026-10-15", "2026-10-23", "3"],
        ])
        assert failed["faults"] is True
        assert raw["faults"] is None

    def test_one_code_on_two_cars_is_not_a_duplicate(self):
        raw, failed = _fault_batch([
            ["MRDN001", "P0420", "open", "2026-10-15", "2026-10-23", "2"],
            ["MRDN002", "P0420", "cleared", "2026-10-14", "2026-10-23", "2"],
        ])
        assert failed["faults"] is False
        assert len(raw["faults"]) == 2

    def test_a_fault_row_without_a_code_fails_the_read(self):
        """Mutation P3 (drop the code check) survived cycle 2's candidates."""
        raw, failed = _fault_batch([["MRDN001", "", "open", "2026-10-15", "2026-10-23", "1"]])
        assert (raw["faults"], failed["faults"]) == (None, True)

    @pytest.mark.parametrize("last_seen", [None, "", "2026-10", "15/10/2026"])
    def test_a_fault_row_with_a_bad_last_seen_fails_the_read(self, last_seen):
        """FI's parse_fault refuses a missing or malformed last_seen (cycle 2 S-c2-2)."""
        raw, failed = _fault_batch([["MRDN001", "P0420", "open", last_seen, "2026-10-23", "1"]])
        assert (raw["faults"], failed["faults"]) == (None, True)

    def test_a_marker_of_zero_with_copy_rows_fails_the_read(self):
        """Mutation P5 (row_count == 0 checked before the copy count): an ADP re-run after a
        0-row run, between the copy INSERT and the marker INSERT, must not read as 0 faults."""
        raw, failed = _fault_batch([["MRDN001", "P0420", "open", "2026-10-15",
                                     "2026-10-23", "0", "5"]])
        assert (raw["faults"], failed["faults"]) == (None, True)

    def test_a_failed_daily_copy_read_logs_its_reason(self, capsys):
        _fault_batch([[None, None, None, None, "2026-10-23", "12", "0"]])
        out = capsys.readouterr().out
        assert ("vehicleSnapshot read failed source=faults reason=daily copy 2026-10-23 "
                "holds 0 rows, marker says 12") in out

    @pytest.mark.parametrize("copy_rows", ["0", "11", "13", None])
    def test_a_marker_without_its_rows_fails_the_read(self, copy_rows):
        """C1: ADP re-running its job deletes today's copy before writing the new one and
        writes the marker last, so a marker can outlive its rows. That is a failed read,
        never 0 faults. Mutation M1 (drop the copy check) is caught here.
        """
        raw, failed = _fault_batch([[None, None, None, None, "2026-10-23", "12",
                                     copy_rows]])
        assert failed["faults"] is True
        assert raw["faults"] is None

    def test_an_intact_copy_with_no_managed_car_is_empty(self):
        raw, failed = _fault_batch([[None, None, None, None, "2026-10-23", "12", "12"]])
        assert failed["faults"] is False
        assert raw["faults"] == []

    @pytest.mark.parametrize("builder,daily", [
        (job._faults_sql, "vehicle_fault_status_daily"),
        (job._pm_status_sql, "pm_vehicle_status_daily"),
    ])
    def test_copy_rows_counts_the_whole_copy_at_the_marker_date(self, builder, daily):
        """copy_rows counts the copy at the marker's date, not cv-filtered."""
        sql, _ = builder("staging", "2026-10-22")
        assert (" copy_count AS ("
                "  SELECT COUNT(*) AS copy_rows"
                f"  FROM adp_staging_fleet_health.{daily} c"
                "  JOIN marker mk ON c.snapshot_date = mk.snapshot_date"
                " )") in sql
        assert "k.copy_rows AS copy_rows" in sql and " CROSS JOIN copy_count k" in sql

    def test_run_counts_a_repaired_uncleared_code_as_not_open(self):
        """End to end: the view's 'cleared' for a repaired code is what the item shows."""
        raw, failed = _fault_batch([
            ["MRDN001", "P0420", "open", "2026-10-15", "2026-10-23", "3"],
            ["MRDN001", "C0035", "cleared", "2026-10-18", "2026-10-23", "3"],
            ["MRDN001", "P0300", "cleared", "2026-09-01", "2026-10-23", "3"],
        ])
        batch_raw, batch_failed = _empty_adp_batch()
        batch_raw["faults"] = raw["faults"]
        written: list = []
        readers = {"cars": lambda: [_one_car()], **_empty_readers()}
        job.run("2026-10-22", (batch_raw, batch_failed), readers,
                lambda items: written.extend(items) or len(items))
        assert written[0]["vin"] == "MRDN001"
        assert written[0]["faults"] == {"open": 1, "history": 3, "asOf": "2026-10-18",
                                        "basis": "history"}


class TestTireWindowMatchesFI:
    def test_window_constant_is_fi_s(self):
        """W1: pinned to FI's own constant, so a change in FI fails here."""
        from fleet_intelligence import adp_source
        assert adp_source._TIRE_HEALTH_WINDOW_DAYS == 90  # anti-vacuity
        assert job.TIRE_WINDOW_DAYS == adp_source._TIRE_HEALTH_WINDOW_DAYS

    def test_tire_sql_lower_bound_is_data_through_minus_89(self):
        """FI reads event_date >= today - 90; a scheduled run's today is dataThrough + 1.
        Mutations (no lower bound, -90, -1, > instead of >=) fail the exact clause.
        """
        sql, params = job._tire_health_sql("staging", "2026-10-22")
        assert ("AND CAST(t2.event_date AS DATE) >= date_add('day', -89, CAST(? AS DATE))"
                in sql)
        assert "WHERE CAST(t2.event_date AS DATE) <= CAST(? AS DATE)" in sql
        assert params == ["'2026-10-22'", "'2026-10-22'"]

    def test_tire_latest_row_is_by_event_time_as_fi(self):
        """FI picks the latest row per (vin, position) by event_time.
        Mutation: order by event_date → two rows on one date pick either.
        """
        sql, _ = job._tire_health_sql("staging", "2026-10-22")
        assert ("ROW_NUMBER() OVER (PARTITION BY t2.vin, t2.tire_position"
                "    ORDER BY t2.event_time DESC) AS rn") in sql
        assert "ORDER BY t2.event_date" not in sql


class TestSqlTablesAreGranted:
    """F17 review S3: every ADP table a builder names is in the stack's ADP_READ_OBJECTS
    (which the ADP lockstep test pins to the grant set). A swap like F17's that forgets
    the grant list fails here. The stack module imports aws_cdk, so read its literal."""

    @staticmethod
    def _stack_read_objects() -> set[str]:
        import ast
        from pathlib import Path
        src = (Path(__file__).resolve().parents[3]
               / "deployment" / "stacks" / "vehicle_snapshot_stack.py").read_text()
        for node in ast.parse(src).body:
            if (isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "")
                    == "ADP_READ_OBJECTS"):
                inner = node.value.args[0].args[0]  # tuple(sorted([...]))
                return set(ast.literal_eval(inner))
        raise AssertionError("ADP_READ_OBJECTS not found in vehicle_snapshot_stack.py")

    def test_every_builder_table_is_granted(self):
        """The SQL is captured from _run_adp_batch itself, so a builder added to the
        batch (cycle 2 S-c2-3) is covered without editing this test."""
        import re
        granted = self._stack_read_objects()
        assert "fleet_health.vehicle_fault_status_daily" in granted  # anti-vacuity
        a = _RoutedAthena({})
        sent: list[str] = []
        orig = a.start_query_execution
        a.start_query_execution = lambda **kw: (sent.append(kw["QueryString"]), orig(**kw))[1]
        job._run_adp_batch(athena=a, **_BATCH_KWARGS)
        assert len(sent) == len(job._ADP_KEYS) == 7
        named = set()
        for sql in sent:
            named |= {f"{db}.{t}" for db, t in re.findall(r"adp_staging_(\w+?)\.(\w+)", sql)}
        assert "fleet_health.vehicle_fault_status_daily" in named  # anti-vacuity
        missing = sorted(named - granted)
        assert not missing, f"SQL names tables the stack doesn't grant: {missing}"


class TestPmReadThroughTheBatch:
    """Cycle 2 W-c2-1: a successful PM read through _run_adp_batch and _convert_pm_row.
    Mutation P1 (the PM converter drops copy_rows) would fail every PM read and, under
    D-S1, every run."""

    _COLS = ["vin", "task_code", "status", "data_as_of",
             "next_due_date", "next_due_miles", "last_done_date",
             "snapshot_date", "row_count", "copy_rows"]

    def test_intact_pm_copy_reads(self):
        a = _RoutedAthena({"pm_vehicle_status_daily": (self._COLS, [
            ["MRDN001", "OIL_CHANGE", "due", "2026-10-23",
             "2026-11-01", "25000", "2026-05-01",
             "2026-10-23", "9", "9"],
            ["MRDN002", "BRAKE_INSPECTION", "overdue", "2026-10-23",
             None, None, None,
             "2026-10-23", "9", "9"],
            [None, None, None, None, None, None, None, "2026-10-23", "9", "9"],
        ])})
        raw, failed = job._run_adp_batch(athena=a, **_BATCH_KWARGS)
        assert failed["pm_status"] is False
        assert raw["pm_status"] == [
            {"vin": "MRDN001", "task_code": "OIL_CHANGE", "status": "due",
             "data_as_of": "2026-10-23",
             "next_due_date": "2026-11-01", "next_due_miles": 25000,
             "last_done_date": "2026-05-01",
             "snapshot_date": "2026-10-23", "row_count": 9, "copy_rows": 9},
            {"vin": "MRDN002", "task_code": "BRAKE_INSPECTION", "status": "overdue",
             "data_as_of": "2026-10-23",
             "next_due_date": None, "next_due_miles": None,
             "last_done_date": None,
             "snapshot_date": "2026-10-23", "row_count": 9, "copy_rows": 9},
        ]


# ── Fix Group 24: SQL columns and snapshot item keys (F24.1) ──────────────────


class TestPmSqlNewColumns:
    """FG24: PM SQL must SELECT next_due_date, next_due_miles, last_done_date.

    These three columns allow derive_service to build openItems list items.
    Mutation: remove any column from SELECT → the converter silently returns None
    for that field, and openItem values are wrong.
    """

    def test_pm_sql_selects_next_due_date(self):
        """PM SQL must include next_due_date in its SELECT list.

        Mutation: remove next_due_date from SELECT → dueDate in every openItem is None.
        """
        sql, _ = job._pm_status_sql("staging", "2026-10-22")
        assert "next_due_date" in sql.lower(), (
            "PM SQL must SELECT next_due_date for openItems.dueDate"
        )

    def test_pm_sql_selects_next_due_miles(self):
        """PM SQL must include next_due_miles in its SELECT list."""
        sql, _ = job._pm_status_sql("staging", "2026-10-22")
        assert "next_due_miles" in sql.lower(), (
            "PM SQL must SELECT next_due_miles for openItems.dueMiles"
        )

    def test_pm_sql_selects_last_done_date(self):
        """PM SQL must include last_done_date in its SELECT list."""
        sql, _ = job._pm_status_sql("staging", "2026-10-22")
        assert "last_done_date" in sql.lower(), (
            "PM SQL must SELECT last_done_date for openItems.lastDone"
        )

    def test_pm_converter_includes_new_fields(self):
        """_convert_pm_row must pass through next_due_date, next_due_miles, last_done_date.

        Mutation: drop any new field from the converter → openItem field is None even when
        the SQL returned a non-null value.
        """
        raw = {
            "vin": "X", "task_code": "OIL", "status": "due",
            "data_as_of": "2026-10-25", "snapshot_date": "2026-10-25",
            "row_count": "5", "copy_rows": "5",
            "next_due_date": "2026-11-01",
            "next_due_miles": "25000",
            "last_done_date": "2026-05-01",
        }
        result = job._convert_pm_row(raw)
        assert result["next_due_date"] == "2026-11-01", (
            "next_due_date must be passed through by _convert_pm_row"
        )
        assert result["next_due_miles"] == 25000, (
            "next_due_miles must be converted to int by _convert_pm_row"
        )
        assert result["last_done_date"] == "2026-05-01", (
            "last_done_date must be passed through by _convert_pm_row"
        )


class TestServiceRecordsSqlPerRecord:
    """FG24: service_records SQL must return per-record detail with window function.

    Old: SELECT COUNT(*) + MAX(date) GROUP BY vin (one aggregate row per VIN).
    New: per-record rows via ROW_NUMBER, capped at rn <= 10 per VIN,
         plus COUNT(*) OVER (PARTITION BY vin) as per_vin_count.
    This allows derive_service to build the 'recent' list and use the real total count.
    """

    def test_service_records_sql_no_group_by(self):
        """New SQL must NOT use GROUP BY — it returns per-record rows.

        Mutation: revert to GROUP BY aggregate → per-record columns absent.
        """
        sql, _ = job._service_records_sql("staging", "2026-10-22")
        assert "GROUP BY" not in sql.upper(), (
            "service_records SQL must not GROUP BY — use ROW_NUMBER window function"
        )

    def test_service_records_sql_uses_row_number(self):
        """New SQL must use ROW_NUMBER() OVER (PARTITION BY vin) to cap at 10.

        Mutation: remove ROW_NUMBER → millions of rows returned.
        """
        sql, _ = job._service_records_sql("staging", "2026-10-22")
        assert "ROW_NUMBER()" in sql.upper(), (
            "service_records SQL must use ROW_NUMBER() window function"
        )

    def test_service_records_sql_limits_to_10_per_vin(self):
        """SQL must cap at rn <= 10 rows per VIN.

        Mutation: change <= 10 to <= 100 → too many rows per VIN.
        """
        sql, _ = job._service_records_sql("staging", "2026-10-22")
        assert "<= 10" in sql or "<=10" in sql, (
            "service_records SQL must filter rn <= 10 per VIN"
        )

    def test_service_records_sql_includes_per_vin_count(self):
        """SQL must include per_vin_count (COUNT(*) OVER PARTITION BY vin).

        Mutation: remove per_vin_count → completed uses len(list) not total count.
        """
        sql, _ = job._service_records_sql("staging", "2026-10-22")
        assert "per_vin_count" in sql.lower(), (
            "service_records SQL must include per_vin_count window aggregate"
        )

    def test_service_records_sql_selects_service_id(self):
        """SQL must SELECT service_id for the recent item's id field."""
        sql, _ = job._service_records_sql("staging", "2026-10-22")
        assert "service_id" in sql.lower(), (
            "service_records SQL must SELECT service_id"
        )

    def test_service_records_sql_selects_service_type(self):
        """SQL must SELECT service_type for the recent item's type field."""
        sql, _ = job._service_records_sql("staging", "2026-10-22")
        assert "service_type" in sql.lower(), (
            "service_records SQL must SELECT service_type"
        )

    def test_service_records_sql_selects_outcome(self):
        """SQL must SELECT outcome for the recent item."""
        sql, _ = job._service_records_sql("staging", "2026-10-22")
        assert "outcome" in sql.lower(), (
            "service_records SQL must SELECT outcome"
        )

    def test_service_record_converter_includes_per_record_fields(self):
        """_convert_service_record_row must include service_id, service_type,
        outcome, parts_used, dtc_codes, per_vin_count.

        Mutation: return only vin/count/last_date (old format) → derive_service
        can't build recent items.
        """
        raw = {
            "vin": "X",
            "service_id": "SVC-001",
            "service_date": "2026-09-10",
            "service_type": "OIL_CHANGE",
            "outcome": "PASS",
            "parts_used": None,
            "dtc_codes": None,
            "per_vin_count": "44",
        }
        result = job._convert_service_record_row(raw)
        assert result["service_id"] == "SVC-001", (
            "_convert_service_record_row must include service_id"
        )
        assert result["service_type"] == "OIL_CHANGE", (
            "_convert_service_record_row must include service_type"
        )
        assert result["outcome"] == "PASS", (
            "_convert_service_record_row must include outcome"
        )
        assert result["per_vin_count"] == 44, (
            "_convert_service_record_row must convert per_vin_count to int"
        )


class TestSnapshotItemServiceKeys:
    """FG24: snapshot item's service block must include openItems, openItemsTotal, recent.

    Mutation: remove any new key → the main_api pass-through silently returns null
    for the new fields and the page shows no list.
    """

    def _build_item_service_block(self):
        """Build a snapshot item and return its service block."""
        car = {
            "vehicleId": "VEH-001", "vin": "V001", "fleetId": "FL-1",
            "dataSource": "vehicle-telemetry",
            "startingFacts": {"inServiceDate": "2024-01-01", "startOdometerMi": 0},
        }
        data = {
            "daily_usage": {}, "energy_usage": {}, "tire_health": {},
            "pm_status": {"V001": [
                {"vin": "V001", "task_code": "OIL", "status": "overdue",
                 "data_as_of": "2026-10-25",
                 "next_due_date": "2026-10-01", "next_due_miles": None,
                 "last_done_date": None},
            ]},
            "faults": {}, "service_records": {},
            "avx_actions": {}, "dms_ros": {}, "cms_svc_history": {},
        }
        failed = {k: False for k in data}
        item = job._build_snapshot_item(car, "2026-10-25", data, failed)
        return item.get("service", {})

    def test_snapshot_service_has_openItems(self):
        """Snapshot service block must include openItems key."""
        svc = self._build_item_service_block()
        assert "openItems" in svc, (
            f"service block must include openItems; got keys={set(svc.keys())!r}"
        )

    def test_snapshot_service_has_openItemsTotal(self):
        """Snapshot service block must include openItemsTotal key."""
        svc = self._build_item_service_block()
        assert "openItemsTotal" in svc, (
            f"service block must include openItemsTotal; got keys={set(svc.keys())!r}"
        )

    def test_snapshot_service_has_recent(self):
        """Snapshot service block must include recent key."""
        svc = self._build_item_service_block()
        assert "recent" in svc, (
            f"service block must include recent; got keys={set(svc.keys())!r}"
        )


# ── Fix Group 24 cycle 2: C1 SQL pin, S8 new shape, end-to-end, _parse_array,
#    S6 exact-SQL, S5 json import, S9, and W4 nulls ────────────────────────────

# ── C1.1: exact service_records SQL pin ────────────────────────────────────────

class TestServiceRecordsSqlExactPin:
    """C1.1 / S6: Exact service_records SQL pin catches single-token mutations
    (R1: per_vin_count key change, R2: svc_agg slice, R4: ORDER BY flip, R5: added column,
    R6: COUNT OVER () instead of PARTITION BY vin).
    """

    @staticmethod
    def _sql():
        return job._service_records_sql("staging", "2026-10-22")[0]

    # Review cycle 2 Critical: the whole text, written out here (not built from job's
    # helpers), so any one-token change fails: the COUNT partition (S-a), the
    # data-through bound (S-e), a dropped outer column (S-f), an added column (S-b),
    # the rn cap (S-c, S-d), the ORDER BY direction (R4), COUNT OVER () (R6).
    _EXPECTED_SQL = (
        "WITH cv AS ("
        "SELECT v.vin, v.starting_facts "
        "FROM ("
        "SELECT v2.vin, v2.starting_facts, "
        "ROW_NUMBER() OVER (PARTITION BY v2.vin ORDER BY v2.vehicle_id) AS rn "
        "FROM adp_staging_cms_ingest.vehicles v2 "
        "WHERE v2.starting_facts IS NOT NULL"
        ") v "
        "JOIN adp_staging_cms_ingest.vin_cms_fleet vcf ON vcf.vin = v.vin "
        "WHERE vcf.tier = 'managed' AND v.rn = 1)"
        " SELECT s.vin, s.service_id, s.service_date, s.service_type, s.outcome,"
        "  s.parts_used, s.dtc_codes,"
        "  CAST(s.per_vin_count AS VARCHAR) AS per_vin_count"
        " FROM ("
        "  SELECT s2.vin, s2.service_id, s2.service_date, s2.service_type, s2.outcome,"
        "   s2.parts_used, s2.dtc_codes,"
        "   ROW_NUMBER() OVER (PARTITION BY s2.vin"
        "    ORDER BY s2.service_date DESC, s2.service_id DESC) AS rn,"
        "   COUNT(*) OVER (PARTITION BY s2.vin) AS per_vin_count"
        "  FROM adp_staging_service_records.service_records s2"
        "  JOIN cv ON cv.vin = s2.vin"
        "  WHERE CAST(s2.service_date AS DATE) <= CAST(? AS DATE)"
        " ) s WHERE s.rn <= 10"
    )

    def test_sql_exact_text_and_params(self):
        """The full SQL text and its one parameter, compared with ==."""
        assert job._service_records_sql("staging", "2026-10-22") == (
            self._EXPECTED_SQL, ["'2026-10-22'"]
        )

    def test_sql_order_by_desc_not_asc(self):
        """R4: ORDER BY service_date DESC — not ASC — so newest rows have lowest rn.

        Mutation R4: change to ASC → rn=1 is oldest, 'recent' shows oldest 10.
        """
        sql = self._sql()
        assert "ORDER BY s2.service_date DESC" in sql or \
               "order by s2.service_date desc" in sql.lower(), (
            "service_records SQL must ORDER BY service_date DESC (newest first within VIN)"
        )

    def test_sql_count_partitioned_by_vin(self):
        """R6: COUNT(*) OVER (PARTITION BY s2.vin) — not OVER () — so count is per VIN.

        Mutation R6: COUNT(*) OVER () → per_vin_count becomes total rows across all VINs.
        Note: ROW_NUMBER also has PARTITION BY — we check the COUNT window specifically.
        """
        sql = self._sql()
        # Find the COUNT(*) OVER clause and check it has PARTITION BY
        import re
        count_window = re.search(
            r'COUNT\(\*\)\s+OVER\s*\(([^)]*)\)',
            sql, re.IGNORECASE
        )
        assert count_window, "SQL must have COUNT(*) OVER (...) window function"
        window_body = count_window.group(1).upper()
        assert "PARTITION BY" in window_body, (
            f"COUNT(*) OVER must include PARTITION BY; got window='{count_window.group(1)}'"
        )

    def test_sql_select_does_not_include_total_cost_usd(self):
        """S6 / R5: SELECT must not include total_cost_usd or other forbidden ADP columns.

        Mutation R5: add s.total_cost_usd → cost leaks to API before converter drops it.
        """
        assert "total_cost_usd" not in self._sql().lower(), (
            "service_records SQL SELECT must not include total_cost_usd"
        )

    def test_sql_select_does_not_include_customer_id(self):
        """S6: SELECT must not include customer_id (forbidden by contract).

        Mutation: add customer_id → PII leaks to the snapshot.
        """
        assert "customer_id" not in self._sql().lower(), (
            "service_records SQL SELECT must not include customer_id"
        )

    def test_sql_row_number_tie_broken_by_service_id_desc(self):
        """ROW_NUMBER tie-break must include service_id DESC for deterministic ordering.

        Without a tiebreaker, two same-date records could swap between runs.
        Mutation: remove service_id from ORDER BY → non-deterministic recent order.
        """
        sql = self._sql()
        assert "service_id desc" in sql.lower() or \
               "service_id DESC" in sql, (
            "service_records SQL ROW_NUMBER must order by service_id DESC as tiebreaker"
        )


# ── C1.3: S8 fixtures in the new shape (per_vin_count, not count) ─────────────

class TestS8NewShapeFixtures:
    """C1.3: S8 check uses per_vin_count, not the old 'count' key.

    The old fixtures used {"count": None} which accidentally passed because
    per_vin_count was absent (None by .get()).  New fixtures use the real per-record
    shape so the contract is explicit.
    """

    def _new_svc_row(self, per_vin_count):
        """Per-record service_records row (post-converter shape)."""
        return {
            "vin": "MRDN001",
            "service_id": "SVC-001",
            "service_date": "2026-09-10",
            "service_type": "OIL_CHANGE",
            "outcome": "PASS",
            "parts_used": None,
            "dtc_codes": None,
            "per_vin_count": per_vin_count,
        }

    def test_valid_per_vin_count_is_not_failed_read(self):
        """A batch with per_vin_count=5 must NOT trigger the S8 failed-read path.

        Mutation: always fail when per_vin_count is present → valid rows rejected.
        """
        adp_batch = ({
            **{k: [] for k in ("daily_usage", "energy_usage", "tire_health",
                               "pm_status", "faults")},
            "service_records": [self._new_svc_row(5)],
            "managed_vins": [{"vin": "MRDN001"}],
        }, {})
        readers = {"cars": lambda: [_one_car()], **_empty_readers()}
        result = job.run("2026-10-22", adp_batch, readers, lambda items: len(items))
        assert not result.get("failed_reads", {}).get("service_records"), (
            "valid per_vin_count must NOT be a failed read"
        )

    def test_per_vin_count_none_is_failed_read(self):
        """per_vin_count=None in any row → failed read (S8, new shape).

        Mutation: check r.get('count') instead of r.get('per_vin_count') →
        the None per_vin_count row is no longer caught.
        """
        adp_batch = ({
            **{k: [] for k in ("daily_usage", "energy_usage", "tire_health",
                               "pm_status", "faults")},
            "service_records": [self._new_svc_row(None)],
            "managed_vins": [{"vin": "MRDN001"}],
        }, {})
        readers = {"cars": lambda: [_one_car()], **_empty_readers()}
        result = job.run("2026-10-22", adp_batch, readers, lambda items: len(items))
        assert result.get("failed_reads", {}).get("service_records"), (
            "per_vin_count=None must be a failed read"
        )

    def test_s8_log_line_uses_new_shape(self):
        """S8 log line is emitted when per_vin_count=None (not count=None).

        Mutation: check r.get('count') → no log line for new shape.
        """
        import pytest as _pytest
        adp_batch = ({
            **{k: [] for k in ("daily_usage", "energy_usage", "tire_health",
                               "pm_status", "faults")},
            "service_records": [self._new_svc_row(None)],
            "managed_vins": [{"vin": "MRDN001"}],
        }, {})
        readers = {"cars": lambda: [_one_car()], **_empty_readers()}
        import io, sys
        captured = io.StringIO()
        old_out = sys.stdout
        sys.stdout = captured
        try:
            job.run("2026-10-22", adp_batch, readers, lambda items: len(items))
        finally:
            sys.stdout = old_out
        out = captured.getvalue()
        lines = [l for l in out.splitlines() if "read failed" in l.lower()]
        assert any("service_records" in l for l in lines), (
            f"S8 must log read failed for service_records when per_vin_count=None; "
            f"got: {lines}"
        )


# ── C1.2: end-to-end through _run_adp_batch → run() ──────────────────────────

_SVC_REC_COLS = [
    "vin", "service_id", "service_date", "service_type",
    "outcome", "parts_used", "dtc_codes", "per_vin_count",
]


def _svc_rows(vin: str, n: int, per_vin_count: int) -> list[list]:
    """Generate n per-record rows for a VIN (newest first, per_vin_count on each)."""
    return [
        [
            vin,
            f"SVC-{i:03d}",
            f"2026-{10 - i // 5:02d}-{(i % 28) + 1:02d}",
            "OIL_CHANGE" if i % 2 == 0 else "TIRE_ROTATION",
            "PASS" if i < 3 else None,
            "[oil_filter, 5w30]" if i < 2 else None,
            None,
            str(per_vin_count),
        ]
        for i in range(n)
    ]


class TestServiceRecordsEndToEnd:
    """C1.2: route through _run_adp_batch → run() with 12 rows for one VIN.

    _run_adp_batch is exercised via _RoutedAthena (converter + S8 guard tested
    at the Athena layer).  run() is exercised with an injected adp_batch so the
    PM/faults marker logic doesn't interfere with the service_records assertions.
    """

    # PM marker row: snapshot_date == data_through, row_count == copy_rows == 0
    # → _postprocess_daily_copy returns [], False (valid empty read).
    _PM_COLS = ["vin", "task_code", "status", "data_as_of",
                "next_due_date", "next_due_miles", "last_done_date",
                "snapshot_date", "row_count", "copy_rows"]
    _FAULT_COLS_E2E = ["vin", "code", "status", "last_seen",
                       "snapshot_date", "row_count", "copy_rows"]

    def _run_adp_with_svc_rows(self, svc_row_data: list[list]):
        """Run _run_adp_batch with a routed Athena, returning (raw, failed)."""
        a = _RoutedAthena({
            # service_records table name is unique to this SQL
            "service_records.service_records": (_SVC_REC_COLS, svc_row_data),
            # PM: one marker row, row_count=copy_rows=0 → valid empty read
            "pm_vehicle_status_daily": (self._PM_COLS, [
                [None, None, None, None, None, None, None, "2026-10-22", "0", "0"],
            ]),
            # faults: one marker row, row_count=copy_rows=0 → valid empty read
            "vehicle_fault_status_daily": (self._FAULT_COLS_E2E, [
                [None, None, None, None, "2026-10-22", "0", "0"],
            ]),
            # managed_vins: return MRDN001 (unique SQL ending)
            "SELECT vin FROM cv": (["vin"], [["MRDN001"]]),
        })
        return job._run_adp_batch(athena=a, **_BATCH_KWARGS)

    def _run_full_pipeline(self, svc_rows_converted: list[dict]):
        """Inject a pre-converted adp_batch into run() and return (result, items)."""
        adp_batch = ({
            **{k: [] for k in ("daily_usage", "energy_usage", "tire_health",
                               "pm_status", "faults")},
            "service_records": svc_rows_converted,
            "managed_vins": [{"vin": "MRDN001"}],
        }, {})
        written_items: list = []
        readers = {"cars": lambda: [_one_car()], **_empty_readers()}
        result = job.run("2026-10-22", adp_batch, readers,
                         lambda items: written_items.extend(items) or len(items))
        return result, written_items

    def test_batch_converter_produces_per_vin_count(self):
        """_run_adp_batch converts per_vin_count to int via _convert_service_record_row.

        Mutation R1: converter reads 'count' key → per_vin_count absent → S8 fires.
        """
        svc_data = _svc_rows("MRDN001", 3, per_vin_count=12)
        raw, failed = self._run_adp_with_svc_rows(svc_data)
        assert not failed.get("service_records"), (
            f"service_records must not fail; failed={failed}"
        )
        rows = raw.get("service_records") or []
        assert all(r.get("per_vin_count") == 12 for r in rows), (
            "All service_records rows must have per_vin_count=12 after conversion"
        )

    def test_batch_parts_are_parsed_lists(self):
        """_convert_service_record_row parses Athena array string to Python list.

        Mutation R3: _parse_array_string returns None → parts always None.
        """
        svc_data = _svc_rows("MRDN001", 2, per_vin_count=5)
        # rows 0 and 1 have parts "[oil_filter, 5w30]"
        raw, failed = self._run_adp_with_svc_rows(svc_data)
        assert not failed.get("service_records")
        rows = raw.get("service_records") or []
        with_parts = [r for r in rows if r.get("parts_used") is not None]
        assert with_parts, "At least one row must have parsed parts"
        assert with_parts[0]["parts_used"] == ["oil_filter", "5w30"], (
            f"parts_used must be parsed from '[oil_filter, 5w30]'; "
            f"got {with_parts[0]['parts_used']!r}"
        )

    def test_12_rows_completed_is_per_vin_count(self):
        """12 service records for one VIN: completed = per_vin_count=12, not len(10).

        Mutation R1: read old 'count' key → per_vin_count not found → S8 fires.
        """
        svc = [job._convert_service_record_row({
            "vin": "MRDN001", "service_id": f"SVC-{i:03d}",
            "service_date": f"2026-09-{i + 1:02d}",
            "service_type": "OIL", "outcome": None,
            "parts_used": None, "dtc_codes": None, "per_vin_count": "12",
        }) for i in range(12)]
        result, items = self._run_full_pipeline(svc)
        assert result["written"] == 1, f"Expected 1 car written; got {result}"
        svc_block = items[0].get("service", {})
        assert svc_block.get("completed") == 12, (
            f"completed must be per_vin_count=12 (not len=10); "
            f"got {svc_block.get('completed')}"
        )

    def test_12_rows_recent_has_10_items(self):
        """12 rows for one VIN: recent capped at 10 items.

        Mutation R2: svc_agg[:1] → recent has 1 item.
        """
        svc = [job._convert_service_record_row({
            "vin": "MRDN001", "service_id": f"SVC-{i:03d}",
            "service_date": f"2026-09-{i + 1:02d}",
            "service_type": "OIL", "outcome": None,
            "parts_used": None, "dtc_codes": None, "per_vin_count": "12",
        }) for i in range(12)]
        result, items = self._run_full_pipeline(svc)
        svc_block = items[0].get("service", {})
        recent = svc_block.get("recent") or []
        assert len(recent) == 10, (
            f"recent must be capped at 10; got {len(recent)}"
        )

    def test_12_rows_recent_newest_first(self):
        """Newest date appears first in recent.

        Mutation R4: ORDER BY ASC in SQL → _RoutedAthena delivers oldest-first
        rows which, after conversion, would put oldest in recent[0].
        (Simulated here: rows already sorted by date desc, as the SQL guarantees.)
        """
        # Dates: 2026-09-12 down to 2026-09-01 (newest first, as the SQL delivers)
        svc = [job._convert_service_record_row({
            "vin": "MRDN001", "service_id": f"SVC-{i:03d}",
            "service_date": f"2026-09-{12 - i:02d}",  # descending dates
            "service_type": "OIL", "outcome": None,
            "parts_used": None, "dtc_codes": None, "per_vin_count": "12",
        }) for i in range(12)]
        result, items = self._run_full_pipeline(svc)
        svc_block = items[0].get("service", {})
        recent = svc_block.get("recent") or []
        assert len(recent) >= 2
        dates = [i["date"] for i in recent if i.get("date")]
        for i in range(len(dates) - 1):
            assert dates[i] >= dates[i + 1], (
                f"recent must be newest first; dates={dates}"
            )

    def test_parts_parsed_from_athena_string(self):
        """R3 mutation guard: parts_used parsed from Athena '[a, b]' string.

        Mutation R3: _parse_array_string returns None → parts always None.
        """
        svc = [job._convert_service_record_row({
            "vin": "MRDN001", "service_id": f"SVC-{i:03d}",
            "service_date": f"2026-09-{i + 1:02d}",
            "service_type": "OIL", "outcome": None,
            # Put parts on the newest rows (i>=10) so they survive the top-10 cap
            "parts_used": "[oil_filter, 5w30]" if i >= 10 else None,
            "dtc_codes": None, "per_vin_count": "12",
        }) for i in range(12)]
        result, items = self._run_full_pipeline(svc)
        svc_block = items[0].get("service", {})
        recent = svc_block.get("recent") or []
        with_parts = [i for i in recent if i.get("parts") is not None]
        assert with_parts, "At least one recent item must have parsed parts"
        assert with_parts[0]["parts"] == ["oil_filter", "5w30"], (
            f"parts must be parsed list; got {with_parts[0]['parts']!r}"
        )

    def test_failed_reads_empty_on_valid_batch(self):
        """No failed reads when all 12 rows have valid per_vin_count.

        Mutation R1: check old 'count' key → S8 fires for every batch.
        """
        svc_data = _svc_rows("MRDN001", 12, per_vin_count=12)
        raw, failed = self._run_adp_with_svc_rows(svc_data)
        assert not failed.get("service_records"), (
            "service_records must not fail with valid per_vin_count"
        )

    def test_athena_rows_to_item_codes_parts_dates(self):
        """Review cycle 2 Critical, step 2: Athena strings → converter → run() → item.

        The rows are what the SQL returns (newest first, per_vin_count on each). The
        newest record carries dtc_codes '[P0420]' and parts; the snapshot's recent[0]
        must carry codes ['P0420'] and the parsed parts, completedAsOf must be the
        newest service_date, and completed the per-VIN count, not the row count.
        """
        rows = [
            ["MRDN001", "SVC-020", "2026-10-20", "BRAKE_INSPECTION", "PASS",
             "[brake_pads]", "[P0420]", "14"],
            ["MRDN001", "SVC-019", "2026-09-30", "OIL_CHANGE", None,
             "[oil_filter, 5w30]", None, "14"],
            ["MRDN001", "SVC-018", "2026-08-01", "TIRE_ROTATION", None,
             None, "[]", "14"],
        ]
        raw, failed = self._run_adp_with_svc_rows(rows)
        assert not failed.get("service_records"), f"failed={failed}"
        result, items = self._run_full_pipeline(raw["service_records"])
        assert result["written"] == 1, f"Expected 1 car written; got {result}"
        svc_block = items[0]["service"]
        assert svc_block["completed"] == 14
        assert svc_block["completedAsOf"] == "2026-10-20"
        recent = svc_block["recent"]
        assert [i["id"] for i in recent] == ["SVC-020", "SVC-019", "SVC-018"]
        assert recent[0]["codes"] == ["P0420"]
        assert recent[0]["parts"] == ["brake_pads"]
        assert recent[0]["date"] == "2026-10-20"
        assert recent[0]["type"] == "BRAKE_INSPECTION"
        assert recent[0]["outcome"] == "PASS"
        assert recent[1]["codes"] is None
        assert recent[1]["parts"] == ["oil_filter", "5w30"]
        assert recent[2]["codes"] is None and recent[2]["parts"] is None


# ── C1.4: _parse_array_string cases ──────────────────────────────────────────

class TestParseArrayString:
    """C1.4: _parse_array_string handles all real Athena ARRAY<VARCHAR> shapes.

    Mutation R3: return None always → parts and codes never shown.
    """

    def test_athena_text_format(self):
        """[oil_filter, 5w30] → ['oil_filter', '5w30']."""
        result = job._parse_array_string("[oil_filter, 5w30]")
        assert result == ["oil_filter", "5w30"], (
            f"Athena text array must parse to list; got {result!r}"
        )

    def test_empty_athena_array(self):
        """[] → None (empty array treated as null)."""
        result = job._parse_array_string("[]")
        assert result is None, (
            f"Empty array must return None; got {result!r}"
        )

    def test_none_input(self):
        """None → None."""
        result = job._parse_array_string(None)
        assert result is None, "None input must return None"

    def test_json_form(self):
        '''["P0001","P0420"] → ['P0001', 'P0420'].'''
        result = job._parse_array_string('["P0001","P0420"]')
        assert result == ["P0001", "P0420"], (
            f"JSON array form must parse correctly; got {result!r}"
        )

    def test_already_a_list(self):
        """Already a list → returned as-is (converted to strings)."""
        result = job._parse_array_string(["oil_filter", "oil_5w30"])
        assert result == ["oil_filter", "oil_5w30"], (
            f"List input must pass through; got {result!r}"
        )

    def test_single_element(self):
        """[oil_filter] → ['oil_filter']."""
        result = job._parse_array_string("[oil_filter]")
        assert result == ["oil_filter"], (
            f"Single-element array must parse to 1-element list; got {result!r}"
        )

    def test_empty_string_returns_none(self):
        """'' → None (no content)."""
        result = job._parse_array_string("")
        assert result is None, "Empty string must return None"


# ── R6 / R10: additional mutant guards ────────────────────────────────────────

class TestR6MultiVinPerVinCount:
    """R6 mutant guard: COUNT(*) OVER (PARTITION BY vin) must differ from COUNT(*) OVER ()
    when multiple VINs are in the result.

    With one VIN only (the baseline tests), both give the same count.  With two VINs,
    they diverge: PARTITION BY vin gives each VIN's count, OVER () gives the total.
    """

    def test_two_vins_completed_uses_per_vin_not_total(self):
        """VIN1 has 5 records (per_vin_count=5), VIN2 has 7 (per_vin_count=7).

        Mutation R6: COUNT(*) OVER () → per_vin_count = 12 for both VINs.
        With PARTITION BY vin, VIN1.completed=5 and VIN2.completed=7 (if both are written).
        """
        from decimal import Decimal

        car1 = {
            "vehicleId": "VEH-001", "vin": "MRDN001",
            "startingFacts": {
                "startOdometerMi": Decimal("1000"),
                "inServiceDate": "2025-01-01",
                "batteryCapacityKwh": Decimal("100"),
                "batteryStartSohPct": Decimal("100"),
            },
        }
        car2 = {
            "vehicleId": "VEH-002", "vin": "MRDN002",
            "startingFacts": {
                "startOdometerMi": Decimal("2000"),
                "inServiceDate": "2025-02-01",
                "batteryCapacityKwh": Decimal("100"),
                "batteryStartSohPct": Decimal("100"),
            },
        }
        # VIN1: 5 records, per_vin_count=5; VIN2: 7 records, per_vin_count=7
        svc_rows = (
            [job._convert_service_record_row({
                "vin": "MRDN001", "service_id": f"S1-{i:03d}",
                "service_date": f"2026-09-{i + 1:02d}",
                "service_type": "OIL", "outcome": None,
                "parts_used": None, "dtc_codes": None, "per_vin_count": "5",
            }) for i in range(5)]
            + [job._convert_service_record_row({
                "vin": "MRDN002", "service_id": f"S2-{i:03d}",
                "service_date": f"2026-08-{i + 1:02d}",
                "service_type": "TIRE", "outcome": None,
                "parts_used": None, "dtc_codes": None, "per_vin_count": "7",
            }) for i in range(7)]
        )
        adp_batch = ({
            **{k: [] for k in ("daily_usage", "energy_usage", "tire_health",
                               "pm_status", "faults")},
            "service_records": svc_rows,
            "managed_vins": [{"vin": "MRDN001"}, {"vin": "MRDN002"}],
        }, {})
        written = []
        readers = {"cars": lambda: [car1, car2], **_empty_readers()}
        result = job.run("2026-10-22", adp_batch, readers,
                         lambda items: written.extend(items) or len(items))
        assert result["written"] == 2, f"Both cars must be written; got {result['written']}"
        by_vin = {item["vin"]: item for item in written}
        svc1 = by_vin["MRDN001"]["service"]
        svc2 = by_vin["MRDN002"]["service"]
        assert svc1.get("completed") == 5, (
            f"VIN1 completed must be per_vin_count=5; got {svc1.get('completed')}"
        )
        assert svc2.get("completed") == 7, (
            f"VIN2 completed must be per_vin_count=7; got {svc2.get('completed')}"
        )


class TestR10CmsProjectionIncludesCategory:
    """R10 mutant guard: read_cms_service_history must SELECT category, serviceId, provenance.

    Mutation R10: remove category from ProjectionExpression → category is absent
    from every row → type is None for all CMS recent items.
    Task 1.2: also pins serviceId and provenance (spec § D, § D5).
    """

    def test_cms_scan_projection_includes_category(self):
        """read_cms_service_history ProjectionExpression must include category, serviceId, provenance.

        Mutation R10: remove category → type always None in CMS recent items.
        Task 1.2 mutations: remove serviceId → dedup cannot match; remove provenance →
        dedup cannot filter on provenance.
        """
        import inspect
        src = inspect.getsource(job.read_cms_service_history)
        # Direct check: the projection string line
        proj_line = next(
            (l for l in src.splitlines() if "ProjectionExpression" in l),
            ""
        )
        for field in ("category", "serviceId", "provenance"):
            assert field in proj_line, (
                f"ProjectionExpression line must include '{field}'; "
                f"got: {proj_line!r}"
            )

    def test_cms_scan_projection_exact(self):
        """The scan sends exactly this projection (no free-text field such as notes or description)."""
        calls: list[dict] = []

        class _T:
            def scan(self, **kw):
                calls.append(kw)
                return {"Items": [
                    {"vehicleId": "V1", "serviceDate": "2026-11-15", "status": "COMPLETED",
                     "serviceId": "RO-1", "provenance": "dms_repair_order"},
                    {"vehicleId": "V1", "serviceDate": "2026-11-16", "status": "scheduled"},
                ]}

        rows = job.read_cms_service_history(svc_table=_T())
        assert calls[0]["ProjectionExpression"] == "vehicleId, serviceDate, #st, category, serviceId, provenance"
        assert calls[0]["ExpressionAttributeNames"] == {"#st": "status"}
        assert [r["serviceId"] for r in rows] == ["RO-1"]
        assert rows[0]["provenance"] == "dms_repair_order"
