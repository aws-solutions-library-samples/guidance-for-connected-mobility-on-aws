"""Task 5.2: FI per-car readers agree with derive.py on tire status, PM open count, and fault open count.

Same ADP-shaped fixture (all-string rows, as Athena VarCharValue output) fed to both paths.

FI per-car readers (services/fleet_intelligence/):
  lifecycle._derive_tire_status  lifecycle.py:190
    Input: tire_snapshot {"positions": [{position, treadDepthMm, wearCategory, needsReplacement}]}
    built by fetch_tire_health (adp_source.py) from ADP tire_health table.
    Tire window anchors: FI reads event_date >= _today()-90 .. _today(); on a scheduled run
    _today()==dataThrough+1, giving window start = dataThrough-89 = same as the snapshot's
    dataThrough-(TIRE_WINDOW_DAYS-1).  Tests patch adp_source._today to dataThrough+1.
    "needs_replacement" if any position has needsReplacement True or wearCategory=="replace";
    "monitor" if any "monitor"; "unknown" when positions empty/None; else "healthy".

  health_source.get_pm_compliance  health_source.py:464
    Cache items carry status from pm_vehicle_status SQL view (health_refresh.py:46):
      SELECT vin, fleet_id, task_code, basis, …, status, data_as_of
      FROM adp_{stage}_fleet_health.pm_vehicle_status
    PM seam: FI reads this LIVE view hourly; the snapshot reads its pm_vehicle_status_daily
    copy (one row per vin+task per day) at the data-through marker.
    status is an ADP-computed column ("overdue","due","current","no_history").
    Per-car open comes from per-(vin,task) rows in response["data"] (not byStatus,
    which is a fleet-level rollup).

  health_source.get_vehicle_faults  health_source.py:379
    Cache items carry status from vehicle_fault_status SQL view (health_refresh.py:33):
      SELECT vin, …, f.status, … FROM adp_{stage}_fleet_health.vehicle_fault_status f …
    Fault view rule (G6-D1): status='open' while an occurrence is uncleared, 'cleared'
    when every occurrence has cleared with no repair, or when a qualifying DMS repair is
    dated on or after the last sighting.  Per-car open = count(status=="open").

derive.py equivalents (services/vehicle_snapshot/derive.py):
  derive_service derive.py:97   — pm_open  = count(status in ("overdue","due")) per car
  derive_faults  derive.py:153  — open     = distinct codes with status == 'open' per car

Notes: .kiro/specs/2026-10-22-vehicle-data-consistency/decisions.md
"""
from __future__ import annotations
import datetime
import json
import re
import boto3
import pytest
from botocore.stub import Stubber

from services.fleet_intelligence import health_source
from services.fleet_intelligence import adp_source as _adp_src
from services.fleet_intelligence.health_refresh import parse_fault, parse_pm, read_faults, read_pm
from services.fleet_intelligence.lifecycle import _derive_tire_status
from services.vehicle_snapshot import job as _job
from services.vehicle_snapshot.derive import derive_service, derive_faults
from services.vehicle_snapshot.job import (
    _convert_tire_row, _convert_pm_row, _convert_fault_row, _build_tires,
    TIRE_WINDOW_DAYS,
)

# ── FI seam constants ─────────────────────────────────────────────────────────

_ADMIN = {"cognito:groups": "platform-admin"}
_FLEET = "flt-test-001"
_NOW = datetime.datetime(2026, 10, 22, 12, 0, tzinfo=datetime.timezone.utc)
_FRESH_TS = "2026-10-22T11:00:00+00:00"
_STALE_TS = "2026-10-21T09:00:00+00:00"   # 27 h before _NOW → classify_cache → stale
# Coverage stub so get_pm_compliance sees the fleet as covered even with zero items.
_COVERAGE = {"managedFleets": {_FLEET: 10}}


def _cache(items: list) -> dict:
    """Fresh cache object in the shape FI cache readers expect."""
    return {"computed_at": _FRESH_TS, "generation": "g1", "provenance": "test", "items": items}


# ── per-car FI helpers ─────────────────────────────────────────────────────────

# ── Tire tests via real fetch_tire_health (Item 4, C3) ─────────────────────
# Both paths share window start = dataThrough - 89 = 2026-07-25.
# FI: _today() = dataThrough+1 = 2026-10-23; window start = today - 90 = 2026-07-25
# Snap: window start = dataThrough - (TIRE_WINDOW_DAYS - 1) = 2026-10-22 - 89 = 2026-07-25

_TIRE_ATHENA_COLS = [
    "vin", "tire_position", "tread_depth_mm", "wear_category", "needs_replacement", "event_time",
]
_TIRE_VT = "cms-test-vehicles"        # VEHICLES_TABLE_NAME for stub
_TIRE_EXEC_ID = "tire-test-exec0001"
_TIRE_TODAY_DATE = datetime.date(2026, 10, 23)  # dataThrough + 1 day
_TIRE_WIN_START = "2026-07-25"    # dataThrough - (TIRE_WINDOW_DAYS-1) = 2026-10-22 - 89
_TIRE_OUT_WIN   = "2026-07-24"    # one day before window start


def _tf(vin: str, pos: str, wear: str, repl: str,
        ev_date: str, ev_time: str = "10:00:00") -> dict:
    """Tire fixture row with all fields for both paths."""
    return {"vin": vin, "tire_position": pos, "tread_depth_mm": "7.0",
            "wear_category": wear, "needs_replacement": repl, "pressure_psi_avg": "33.0",
            "event_date": ev_date, "event_time": f"{ev_date} {ev_time}"}


def _snapshot_tire_via_windowed(rows: list[dict], data_through: str = "2026-10-22") -> str:
    """Snapshot path driven by the job's REAL tire SQL: its window lower bound, upper
    bound, ORDER BY, and rn filter are read from ``job._tire_health_sql``'s text and
    applied to the rows, then ``_convert_tire_row`` → ``_build_tires`` →
    ``_derive_tire_status``.  Upper bound read from SQL (not hardcoded to data_through)
    so a SQL change to the upper expression also changes this side (W1, W2 fixes)."""
    sql, params = _job._tire_health_sql("staging", data_through)
    assert params == [f"'{data_through}'", f"'{data_through}'"]
    m_low = re.search(r"date_add\('day', -(\d+), CAST\(\? AS DATE\)\)", sql)
    m_up  = re.search(
        r"event_date AS DATE\)\s*<=\s*(?:date_add\('day',\s*(\d+),\s*CAST\(\? AS DATE\)\)"
        r"|CAST\(\? AS DATE\))", sql)
    m_ord = re.search(r"PARTITION BY t2\.vin, t2\.tire_position\s+ORDER BY t2\.(\w+) (DESC|ASC)", sql)
    m_rn  = re.search(r"\) t WHERE t\.rn\s*=\s*(\d+)", sql)
    assert m_low and m_up and m_ord and m_rn, "job tire SQL shape changed; update this helper"
    dt_d = datetime.date.fromisoformat(data_through)
    w_start = (dt_d - datetime.timedelta(days=int(m_low.group(1)))).isoformat()
    up_offset = int(m_up.group(1)) if m_up.group(1) else 0
    w_end   = (dt_d + datetime.timedelta(days=up_offset)).isoformat()
    max_rank = int(m_rn.group(1))
    in_win = [r for r in rows if w_start <= r["event_date"] <= w_end]
    latest = _ranked_per_position(in_win, m_ord.group(1), m_ord.group(2), max_rank)
    tires = _build_tires([_convert_tire_row(r) for r in latest])
    positions = [{"position": p, **d} for p, d in tires.get("positions", {}).items()]
    status, _ = _derive_tire_status({"positions": positions} if positions else None)
    return status


def _ranked_per_position(rows: list[dict], col: str, direction: str, max_rank: int) -> list[dict]:
    """The rank-``max_rank`` row per (vin, tire_position) under ORDER BY <col> <direction>,
    as ``WHERE rn = <max_rank>`` returns it (5.2 cycle 2 W5: a fake returning the top N
    let the job's ``t.rn = 2`` pass every test)."""
    groups: dict = {}
    for r in rows:
        k = (r["vin"], r["tire_position"])
        groups.setdefault(k, []).append(r)
    result = []
    for group in groups.values():
        sorted_g = sorted(group, key=lambda r: r[col], reverse=(direction == "DESC"))
        result.extend(sorted_g[max_rank - 1:max_rank])
    return result


class _TireAthena:
    """Fake Athena for FI's tire query that applies the query's own date parameters,
    VIN binds and ORDER BY direction to the fixture rows, as Athena would. A fake that
    returned pre-filtered rows let FI-side window and order mutants survive (F18 x4, x5)."""

    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows
        self._out: dict = {}

    def start_query_execution(self, **kw):
        q, params = kw["QueryString"], kw["ExecutionParameters"]
        lo, hi = params[0].strip("'"), params[1].strip("'")
        vins = {v.strip("'") for v in params[2:]}
        assert "event_date >= CAST(? AS DATE)" in q and "event_date <= CAST(? AS DATE)" in q
        m = re.search(r"PARTITION BY vin, tire_position\s+ORDER BY (\w+) (DESC|ASC)", q)
        assert m, "FI tire SQL shape changed; update _TireAthena"
        m_rn = re.search(r"FROM ranked WHERE rn\s*=\s*(\d+)", q)
        assert m_rn, "FI tire SQL rn filter not found; update _TireAthena"
        max_rank = int(m_rn.group(1))
        rows = [r for r in self._rows if lo <= r["event_date"] <= hi and r["vin"] in vins]
        eid = f"q{len(self._out)}"
        self._out[eid] = _ranked_per_position(rows, m.group(1), m.group(2), max_rank)
        return {"QueryExecutionId": eid}

    def get_query_execution(self, QueryExecutionId, **_kw):
        return {"QueryExecution": {"QueryExecutionId": QueryExecutionId,
                                   "Status": {"State": "SUCCEEDED"}}}

    def get_query_results(self, QueryExecutionId, **_kw):
        hdr = {"Data": [{"VarCharValue": c} for c in _TIRE_ATHENA_COLS]}
        data = [{"Data": [{"VarCharValue": r[c]} if r.get(c) is not None else {}
                          for c in _TIRE_ATHENA_COLS]} for r in self._out[QueryExecutionId]]
        return {"ResultSet": {"Rows": [hdr] + data, "ResultSetMetadata": {"ColumnInfo": []}}}

    def stop_query_execution(self, **_kw):
        return {}


def _fi_tire_via_stub(vin: str, vid: str, rows: list[dict], monkeypatch) -> str:
    """Real fetch_tire_health over ``_TireAthena`` (the fixture rows, filtered by FI's own
    query) and a stub DynamoDB registry; return _derive_tire_status for vin.

    Patches adp_source._today → dataThrough+1 (scheduled-run anchor, 2026-10-23).
    """
    monkeypatch.setenv("ADP_STAGE", "staging")
    monkeypatch.setenv("ADP_REGION", "us-west-2")
    monkeypatch.setenv("ATHENA_WORKGROUP", "test-wg")
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", "s3://test/out/")
    monkeypatch.setenv("ADP_DATA_PROVENANCE", "simulated")
    monkeypatch.setenv("VEHICLES_TABLE_NAME", _TIRE_VT)
    monkeypatch.setattr(_adp_src, "_today", lambda: _TIRE_TODAY_DATE)

    ddb = boto3.client("dynamodb", region_name="us-west-2")
    ddb_stub = Stubber(ddb)
    ddb_stub.add_response(
        "scan",
        {"Items": [{"vin": {"S": vin}, "vehicleId": {"S": vid},
                    "fleetId": {"S": _FLEET}}],
         "Count": 1, "ScannedCount": 1, "ResponseMetadata": {}},
        expected_params={"TableName": _TIRE_VT,
                         "ProjectionExpression": "vehicleId, vin, fleetId"},
    )
    ath = _TireAthena(rows)
    with ddb_stub:
        result = _adp_src.fetch_tire_health(
            athena_client=ath, ddb_client=ddb, poll_interval=0)
    entry = next((e for e in result if e["vin"] == vin), None)
    if not entry:
        status, _ = _derive_tire_status(None)
        return status
    status, _ = _derive_tire_status({"positions": entry["positions"]})
    return status




def _fault_view_row(vin: str, code: str, status: str, *,
                    last_seen: str = "2026-10-20",
                    repair_ref: str | None = None,
                    repaired_on: str | None = None) -> dict:
    """All-string row shaped like vehicle_fault_status view (_SQL_FAULTS columns)."""
    return {
        "vin": vin, "code": code, "fleet_id": _FLEET,
        "first_seen": "2026-10-01", "last_seen": last_seen,
        "occurrences": "1", "severity_band": "attention",
        "system": "engine", "component_id": None, "status": status,
        "repair_ref": repair_ref, "repaired_on": repaired_on,
        "catalog_version": "v1.0", "data_as_of": "2026-10-20",
        "model": None, "model_year": None,
    }


_VIN_FA, _VIN_FB, _VIN_FC, _VIN_FD = "VIN-FA", "VIN-FB", "VIN-FC", "VIN-FD"

# One cache for the whole fleet (A–C have rows; D has none → FI returns 404).
# The view's status is 'cleared' when every occurrence has cleared, or (G6-D1) when a
# qualifying DMS repair is dated on or after the latest sighting (repair_ref set).
_ALL_FLEET_FAULT_ROWS = [
    _fault_view_row(_VIN_FA, "P0420", "open"),                      # A: 1 open
    _fault_view_row(_VIN_FB, "P0300", "cleared",                    # B: repaired → 0
                    repair_ref="REP-B1", repaired_on="2026-10-10"),
    _fault_view_row(_VIN_FC, "C0035", "open"),                      # C: 1 open
    _fault_view_row(_VIN_FC, "P0171", "cleared"),                   # C: 1 cleared → 1 open total
]


def _fi_fault_open(all_fleet_rows: list[dict], vin: str) -> int | None:
    """FI path: one cache built with real parse_fault on view-shaped rows.
    404 'No fault history' → 0 (D6 rule).
    """
    vids = {r["vin"]: r["vin"] for r in all_fleet_rows}
    items = [parse_fault(r, vids) for r in all_fleet_rows]
    resp = health_source.get_vehicle_faults(_ADMIN, _FLEET, vin, _cache(items), now_utc=_NOW)
    body = json.loads(resp["body"])
    if resp["statusCode"] == 404:
        return 0
    assert resp["statusCode"] == 200, f"unexpected: {resp}"
    return None if body.get("data") is None else sum(
        1 for r in body["data"] if r["status"] == "open"
    )


def _fi_faults_from_cache(vin: str, cache_obj: object) -> int | None:
    """Item-2 helper: call get_vehicle_faults directly; NO early return before FI.
    Unavailable (200 + data=None) → None.  404 → 0.  200 + data → open count.
    """
    resp = health_source.get_vehicle_faults(_ADMIN, _FLEET, vin, cache_obj, now_utc=_NOW)
    body = json.loads(resp["body"])
    if resp["statusCode"] == 200:
        if body.get("data") is None:
            return None
        return sum(1 for r in body["data"] if r["status"] == "open")
    if resp["statusCode"] == 404:
        return 0
    raise AssertionError(f"unexpected: {resp}")


def _fi_pm_from_cache(cache_obj: object) -> int | None:
    """Item-2 helper: call get_pm_compliance directly; NO early return before FI.
    Unavailable (200 + data=None) → None.  Fresh → overdue+due count.
    """
    resp = health_source.get_pm_compliance(
        _ADMIN, _FLEET, cache_obj, coverage=_COVERAGE, now_utc=_NOW,
    )
    body = json.loads(resp["body"])
    if resp["statusCode"] != 200:
        raise AssertionError(f"unexpected: {resp}")
    if body.get("data") is None:
        return None
    by_s = body["summary"]["byStatus"]
    return by_s["overdue"] + by_s["due"]


# ── per-car derive.py helpers ─────────────────────────────────────────────────

def _derive_fault_open(all_fleet_rows: list[dict] | None, vin: str) -> int | None:
    """Snapshot path: filter view-shaped rows by vin, convert, call derive_faults."""
    typed = [_convert_fault_row(r) for r in all_fleet_rows if r.get("vin") == vin]
    return derive_faults(typed)["open"]


# ── fixture rows (all strings, ADP Athena shapes) ─────────────────────────────

_DATA_THROUGH = "2026-10-22"


# ── PM view-shaped rows (all strings, _SQL_PM columns) ────────────────────────
# PM seam: FI reads the live pm_vehicle_status view hourly (health_refresh._SQL_PM);
# the snapshot reads its pm_vehicle_status_daily copy at the data-through marker.
# The view computes status; it is not re-derived by either consumer.

_VIN_PA, _VIN_PB = "VIN-PA", "VIN-PB"
_UNCOVERED = {"managedFleets": {}}  # fleet absent from coverage → summary null


def _pm_view_row(vin: str, task_code: str, status: str,
                 data_as_of: str = _DATA_THROUGH) -> dict:
    """All-string row shaped like pm_vehicle_status view (_SQL_PM columns)."""
    return {
        "vin": vin, "fleet_id": _FLEET, "task_code": task_code,
        "basis": "calendar", "interval_value": "12",
        "last_done_date": None, "last_done_source": None,
        "next_due_date": None, "next_due_miles": None,
        "status": status, "data_as_of": data_as_of,
    }


def _pm_cache_real(view_rows: list[dict]) -> dict:
    """Build PM cache with REAL parse_pm on all-string view rows."""
    vids = {r["vin"]: r["vin"] for r in view_rows}
    return _cache([parse_pm(r, vids) for r in view_rows])


def _fi_pm_open_by_vin(cache_obj: dict, vin: str) -> int:
    """FI PM per-car open count via per-vin rows in data (not byStatus, which is fleet-level)."""
    resp = health_source.get_pm_compliance(
        _ADMIN, _FLEET, cache_obj, coverage=_COVERAGE, now_utc=_NOW,
    )
    assert resp["statusCode"] == 200, resp
    body = json.loads(resp["body"])
    return sum(1 for r in body["data"] if r["vin"] == vin and r["status"] in ("overdue", "due"))


def _derive_pm_for_vin(view_rows: list[dict], vin: str) -> int:
    """derive_service pm_open for one car, filtered from view-shaped rows."""
    typed = [_convert_pm_row(r) for r in view_rows if r.get("vin") == vin]
    return derive_service(typed, [], None, None, None)["open"]


_PM_VIEW_PA_OVERDUE = _pm_view_row(_VIN_PA, "OIL_CHANGE", "overdue")
_PM_VIEW_PB_DUE     = _pm_view_row(_VIN_PB, "TIRE_ROTATION", "due")
_PM_VIEW_TWO_CARS   = [_PM_VIEW_PA_OVERDUE, _PM_VIEW_PB_DUE]

_VIN_PC, _VIN_PD, _VIN_PE = "VIN-PC", "VIN-PD", "VIN-PE"
_PM_VIEW_PC_CURRENT    = _pm_view_row(_VIN_PC, "OIL_CHANGE",    "current")
_PM_VIEW_PD_NOHISTORY  = _pm_view_row(_VIN_PD, "OIL_CHANGE",    "no_history")
_PM_VIEW_PE_NOHISTORY  = _pm_view_row(_VIN_PE, "OIL_CHANGE",    "no_history")
_PM_VIEW_PE_DUE        = _pm_view_row(_VIN_PE, "TIRE_ROTATION", "due")



# ── tests ─────────────────────────────────────────────────────────────────────


class TestFaultsAgreementWithRealParseAndDerive:
    """parse_fault + get_vehicle_faults == derive_faults; one cache, four cars.

    All-string rows shaped like vehicle_fault_status view (_SQL_FAULTS columns).
    The view's status is 'cleared' when every occurrence has cleared, or (G6-D1) when a
    qualifying DMS repair is dated on or after the latest sighting. Car D has no rows.
    FI 404 'No fault history' → 0 (D6 rule; derive [] also → 0).
    m4 guard: the one-cache/multi-car setup catches the VIN-filter drop (m8).
    """

    @pytest.mark.parametrize("vin,expected", [
        (_VIN_FA, 1),   # A: one open code
        (_VIN_FB, 0),   # B: cleared with repair_ref set → 0
        (_VIN_FC, 1),   # C: one open + one cleared → 1
        (_VIN_FD, 0),   # D: no rows → FI 404 → 0; derive [] → 0
    ])
    def test_fault_open_agrees(self, vin, expected):
        fi = _fi_fault_open(_ALL_FLEET_FAULT_ROWS, vin)
        drv = _derive_fault_open(_ALL_FLEET_FAULT_ROWS, vin)
        assert fi == expected, f"FI open={fi!r} for {vin!r}, expected {expected}"
        assert drv == expected, f"derive open={drv!r} for {vin!r}, expected {expected}"
        assert fi == drv

    def test_car_d_fi_returns_404_mapped_explicitly_to_zero(self):
        """D6: FI's 404 'No fault history' is the real response; helper maps it to 0."""
        vids = {r["vin"]: r["vin"] for r in _ALL_FLEET_FAULT_ROWS}
        items = [parse_fault(r, vids) for r in _ALL_FLEET_FAULT_ROWS]
        resp = health_source.get_vehicle_faults(
            _ADMIN, _FLEET, _VIN_FD, _cache(items), now_utc=_NOW
        )
        assert resp["statusCode"] == 404, resp
        assert "No fault history" in json.loads(resp["body"]).get("error", "")
        assert _fi_fault_open(_ALL_FLEET_FAULT_ROWS, _VIN_FD) == 0

    def test_parse_fault_enforces_status_open_or_cleared(self):
        """Catches: parse_fault dropping its status check (new mutant)."""
        bad_row = _fault_view_row(_VIN_FA, "P0420", "INVALID")
        with pytest.raises(ValueError):
            parse_fault(bad_row, {_VIN_FA: _VIN_FA})

    def test_status_none_row_not_counted_as_open(self):
        """x1 (g52b.log) derive unit pin: status=None must NOT count as open.
        Caught here as a one-side derive test (x1 changes derive_faults only).
        """
        row = _convert_fault_row({"vin": "V-X", "code": "P9999", "status": None,
                                   "last_seen": "2026-10-20"})
        result = derive_faults([row])
        assert result["open"] == 0, result  # battery x1 → open=1 → fails here

    def test_duplicate_vin_code_fails_both_sides(self, monkeypatch):
        """S3: duplicate (vin, code) fails the read on both sides.
        FI: read_faults raises ValueError → failed read.
        derive: _check_fault_rows → (None, True).
        (x1's catch is the derive unit pin above, not an agreement test.)
        """
        dup_rows = [
            _fault_view_row(_VIN_FA, "P0420", "open"),
            _fault_view_row(_VIN_FA, "P0420", "cleared"),   # duplicate (vin, code)
        ]
        monkeypatch.setenv("ADP_STAGE", "staging")
        monkeypatch.setenv("ATHENA_WORKGROUP", "fi-wg")
        monkeypatch.setenv("ATHENA_OUTPUT_LOC", "s3://b/fi/")
        monkeypatch.setattr(
            _adp_src, "run_query",
            lambda sql, **_kw: dup_rows if "vehicle_fault_status" in sql else [],
        )
        with pytest.raises(ValueError, match="duplicate"):
            read_faults(None, {_VIN_FA: _VIN_FA})
        # derive path
        typed = [_convert_fault_row(r) for r in dup_rows]
        _, failed = _job._check_fault_rows(typed)
        assert failed, "_check_fault_rows must fail on duplicate (vin, code)"


class TestFailedCacheMapsToNull:
    """C2: None / stale / malformed cache → FI 200 data=null + unavailableReason.
    Helper maps ONLY that to None; 404 stays 0.  derive_faults(None) → open=None.
    No early return in _fi_faults_from_cache/_fi_pm_from_cache before FI is called.
    m4 guard: None cache → FI must return 200 unavailable, not 404 (which helper → 0).
    m5 guard: None cache → FI must return data=None, not a zero-count fresh response.
    """

    @pytest.mark.parametrize("cache_obj,reason", [
        (None, "not_computed"),
        ({"computed_at": _STALE_TS, "items": []}, "stale"),
        ({"computed_at": _FRESH_TS, "items": "not_a_list"}, "unexpected_shape"),
    ])
    def test_get_vehicle_faults_returns_unavailable(self, cache_obj, reason):
        resp = health_source.get_vehicle_faults(
            _ADMIN, _FLEET, _VIN_FA, cache_obj, now_utc=_NOW
        )
        assert resp["statusCode"] == 200, resp          # m4 guard: NOT 404
        body = json.loads(resp["body"])
        assert body["data"] is None, body               # m5 guard: NOT a list
        assert body["unavailableReason"] == reason, body

    @pytest.mark.parametrize("cache_obj,reason", [
        (None, "not_computed"),
        ({"computed_at": _STALE_TS, "items": []}, "stale"),
        ({"computed_at": _FRESH_TS, "items": "not_a_list"}, "unexpected_shape"),
    ])
    def test_get_pm_compliance_returns_unavailable(self, cache_obj, reason):
        resp = health_source.get_pm_compliance(
            _ADMIN, _FLEET, cache_obj, coverage=_COVERAGE, now_utc=_NOW
        )
        assert resp["statusCode"] == 200, resp
        body = json.loads(resp["body"])
        assert body["data"] is None, body
        assert body["unavailableReason"] == reason, body

    @pytest.mark.parametrize("cache_obj", [
        None,
        {"computed_at": _STALE_TS, "items": []},
        {"computed_at": _FRESH_TS, "items": "not_a_list"},
    ])
    def test_faults_helper_maps_unavailable_to_none(self, cache_obj):
        """_fi_faults_from_cache calls FI then maps unavailable → None, not 0."""
        assert _fi_faults_from_cache(_VIN_FA, cache_obj) is None

    @pytest.mark.parametrize("cache_obj", [
        None,
        {"computed_at": _STALE_TS, "items": []},
        {"computed_at": _FRESH_TS, "items": "not_a_list"},
    ])
    def test_pm_helper_maps_unavailable_to_none(self, cache_obj):
        """_fi_pm_from_cache calls FI then maps unavailable → None, not 0."""
        assert _fi_pm_from_cache(cache_obj) is None

    def test_faults_helper_404_maps_to_zero_not_none(self):
        """ONLY unavailable (data=None) → None; 404 'No fault history' stays 0."""
        vids = {r["vin"]: r["vin"] for r in _ALL_FLEET_FAULT_ROWS}
        items = [parse_fault(r, vids) for r in _ALL_FLEET_FAULT_ROWS]
        result = _fi_faults_from_cache(_VIN_FD, _cache(items))
        assert result == 0, f"expected 0 for 404, got {result!r}"

    def test_derive_service_failed_pm_read_returns_null_open(self):
        """5.2 cycle 2 W6: a failed PM read (pm_rows None) with an AVX list is null, not 0.
        Mutant h3 (failed PM read → open 0) is caught here."""
        assert derive_service(None, [], None, None, None)["open"] is None

    def test_derive_faults_none_input_returns_null_open(self):
        """derive_faults(None) → open=None per D6 failed-read rule."""
        result = derive_faults(None)
        assert result["open"] is None
        assert result["history"] is None


class TestPmRealParseTwoCarsPerCache:
    """W1 PM, S1, W3, W4: real parse_pm on view rows; per-car open asserted.
    byStatus is fleet-level (total overdue+due); per-car open comes from data rows.
    W3 guard: current and empty-list cases on the real parse_pm path.
    W4 guard: no_history cases; never counted as open (D6).
    """

    def test_car_pa_overdue_fi_and_derive_agree(self):
        cache = _pm_cache_real(_PM_VIEW_TWO_CARS)
        fi = _fi_pm_open_by_vin(cache, _VIN_PA)
        drv = _derive_pm_for_vin(_PM_VIEW_TWO_CARS, _VIN_PA)
        assert fi == 1, f"FI PA overdue: {fi}"
        assert drv == 1, f"derive PA overdue: {drv}"
        assert fi == drv

    def test_car_pb_due_fi_and_derive_agree(self):
        cache = _pm_cache_real(_PM_VIEW_TWO_CARS)
        fi = _fi_pm_open_by_vin(cache, _VIN_PB)
        drv = _derive_pm_for_vin(_PM_VIEW_TWO_CARS, _VIN_PB)
        assert fi == 1, f"FI PB due: {fi}"
        assert drv == 1, f"derive PB due: {drv}"
        assert fi == drv

    def test_fleet_total_is_sum_of_both_cars(self):
        """byStatus fleet total = PA overdue + PB due = 2; per-car breakdown from data."""
        cache = _pm_cache_real(_PM_VIEW_TWO_CARS)
        resp = health_source.get_pm_compliance(
            _ADMIN, _FLEET, cache, coverage=_COVERAGE, now_utc=_NOW,
        )
        by_s = json.loads(resp["body"])["summary"]["byStatus"]
        assert by_s["overdue"] + by_s["due"] == 2

    def test_current_status_not_counted_as_open(self):
        """W3: current PM status is not open on either path."""
        view_rows = [_PM_VIEW_PC_CURRENT]
        cache = _pm_cache_real(view_rows)
        fi  = _fi_pm_open_by_vin(cache, _VIN_PC)
        drv = _derive_pm_for_vin(view_rows, _VIN_PC)
        assert fi  == 0, f"FI: {fi}"
        assert drv == 0, f"derive: {drv}"
        assert fi == drv

    def test_empty_rows_both_zero(self):
        """W3: covered fleet with no PM rows → 0 on both paths."""
        cache = _pm_cache_real([])
        fi  = _fi_pm_open_by_vin(cache, _VIN_PA)
        drv = _derive_pm_for_vin([], _VIN_PA)
        assert fi  == 0, f"FI: {fi}"
        assert drv == 0, f"derive: {drv}"

    def test_no_history_is_zero_not_open(self):
        """W4: no_history is never counted as open (D6).
        g5 guard: derive counting no_history as open → drv=1 → fails."""
        view_rows = [_PM_VIEW_PD_NOHISTORY]
        cache = _pm_cache_real(view_rows)
        fi  = _fi_pm_open_by_vin(cache, _VIN_PD)
        drv = _derive_pm_for_vin(view_rows, _VIN_PD)
        assert fi  == 0, f"FI: {fi}"    # g5 guard
        assert drv == 0, f"derive: {drv}"  # g5 guard
        assert fi == drv

    def test_no_history_plus_due_counts_only_due(self):
        """W4: no_history (0) + due (1) → 1 on both paths.
        g5 guard: derive counting no_history → drv=2 → fails."""
        view_rows = [_PM_VIEW_PE_NOHISTORY, _PM_VIEW_PE_DUE]
        cache = _pm_cache_real(view_rows)
        fi  = _fi_pm_open_by_vin(cache, _VIN_PE)
        drv = _derive_pm_for_vin(view_rows, _VIN_PE)
        assert fi  == 1, f"FI: {fi}"    # g5 guard
        assert drv == 1, f"derive: {drv}"  # g5 guard
        assert fi == drv


class TestPmCoverageFleetCases:
    """W2: covered fleet + no rows → zero counts (not null); uncovered → summary null."""

    def test_covered_fleet_no_rows_returns_zero_counts(self):
        """Coverage lists the fleet; no PM rows → summary present with all-zero counts."""
        resp = health_source.get_pm_compliance(
            _ADMIN, _FLEET, _cache([]), coverage=_COVERAGE, now_utc=_NOW,
        )
        body = json.loads(resp["body"])
        assert resp["statusCode"] == 200
        assert body["summary"] is not None, "covered fleet must get zero counts, not null"
        by_s = body["summary"]["byStatus"]
        assert by_s["overdue"] == 0 and by_s["due"] == 0

    def test_uncovered_fleet_no_rows_summary_is_null(self):
        """Fleet absent from coverage + no rows → summary null (same gate as faults)."""
        resp = health_source.get_pm_compliance(
            _ADMIN, _FLEET, _cache([]), coverage=_UNCOVERED, now_utc=_NOW,
        )
        body = json.loads(resp["body"])
        assert resp["statusCode"] == 200
        assert body["summary"] is None, body


class TestReadPmKeepsMostUrgent:
    """S2: read_pm keep-most-urgent — two rows for one (vin, task), stub Athena client."""

    def test_more_urgent_row_wins(self, monkeypatch):
        """current + overdue for same (vin, task) → overdue kept."""
        monkeypatch.setenv("ADP_STAGE", "staging")
        monkeypatch.setenv("ATHENA_WORKGROUP", "fi-wg")
        monkeypatch.setenv("ATHENA_OUTPUT_LOC", "s3://b/fi/")
        rows = [_pm_view_row(_VIN_PA, "OIL_CHANGE", "current"),
                _pm_view_row(_VIN_PA, "OIL_CHANGE", "overdue")]
        monkeypatch.setattr(_adp_src, "run_query",
                            lambda sql, **_kw: rows if "pm_vehicle_status" in sql else [])
        result = read_pm(None, {_VIN_PA: _VIN_PA})
        assert len(result) == 1
        assert result[0]["status"] == "overdue"

    def test_input_order_does_not_affect_winner(self, monkeypatch):
        """overdue wins regardless of row order in the Athena result."""
        monkeypatch.setenv("ADP_STAGE", "staging")
        monkeypatch.setenv("ATHENA_WORKGROUP", "fi-wg")
        monkeypatch.setenv("ATHENA_OUTPUT_LOC", "s3://b/fi/")
        rows = [_pm_view_row(_VIN_PA, "OIL_CHANGE", "overdue"),
                _pm_view_row(_VIN_PA, "OIL_CHANGE", "current")]
        monkeypatch.setattr(_adp_src, "run_query",
                            lambda sql, **_kw: rows if "pm_vehicle_status" in sql else [])
        result = read_pm(None, {_VIN_PA: _VIN_PA})
        assert len(result) == 1
        assert result[0]["status"] == "overdue"


class TestTireStatusViaFetchTireHealth:
    """Item 4 (C3): tire status via REAL fetch_tire_health with stub Athena + DDB.

    adp_source._today patched to dataThrough + 1 (= 2026-10-23, scheduled-run anchor).
    Both paths share window start = dataThrough - 89 = 2026-07-25.
    Snapshot window applied in Python; SQL itself is pinned in vehicle_snapshot/tests/test_job.py.

    Both sides get the same fixture rows: FI's ``_TireAthena`` applies FI's own query
    (date parameters, VIN binds, ORDER BY), and the snapshot helper applies the window
    and order read from the job's SQL text.
    """

    def test_window_constants_equal(self):
        """TIRE_WINDOW_DAYS (job) == _TIRE_HEALTH_WINDOW_DAYS (adp_source)."""
        from services.fleet_intelligence.adp_source import _TIRE_HEALTH_WINDOW_DAYS
        assert TIRE_WINDOW_DAYS == _TIRE_HEALTH_WINDOW_DAYS

    def test_flag_only_needs_replacement_agrees(self, monkeypatch):
        """wear=ok, needs_repl=true → needs_replacement on both paths.
        m1 (g52b.log): FI-only needsReplacement removed → FI='healthy'; snap unchanged."""
        row = _tf("VRF001", "FL", "ok", "true", "2026-10-22")
        fi = _fi_tire_via_stub("VRF001", "VIDRFID1", [row], monkeypatch)
        snap = _snapshot_tire_via_windowed([row])
        assert fi == "needs_replacement", f"FI: {fi}"
        assert snap == "needs_replacement", f"snap: {snap}"
        assert fi == snap

    def test_monitor_agrees(self, monkeypatch):
        row = _tf("VMO001", "FL", "monitor", "false", "2026-10-22")
        fi = _fi_tire_via_stub("VMO001", "VIDMO001", [row], monkeypatch)
        snap = _snapshot_tire_via_windowed([row])
        assert fi == "monitor" and snap == "monitor" and fi == snap

    def test_healthy_agrees(self, monkeypatch):
        row = _tf("VHE001", "FL", "ok", "false", "2026-10-22")
        fi = _fi_tire_via_stub("VHE001", "VIDHE001", [row], monkeypatch)
        snap = _snapshot_tire_via_windowed([row])
        assert fi == "healthy" and snap == "healthy" and fi == snap

    def test_out_of_window_rows_both_unknown(self, monkeypatch):
        """Row older than window → both return unknown (no reading available)."""
        row = _tf("VOL001", "FL", "replace", "true", _TIRE_OUT_WIN)
        # Both sides get the row; each side's own window must drop it.
        fi = _fi_tire_via_stub("VOL001", "VIDOL001", [row], monkeypatch)
        snap = _snapshot_tire_via_windowed([row])
        assert fi == "unknown", f"FI: {fi}"
        assert snap == "unknown", f"snap: {snap}"

    def test_window_first_day_row_included(self, monkeypatch):
        """Row exactly on window's first day (2026-07-25) is included by both paths."""
        row = _tf("VED001", "FL", "monitor", "false", _TIRE_WIN_START)
        fi = _fi_tire_via_stub("VED001", "VIDED001", [row], monkeypatch)
        snap = _snapshot_tire_via_windowed([row])
        assert fi == "monitor" and snap == "monitor" and fi == snap

    def test_event_time_tiebreak_later_wins(self, monkeypatch):
        """Two rows same date/position, different event_time → later wins on both paths.
        FI: _TireAthena parses FI's ORDER BY (event_time DESC) and rn=1; picks the later.
        Snapshot: reads ORDER BY and rn=1 from the job's SQL text; picks the later.
        x5 (g52b.log): job ORDER BY ASC → snap='healthy'; FI's ORDER BY is independent.
        """
        early = _tf("VTI001", "FL", "ok", "false", "2026-10-22", "08:00:00")
        late  = _tf("VTI001", "FL", "monitor", "false", "2026-10-22", "12:00:00")
        for order in ([late, early], [early, late]):
            fi = _fi_tire_via_stub("VTI001", "VIDTI001", order, monkeypatch)
            snap = _snapshot_tire_via_windowed(order)
            assert fi == "monitor", f"FI picked wrong: {fi} for {order}"
            assert snap == "monitor", f"snap picked wrong: {snap} for {order}"

    def test_today_only_row_fi_reads_snap_unknown(self, monkeypatch):
        """W1 known difference (the spec's decisions log, 2026-10-25 ~00:05Z):
        A row dated _TIRE_TODAY_DATE (dataThrough+1) is in FI's window
        (event_date <= _today()) but not the snapshot's (event_date <= dataThrough).
        g1: FI upper today→today-1 → fi='unknown' → assertion fails.
        g2: job upper adds date_add+1 → snap sees the row → snap!='unknown' → fails.
        """
        row = _tf("VW1001", "FL", "replace", "true", _TIRE_TODAY_DATE.isoformat())
        fi   = _fi_tire_via_stub("VW1001", "VIDW1001", [row], monkeypatch)
        snap = _snapshot_tire_via_windowed([row])
        assert fi   == "needs_replacement", f"FI: {fi}"    # g1 guard
        assert snap == "unknown",           f"snap: {snap}" # g2 guard

    def test_today_row_overrides_yesterday_fi_only(self, monkeypatch):
        """W1: same position, ok on dataThrough and replace on today.
        FI takes today's replace row (needs_replacement via event_time sort);
        snapshot takes the dataThrough ok row (healthy). decisions.md 2026-10-24.
        g1: FI upper today→today-1 → fi='healthy' (only sees 10-22 ok) → fails.
        g2: job upper date_add+1 → snap also sees 10-23 replace → snap!='healthy' → fails.
        """
        row_ok  = _tf("VW2001", "FL", "ok",      "false", "2026-10-22")
        row_rpl = _tf("VW2001", "FL", "replace",  "true",  _TIRE_TODAY_DATE.isoformat())
        fi   = _fi_tire_via_stub("VW2001", "VIDW2001", [row_ok, row_rpl], monkeypatch)
        snap = _snapshot_tire_via_windowed([row_ok, row_rpl])
        assert fi   == "needs_replacement", f"FI: {fi}"    # g1 guard
        assert snap == "healthy",           f"snap: {snap}" # g2 guard

    def test_newer_ok_beats_older_replace(self, monkeypatch):
        """W2 rn=1 (5.2 cycle 2 W2/W5): older replace row + newer ok row → healthy.
        g3/g4 flip 'rn = 1' to 'rn <= 2': the respective fake's rn-shape assert fires.
        """
        row_old = _tf("VRN001", "FL", "replace", "true",  "2026-10-20")
        row_new = _tf("VRN001", "FL", "ok",      "false", "2026-10-22")
        fi   = _fi_tire_via_stub("VRN001", "VIDRN001", [row_old, row_new], monkeypatch)
        snap = _snapshot_tire_via_windowed([row_old, row_new])
        assert fi   == "healthy", f"FI: {fi}"
        assert snap == "healthy", f"snap: {snap}"
        assert fi == snap
