"""fetch_cost_rows and fetch_tire_health chunk the vin list (Athena's bind limit).

issues/2026-10-05-fi-bind-limit-above-999-vehicles

Both functions sent every vin in one Athena query and raised ValueError past
_MAX_BIND_COUNT (3,000 binds): fetch_cost_rows binds 3 × (1 + N), so N ≤ 999;
fetch_tire_health binds 2 + N. FI's member list is every vehicles row with a
fleetId, so the portal-wide lifecycle refresh failed once more than 999 vehicles
were enrolled (4,250 after CMS-to-ADP stage 1 task 6.1).

Now each sends one query per chunk, every query within the bind limit, and the
rows concatenate. The fake Athena answers each query only for the vins it bound,
so a vin dropped from, or duplicated across, chunks shows in the output.
"""
from __future__ import annotations

import datetime
import re
from typing import Any

import pytest

from services.fleet_intelligence import adp_source

_COST_COLS = ["vin", "year_month", "maintenance_cost", "fuel_cost", "total_miles"]
_TIRE_COLS = ["vin", "tire_position", "tread_depth_mm", "wear_category", "needs_replacement", "event_time"]
_POSITIONS = ("FL", "FR", "RL", "RR")
_VIN = re.compile(r"^'(MRDN[0-9A-Z]+)'$")


def _vins(n: int, start: int = 0) -> list[str]:
    return [f"MRDN{i:013d}" for i in range(start, start + n)]


class _FakeAthena:
    """Answers each query for the vins it bound; pages results 1,000 rows at a time."""

    def __init__(self, fail_query: int | None = None, clock: dict | None = None) -> None:
        self.queries: list[dict[str, Any]] = []
        self.fail_query = fail_query  # this query (0-based) ends FAILED
        self.clock = clock  # each start advances it by 10 s

    def start_query_execution(self, **kw: Any) -> dict:
        if self.clock is not None:
            self.clock["t"] += 10
        params = kw.get("ExecutionParameters") or []
        # Distinct, in bind order: the cost query binds its chunk once per CTE.
        vins = list(dict.fromkeys(m.group(1) for m in (_VIN.match(p) for p in params) if m))
        sql = kw["QueryString"]
        if "vehicle_identity" in sql:
            kind, cols = "makes", ["vin", "make"]
            rows = [[v, "Meridian"] for v in vins]
        elif "tire_health" in sql:
            kind, cols = "tire", _TIRE_COLS
            rows = [[v, p, "6.5", "good", "false", "2026-09-01T00:00:00Z"] for v in vins for p in _POSITIONS]
        else:
            kind, cols = "cost", _COST_COLS
            rows = [[v, ym, "10", "5", "100"] for v in vins for ym in ("2026-08", "2026-09")]
        self.queries.append({"kind": kind, "params": params, "vins": vins, "sql": sql,
                             "cols": cols, "rows": rows})
        return {"QueryExecutionId": str(len(self.queries) - 1)}

    def get_query_execution(self, QueryExecutionId: str) -> dict:
        if int(QueryExecutionId) == self.fail_query:
            return {"QueryExecution": {"Status": {"State": "FAILED", "StateChangeReason": "boom"}}}
        return {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}

    def get_query_results(self, QueryExecutionId: str, MaxResults: int, NextToken: str | None = None) -> dict:
        q = self.queries[int(QueryExecutionId)]
        start = int(NextToken or 0)
        page_rows = q["rows"][start:start + MaxResults - (0 if start else 1)]
        out_rows = [] if start else [{"Data": [{"VarCharValue": c} for c in q["cols"]]}]
        out_rows += [{"Data": [{"VarCharValue": v} for v in r]} for r in page_rows]
        out: dict[str, Any] = {"ResultSet": {"Rows": out_rows}}
        end = start + len(page_rows)
        if end < len(q["rows"]):
            out["NextToken"] = str(end)
        return out

    def stop_query_execution(self, **_kw: Any) -> dict:
        return {}

    def of(self, kind: str) -> list[dict]:
        return [q for q in self.queries if q["kind"] == kind]


class _FakeDdb:
    """The vehicles table Scan, in pages."""

    def __init__(self, vin_fleets: list[tuple[str, str]]) -> None:
        self.items = [{"vin": {"S": v}, "vehicleId": {"S": f"VEH-{v[-6:]}"}, "fleetId": {"S": f}}
                      for v, f in vin_fleets]

    def scan(self, **kw: Any) -> dict:
        start = int((kw.get("ExclusiveStartKey") or {}).get("i", {}).get("N", 0))
        out: dict[str, Any] = {"Items": self.items[start:start + 1000]}
        if start + 1000 < len(self.items):
            out["LastEvaluatedKey"] = {"i": {"N": str(start + 1000)}}
        return out


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("ADP_STAGE", "staging")
    monkeypatch.setenv("ADP_REGION", "us-east-1")
    monkeypatch.setenv("ATHENA_WORKGROUP", "cms-staging-analytics")
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", "s3://example-results/fi/")
    monkeypatch.setenv("ADP_DATA_PROVENANCE", "simulated")
    monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
    monkeypatch.setattr(adp_source, "_today", lambda: datetime.date(2026, 10, 5))


def _cost(vin_fleets, fleet_id=None):
    athena = _FakeAthena()
    rows = adp_source.fetch_cost_rows(None, 12, fleet_id=fleet_id, athena_client=athena,
                                      ddb_client=_FakeDdb(vin_fleets), poll_interval=0)
    return rows, athena


def _tire(vin_fleets, fleet_id=None):
    athena = _FakeAthena()
    rows = adp_source.fetch_tire_health(None, fleet_id=fleet_id, athena_client=athena,
                                        ddb_client=_FakeDdb(vin_fleets), poll_interval=0)
    return rows, athena


def _each_vin_once(queries: list[dict], want: list[str]) -> None:
    seen = [v for q in queries for v in q["vins"]]
    assert len(seen) == len(set(seen)), "a vin was sent in two chunks"
    assert set(seen) == set(want)


class TestCostRowsChunking:
    def test_4250_vehicles_read_in_five_queries_within_the_bind_limit(self):
        vins = _vins(4250)
        rows, athena = _cost([(v, "demo-rental-carshare") for v in vins])
        cost = athena.of("cost")
        assert [len(q["vins"]) for q in cost] == [999, 999, 999, 999, 254]
        for q in cost:
            assert len(q["params"]) == 3 * (1 + len(q["vins"])) <= adp_source._MAX_BIND_COUNT
            # Each CTE pushes down exactly this chunk's vins.
            assert q["sql"].count("vin IN (" + ", ".join(["?"] * len(q["vins"])) + ")") >= 3
        _each_vin_once(cost, vins)
        assert len(rows) == 4250 * 2
        assert {r["make"] for r in rows} == {"Meridian"}
        # Makes: one lookup per distinct vin, in chunks within the guard.
        makes = athena.of("makes")
        assert [len(q["vins"]) for q in makes] == [3000, 1250]
        _each_vin_once(makes, vins)

    @pytest.mark.parametrize("n, chunks", [(999, [999]), (1000, [999, 1]), (1998, [999, 999])])
    def test_chunk_boundaries(self, n, chunks):
        vins = _vins(n)
        rows, athena = _cost([(v, "F") for v in vins])
        assert [len(q["vins"]) for q in athena.of("cost")] == chunks
        assert len(rows) == n * 2

    def test_a_fleet_scoped_read_sends_only_that_fleets_vins(self):
        rental, other = _vins(3000), _vins(1250, start=5000)
        rows, athena = _cost([(v, "demo-rental-carshare") for v in rental]
                             + [(v, "demo-lastmile-delivery") for v in other],
                             fleet_id="demo-rental-carshare")
        cost = athena.of("cost")
        assert [len(q["vins"]) for q in cost] == [999, 999, 999, 3]
        _each_vin_once(cost, rental)
        assert {r["fleetId"] for r in rows} == {"demo-rental-carshare"}
        assert len(rows) == 3000 * 2


class TestTireHealthChunking:
    def test_4250_vehicles_read_in_two_queries_within_the_bind_limit(self):
        vins = _vins(4250)
        rows, athena = _tire([(v, "F") for v in vins])
        tire = athena.of("tire")
        assert [len(q["vins"]) for q in tire] == [2998, 1252]
        for q in tire:
            assert len(q["params"]) == 2 + len(q["vins"]) <= adp_source._MAX_BIND_COUNT
            assert q["params"][:2] == ["'2026-07-07'", "'2026-10-05'"]
        _each_vin_once(tire, vins)
        assert len(rows) == 4250
        assert all(len(r["positions"]) == 4 for r in rows)

    @pytest.mark.parametrize("n, chunks", [(2998, [2998]), (2999, [2998, 1])])
    def test_chunk_boundaries(self, n, chunks):
        vins = _vins(n)
        rows, athena = _tire([(v, "F") for v in vins])
        assert [len(q["vins"]) for q in athena.of("tire")] == chunks
        assert len(rows) == n


class TestALaterChunkFailing:
    """A failed or timed-out chunk fails the whole read (review cycle 2, W2).

    Returning the other chunks' rows would lower fleet CPM and drop vehicles with no
    visible error.
    """

    @pytest.mark.parametrize("fn, kwargs", [
        (adp_source.fetch_cost_rows, {"window_months": 12}),
        (adp_source.fetch_tire_health, {}),
    ])
    def test_a_failed_second_chunk_raises(self, fn, kwargs):
        athena = _FakeAthena(fail_query=1)
        with pytest.raises(adp_source.AthenaCursorError):
            fn(None, fleet_id=None, athena_client=athena,
               ddb_client=_FakeDdb([(v, "F") for v in _vins(4250)]), poll_interval=0, **kwargs)
        assert len(athena.queries) == 2

    @pytest.mark.parametrize("fn, kwargs", [
        (adp_source.fetch_cost_rows, {"window_months": 12}),
        (adp_source.fetch_tire_health, {}),
    ])
    def test_the_deadline_passing_between_chunks_raises(self, fn, kwargs):
        clock = {"t": 0}
        athena = _FakeAthena(clock=clock)
        with pytest.raises(adp_source.AthenaTimeoutError):
            fn(None, fleet_id=None, athena_client=athena,
               ddb_client=_FakeDdb([(v, "F") for v in _vins(4250)]), poll_interval=0,
               deadline=15, clock=lambda: clock["t"], **kwargs)
        assert len(athena.queries) == 2
