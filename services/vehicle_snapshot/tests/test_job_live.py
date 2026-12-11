"""Live read-only check of services/vehicle_snapshot/job.py against staging (task 4.1).

Skipped unless LIVE_TESTS=1. Never in CI. Runs the job's real readers against staging
Athena (us-east-1) and DynamoDB (us-west-2) as whoever runs it, so the SQL, the column
names and types, the FI-queue pairing and the DMS/CMS service filters meet real data, which
no stub can do (lane S notes F-S1..F-S11 were all invisible to the stubbed suite).

Run:  cd services && LIVE_TESTS=1 ../.venv/bin/python -m pytest vehicle_snapshot/tests/test_job_live.py -s -q

Read-only by construction: a botocore ``before-call`` guard on every client admits only
Athena Start/GetQueryExecution/GetQueryResults/StopQueryExecution (Start only for SQL
beginning SELECT or WITH after comments are stripped), Glue Get*, DynamoDB Query/Scan, and
STS GetCallerIdentity. Anything else raises before the request is sent.

Until task 7.1 writes startingFacts, no car has them, so the job's own ``cv`` CTE is empty.
The check swaps in a stand-in ``cv``: managed VINs from ``cms_ingest.vin_cms_fleet``
(tier = 'managed') with ``starting_facts`` built from ``dimensions.vins.in_service_date``.

Known gap: the operator holds no Lake Formation grant on the fleet-health snapshot tables, so
the PM and fault reads (both read ADP's daily copies) are expected to fail here; the deployed
role's first run (7.4) covers them.
"""
from __future__ import annotations

import datetime as dt
import os
import re
from collections import Counter
from typing import Any

import pytest

from services.vehicle_snapshot import job

_LIVE = os.environ.get("LIVE_TESTS") == "1"
pytestmark = pytest.mark.skipif(not _LIVE, reason="LIVE_TESTS=1 required")

_STAGE = "staging"
_WORKGROUP = os.environ.get("LIVE_ATHENA_WORKGROUP", "cvx-staging-analytics")
# cvx-staging-analytics enforces its own result location; this value is ignored.
_RESULTS_S3 = "s3://unused-workgroup-enforces-its-location/"
_CMS_REGION = "us-west-2"

_ALLOWED = {
    "athena": {"StartQueryExecution", "GetQueryExecution", "GetQueryResults",
               "StopQueryExecution"},
    "dynamodb": {"Query", "Scan"},
    "sts": {"GetCallerIdentity"},
}
_COMMENT_RE = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)


def _guard(params: Any, model: Any, **_kw: Any) -> None:
    service, op = model.service_model.service_name, model.name
    if service == "glue" and op.startswith("Get"):
        return
    if op not in _ALLOWED.get(service, set()):
        raise AssertionError(f"read-only guard: blocked {service}.{op}")
    if service == "athena" and op == "StartQueryExecution":
        sql = _COMMENT_RE.sub("", params.get("QueryString", "")).lstrip().upper()
        if not (sql.startswith("SELECT") or sql.startswith("WITH")):
            raise AssertionError(f"read-only guard: blocked SQL {sql[:40]!r}")


def _guarded(client: Any) -> Any:
    # before-parameter-build sees the API parameters (QueryString), before serialisation.
    client.meta.events.register("before-parameter-build.*.*", _guard)
    return client


def _stand_in_cte(stage: str) -> str:
    assert stage == _STAGE
    return (
        "WITH cv AS ("
        "SELECT vcf.vin, "
        "'{\"inServiceDate\":\"' || CAST(d.in_service_date AS VARCHAR) || '\"}' AS starting_facts "
        f"FROM adp_{stage}_cms_ingest.vin_cms_fleet vcf "
        f"JOIN adp_{stage}_dimensions.vins d ON d.vin = vcf.vin "
        "WHERE vcf.tier = 'managed')"
    )


_DATA_THROUGH = (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=1)).isoformat()
_NOW = dt.datetime.now(dt.timezone.utc)


@pytest.fixture(scope="module")
def clients():
    import boto3
    ddb = boto3.resource("dynamodb", region_name=_CMS_REGION)
    _guarded(ddb.meta.client)
    return {
        "athena": _guarded(boto3.client("athena", region_name="us-east-1")),
        "ddb": ddb,
    }


@pytest.fixture(scope="module")
def batch(clients):
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(job, "_managed_cte", _stand_in_cte)
        raw, failed = job._run_adp_batch(
            _STAGE, _DATA_THROUGH, athena=clients["athena"], workgroup=_WORKGROUP,
            results_s3=_RESULTS_S3, deadline=420.0,
        )
    print(f"\n[batch] dataThrough={_DATA_THROUGH} failed={sorted(k for k, v in failed.items() if v)}")
    return raw, failed


def _vins(rows: list[dict]) -> int:
    return len({r["vin"] for r in rows if r.get("vin")})


@pytest.mark.parametrize("key", ["daily_usage", "energy_usage", "tire_health",
                                 "service_records"])
def test_adp_read_succeeds_for_most_managed_cars(batch, key):
    raw, failed = batch
    assert not failed.get(key), f"{key}: failed read"
    rows = raw[key]
    print(f"\n[{key}] rows={len(rows)} vins={_vins(rows)} sample={rows[0] if rows else None}")
    assert _vins(rows) >= 1_000, f"{key}: only {_vins(rows)} VINs"


def test_typed_values_are_in_range(batch):
    """After the job's range checks (run() applies them), every reading is in range."""
    import copy
    raw = copy.deepcopy(batch[0])
    rejected = job._apply_range_checks(raw)
    print(f"\n[range checks] rejected={rejected}")
    miles = [r["total_miles"] for r in raw["daily_usage"]]
    assert all(isinstance(m, float) and m >= 0 for m in miles)
    for r in raw["energy_usage"]:
        for col in ("state_of_health_pct", "end_soc_pct"):
            v = r[col]
            assert v is None or (isinstance(v, float) and 0 <= v <= 100), (col, r)
    treads = [r["tread_depth_mm"] for r in raw["tire_health"] if r["tread_depth_mm"] is not None]
    assert treads and all(0 <= t <= 15 for t in treads)
    assert {r["tire_position"] for r in raw["tire_health"]} <= {"FL", "FR", "RL", "RR"}
    # FG24 W6: new per-record shape — per_vin_count > 0 (not old 'count' key)
    assert all(
        isinstance(r.get("per_vin_count"), int) and r["per_vin_count"] > 0
        for r in raw["service_records"]
    ), (
        "service_records rows must have per_vin_count > 0 (int); "
        f"sample={raw['service_records'][:1] if raw['service_records'] else []}"
    )
    # Multiple rows per VIN are allowed (up to 10 per the windowed SQL)
    for key in ("daily_usage", "energy_usage"):
        assert len(raw[key]) == _vins(raw[key]), f"{key}: more than one row per VIN"
    # service_records: at most 10 rows per VIN
    from collections import Counter as _Counter
    vin_counts = _Counter(r["vin"] for r in raw["service_records"] if r.get("vin"))
    assert all(cnt <= 10 for cnt in vin_counts.values()), (
        f"service_records must have at most 10 rows per VIN; got {dict(vin_counts)}"
    )
    # Every row must have the contracted per-record columns
    for r in raw["service_records"]:
        assert "service_id" in r, f"service_id missing from row {r}"
        assert "service_date" in r, f"service_date missing from row {r}"
        assert "service_type" in r, f"service_type missing from row {r}"


def _live_query(clients, sql: str, params: list[str]) -> list[dict]:
    """One read-only Athena query through the job's own start/wait/fetch helpers."""
    eid = job._athena_start(sql, athena=clients["athena"], workgroup=_WORKGROUP,
                            results_s3=_RESULTS_S3, execution_parameters=params)
    job._athena_wait(eid, athena=clients["athena"], deadline=300.0)
    return job._athena_fetch(eid, athena=clients["athena"])


def test_service_records_count_and_rows_match_independent_queries(batch, clients):
    """Review cycle 2 W6: per_vin_count and the 10 kept rows, checked against Athena.

    For the VIN with the most records, an independent COUNT(*) (same data-through
    bound, no window function) must equal per_vin_count, every row of that VIN must
    carry the same count, and its rows must be the 10 newest by (service_date,
    service_id) from an independent ORDER BY ... LIMIT 10. Guards the S-a (COUNT
    partitioned by another column) and S-e (bound flipped) class on live data.
    """
    raw, failed = batch
    assert not failed.get("service_records")
    rows = raw["service_records"]
    by_vin: dict[str, list[dict]] = {}
    for r in rows:
        by_vin.setdefault(r["vin"], []).append(r)
    vin = max(by_vin, key=lambda v: (by_vin[v][0]["per_vin_count"], v))
    mine = by_vin[vin]
    counts = {r["per_vin_count"] for r in mine}
    assert len(counts) == 1, f"{vin}: rows carry different counts {counts}"
    table = f"adp_{_STAGE}_service_records.service_records"
    indep = _live_query(
        clients,
        f"SELECT CAST(COUNT(*) AS VARCHAR) AS n FROM {table}"
        " WHERE vin = ? AND CAST(service_date AS DATE) <= CAST(? AS DATE)",
        [f"'{vin}'", f"'{_DATA_THROUGH}'"],
    )
    n = int(indep[0]["n"])
    print(f"\n[service_records] vin={vin} per_vin_count={counts} independent={n} kept={len(mine)}")
    assert counts == {n}
    assert len(mine) == min(10, n)
    newest = _live_query(
        clients,
        f"SELECT service_id FROM {table}"
        " WHERE vin = ? AND CAST(service_date AS DATE) <= CAST(? AS DATE)"
        " ORDER BY service_date DESC, service_id DESC LIMIT 10",
        [f"'{vin}'", f"'{_DATA_THROUGH}'"],
    )
    # The outer SELECT has no ORDER BY (derive sorts), so compare the kept rows as a set.
    assert {r["service_id"] for r in mine} == {r["service_id"] for r in newest}
    assert len(newest) == len(mine)
    assert all(str(r["service_date"])[:10] <= _DATA_THROUGH for r in rows)


def test_service_records_parts_are_parsed_lists(batch):
    """Review cycle 2 W6: parts_used (Athena ARRAY text) arrives as list[str]."""
    raw, failed = batch
    assert not failed.get("service_records")
    with_parts = [r["parts_used"] for r in raw["service_records"] if r.get("parts_used")]
    print(f"\n[service_records] rows with parts={len(with_parts)} sample={with_parts[:2]}")
    assert with_parts, "no service_records row carries parts_used"
    assert all(isinstance(p, list) and p and all(isinstance(x, str) and x for x in p)
               for p in with_parts)
    codes = [r["dtc_codes"] for r in raw["service_records"] if r.get("dtc_codes")]
    assert all(isinstance(c, list) and all(isinstance(x, str) and x for x in c)
               for c in codes)


@pytest.mark.parametrize("key", ["pm_status", "faults"])
def test_daily_copy_read_fails_closed_for_the_operator(batch, key):
    """PM and faults read ADP's daily copies, which the operator holds no grant on.

    A failed read must be None (never []). If the operator can read it, the rows must
    carry the copy's shape: one row per (vin, code) for faults, status open/cleared.
    """
    raw, failed = batch
    if not failed.get(key):
        rows = raw[key]
        print(f"\n[{key}] read succeeded: rows={len(rows)} sample={rows[0] if rows else None}")
        if key == "faults":
            assert {r["status"] for r in rows} <= {"open", "cleared"}
            assert len(rows) == len({(r["vin"], r["code"]) for r in rows})
        return
    assert raw[key] is None


def test_fi_queue_items_read_and_pair(clients):
    vehicles = clients["ddb"].Table(f"cms-{_STAGE}-storage-vehicles")
    fleets: set = set()
    kw: dict = {"ProjectionExpression": "fleetId"}
    while True:
        page = vehicles.scan(**kw)
        fleets.update(i["fleetId"] for i in page["Items"] if i.get("fleetId"))
        if "LastEvaluatedKey" not in page:
            break
        kw["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    items = job.read_fi_queue_items(
        sorted(fleets),
        findings_table=clients["ddb"].Table(f"vsa-{_STAGE}-avx-findings"),
        actions_table=clients["ddb"].Table(f"vsa-{_STAGE}-avx-actions"),
        now=_NOW,
    )
    assert items is not None, "FI queue read failed"
    by_status = Counter((i["action_kind"], i["status"]) for i in items)
    print(f"\n[fi_queue] fleets={len(fleets)} booking items={len(items)} "
          f"vins={_vins(items)} by (kind, status)={dict(by_status)}")
    assert all(i["vin"] and i["status"] for i in items)


def test_dms_and_cms_service_readers(clients):
    dms = job.read_dms_repair_orders(dms_table=clients["ddb"].Table(f"dms-{_STAGE}-repair-orders"))
    cms = job.read_cms_service_history(
        svc_table=clients["ddb"].Table(f"cms-{_STAGE}-storage-service-history"))
    assert dms is not None and cms is not None
    print(f"\n[dms] completed ROs={len(dms)} statuses={dict(Counter(r.get('status') for r in dms))}")
    print(f"[cms] completed service rows={len(cms)} sample={cms[0] if cms else None}")
    assert dms and all(r.get("closed_at") for r in dms)
    assert {r.get("status") for r in dms} <= {"Ready", "Delivered", "Invoiced"}
    assert all(str(r.get("status")).upper() == "COMPLETED" for r in cms)


def test_items_built_from_live_rows(batch):
    """Build items for three real managed VINs from the live rows (no write)."""
    raw, _ = batch
    vins = sorted({r["vin"] for r in raw["energy_usage"]} & {r["vin"] for r in raw["daily_usage"]}
                  & {r["vin"] for r in raw["tire_health"]})[:3]
    assert len(vins) == 3
    data = {k: job._group_by_vin(raw[k], "vin")
            for k in ("daily_usage", "energy_usage", "tire_health", "service_records")}
    data.update(pm_status={}, faults={}, avx_actions={}, dms_ros={}, cms_svc_history={})
    for vin in vins:
        car = {"vehicleId": f"LIVE-{vin}", "vin": vin, "fleetId": "x",
               "dataSource": "vehicle-telemetry",
               "startingFacts": {"inServiceDate": "2023-01-01", "startOdometerMi": 12}}
        # PM and faults aren't readable by the operator: mark them failed so the printout
        # shows null, not a 0 that looks like live evidence (F17 review S2).
        item = job._build_snapshot_item(car, _DATA_THROUGH, data,
                                        {"faults": True, "pm_status": True},
                                        run_date=_NOW.date().isoformat(), computed_at="x")
        print(f"\n[item {vin}] odometer={item['odometer']} health={item['batteryHealth']} "
              f"charge={item['batteryCharge']} tires={sorted(item['tires']['positions'])} "
              f"tiresAsOf={item['tires']['asOf']} faults={item['faults']} service={item['service']}")
        assert isinstance(item["odometer"]["value"], float) and item["odometer"]["value"] > 12
        assert item["odometer"]["asOf"] <= _DATA_THROUGH
        assert isinstance(item["batteryHealth"]["value"], float)
        assert set(item["tires"]["positions"]) == {"FL", "FR", "RL", "RR"}
        assert item["faults"]["open"] is None


def test_tire_rows_are_inside_fi_s_window(batch):
    """F17: every tire row is within FI's 90-day window (dataThrough - 89 ..
    dataThrough) and there is one row per (vin, position)."""
    raw, _ = batch
    rows = raw["tire_health"]
    low = (dt.date.fromisoformat(_DATA_THROUGH)
           - dt.timedelta(days=job.TIRE_WINDOW_DAYS - 1)).isoformat()
    dates = [str(r["event_date"])[:10] for r in rows]
    print(f"\n[tire window] rows={len(rows)} min={min(dates)} max={max(dates)} low={low}")
    assert all(low <= d <= _DATA_THROUGH for d in dates)
    assert len(rows) == len({(r["vin"], r["tire_position"]) for r in rows})
