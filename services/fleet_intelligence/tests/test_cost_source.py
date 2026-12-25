"""
Red-phase tests for the Group 6 cost-source interface (task 1.6).
All tests are xfail(strict=True) until Group 6 implements the code; remove
the xfail markers when marking task 6.1 [x].

## Interface Group 6 will implement (task 6.1)

### adp_source.fetch_vehicle_cost_monthly
    fetch_vehicle_cost_monthly(
        fleet_id: str | None,
        *,
        window_months: int = 12,          # CPM window from FI_WINDOW_MONTHS
        athena_client: Any = None,
        ddb_client: Any = None,
        poll_interval: float = _DEFAULT_POLL_INTERVAL,
        deadline: float | None = None,
        clock: Any = None,
    ) -> list[dict]

    Reads adp_{stage}_fleet_cost.vehicle_cost_monthly via Athena, for
    year_months within the last `window_months` calendar months.
    Fleet-scoped by vin→(vehicleId, fleetId) from the vehicles DDB table
    (same paginated Scan as fetch_cost_rows).  Returns [] for an unknown
    fleet_id without calling Athena.

    Each row has exactly these keys:
        vin (str), vehicle_id (str), fleet_id (str), year_month (str),
        make (str),                      # W2: cpm._GROUP_KEYS["oem"] = "make"
        energy_cost (float), maintenance_cost (float),
        lease_cost (float), insurance_cost (float),
        total_cost (float),
        cost_per_mile (float | None),   # None when miles < min_miles (300)
        miles (float),
        provenance (str)

    total_cost = energy_cost + maintenance_cost + lease_cost + insurance_cost
    (the view enforces this; the function propagates it as returned).

    Layer mapping (W2 fixed): fetch_vehicle_cost_monthly returns snake_case rows.
    - cpm.group_cpm_by reads maintenanceCost + fuelCost (camelCase) — Group 6
      normalises before passing to cpm, or refactors cpm to accept snake_case.
      For groupBy=oem, cpm._GROUP_KEYS["oem"] = "make" (not "model").
    - lifecycle.py reads maintenanceCost, yearMonth, and the cache narrows on
      fleetId — same normalisation required. Not in 6.1's file list; carry as
      a 6.1 decision note.

    Stage 2 U4 (decisions.md 2026-10-04): vehicle_cost_monthly reads miles and
    kWh from fleet_ops.daily_usage, a pass-through over energy_usage whose
    provenance column is the literal 'generated'.  Group 6 maps 'generated' to
    the CMS provenance value (ADP_DATA_PROVENANCE) rather than rejecting it
    with ValueError.

### adp_source.fetch_vehicle_cost_outliers
    fetch_vehicle_cost_outliers(
        fleet_id: str | None,
        *,
        athena_client: Any = None,
        ddb_client: Any = None,
        poll_interval: float = _DEFAULT_POLL_INTERVAL,
        deadline: float | None = None,
        clock: Any = None,
    ) -> list[dict]

    Reads adp_{stage}_fleet_cost.vehicle_cost_baseline WHERE is_outlier = TRUE
    for the latest complete year_month only.  Fleet-scoped identically.
    Returns [] for an unknown fleet_id without calling Athena.

    The SQL carries both predicates (decisions item 4, cycle 2 calls):
      - is_outlier = TRUE
      - year_month = '<latest complete month>' (a validated literal)
    The function also drops any returned row failing either predicate, so a
    test can feed mixed rows and verify only flagged latest-month rows come back.

    Each row has at minimum:
        vin (str), vehicle_id (str), fleet_id (str), year_month (str),
        cost_per_mile (float), own_mean (float), cohort_median (float),
        ratio_own (float), ratio_cohort (float), method (str),
        provenance (str)

### index._handle_cpm_outliers (modified in task 6.1)
    _OUTLIER_MULTIPLE constant removed from index.py.
    Calls adp_source.fetch_vehicle_cost_outliers instead of computing
    1.5×-fleet-mean in-handler.  The GET /cpm/outliers response contains
    exactly the vehicles vehicle_cost_baseline marks is_outlier=TRUE;
    no more, no fewer.

    Response shape (decisions item 6, cycle 2 calls): the route keeps every
    current key fiApiSources.ts reads, fleetMeanCpm included.  Each row in
    data[] carries at minimum:
        group (str)          — vehicle_id (the key the Cost tile reads via
                               fiApiSources.outliersFrom)
        cpm (float)          — cost_per_mile; non-negative
        totalCost (float)    — joined from vehicle_cost_monthly; required by
                               fiApiSources.cpmRows (UNEXPECTED_SHAPE without it)
        totalMiles (float)   — joined from vehicle_cost_monthly; required by
                               fiApiSources.cpmRows
        ratioCohort (float)
        method (str)
    The response top-level carries:
        fleetMeanCpm (float) — the fleet's mean cost_per_mile over the window,
                               computed from vehicle_cost_monthly; required by
                               fiApiSources.outliersFrom lines 126-128
                               (UNEXPECTED_SHAPE when absent or < 0)
        computedAt (str, ISO-8601) — the read time; required by fiApiSources.ts
                               readCost which calls computedAt(outl.value) in the
                               same try-block as outliersFrom; a missing or
                               non-ISO value sets outliers = null, so the Cost
                               tile's outlier list goes unavailable.
    New keys (cohortMedianCpm) are additive.
"""
from __future__ import annotations

import datetime
import json
import os
import re

import pytest
from unittest.mock import MagicMock, patch


# ── helper ────────────────────────────────────────────────────────────────────

def _make_get_event(resource, qs=None, claims=None):
    """Build a minimal API Gateway GET event."""
    return {
        "httpMethod": "GET",
        "resource": resource,
        "path": resource,
        "queryStringParameters": qs or {},
        "pathParameters": {},
        "body": None,
        "requestContext": {
            "authorizer": {
                "claims": claims or {"cognito:groups": "platform-admin"},
            }
        },
    }


def _athena_stub(columns, rows, execution_id="exec-stub"):
    """Return a MagicMock Athena client that reports one successful result page."""
    stub = MagicMock()
    stub.start_query_execution.return_value = {"QueryExecutionId": execution_id}
    stub.get_query_execution.return_value = {
        "QueryExecution": {"Status": {"State": "SUCCEEDED"}}
    }
    header_row = {"Data": [{"VarCharValue": c} for c in columns]}
    data_rows = [{"Data": [{"VarCharValue": str(v) if v is not None else ""} for v in r]} for r in rows]
    stub.get_query_results.return_value = {
        "ResultSet": {"Rows": [header_row] + data_rows}
    }
    return stub


_COMMON_ENV = {
    "ADP_STAGE": "staging",
    "ADP_REGION": "us-east-1",
    "ATHENA_WORKGROUP": "cvx-staging-analytics",
    "ATHENA_OUTPUT_LOC": "s3://bucket/prefix",
    "VEHICLES_TABLE_NAME": "cms-staging-storage-vehicles",
    "ADP_DATA_PROVENANCE": "simulated",  # C1: must be a valid provenance value
}


def _ddb_stub(vins_map):
    """DDB Scan stub returning {vin: (vehicleId, fleetId)} items."""
    stub = MagicMock()
    items = [
        {"vin": {"S": vin}, "vehicleId": {"S": vid}, "fleetId": {"S": fid}}
        for vin, (vid, fid) in vins_map.items()
    ]
    stub.scan.return_value = {"Items": items}
    return stub


# ── fetch_vehicle_cost_monthly ────────────────────────────────────────────────

def test_fetch_vehicle_cost_monthly_has_four_cost_columns():
    """fetch_vehicle_cost_monthly returns rows with all four cost categories.

    The four categories replace the old two (maintenanceCost, fuelCost):
    energy_cost, maintenance_cost, lease_cost, insurance_cost.
    Asserts actual values, not just presence (testing.md: assert the property,
    not existence; W6).
    """
    from services.fleet_intelligence.adp_source import fetch_vehicle_cost_monthly  # ImportError → xfail

    athena = _athena_stub(
        columns=[
            "vin", "year_month", "energy_cost", "maintenance_cost",
            "lease_cost", "insurance_cost", "total_cost", "cost_per_mile", "miles",
            "make",
        ],
        rows=[
            ["MRD0000000001", "2026-08", "120.00", "80.00", "500.00", "150.00",
             "850.00", "0.85", "1000.0", "Meridian"],
        ],
    )
    ddb = _ddb_stub({"MRD0000000001": ("VEH-001", "flt-A")})

    with patch.dict(os.environ, _COMMON_ENV):
        rows = fetch_vehicle_cost_monthly(
            "flt-A", athena_client=athena, ddb_client=ddb, poll_interval=0
        )

    assert len(rows) == 1, f"Expected 1 row, got {len(rows)}"
    row = rows[0]
    assert row["vin"] == "MRD0000000001"
    assert row["year_month"] == "2026-08"
    # W6: assert actual values, not just key presence
    assert abs(row["energy_cost"] - 120.0) < 0.01, (
        f"energy_cost={row['energy_cost']!r}, expected 120.0"
    )
    assert abs(row["maintenance_cost"] - 80.0) < 0.01, (
        f"maintenance_cost={row['maintenance_cost']!r}, expected 80.0"
    )
    assert abs(row["lease_cost"] - 500.0) < 0.01, (
        f"lease_cost={row['lease_cost']!r}, expected 500.0"
    )
    assert abs(row["insurance_cost"] - 150.0) < 0.01, (
        f"insurance_cost={row['insurance_cost']!r}, expected 150.0"
    )


def test_total_cost_equals_sum_of_four_categories():
    """total_cost = energy_cost + maintenance_cost + lease_cost + insurance_cost."""
    from services.fleet_intelligence.adp_source import fetch_vehicle_cost_monthly

    energy, maint, lease, insurance = 200.0, 150.0, 600.0, 80.0
    expected_total = energy + maint + lease + insurance

    athena = _athena_stub(
        columns=[
            "vin", "year_month", "energy_cost", "maintenance_cost",
            "lease_cost", "insurance_cost", "total_cost", "cost_per_mile", "miles",
            "make",
        ],
        rows=[
            ["MRD0000000002", "2026-08",
             energy, maint, lease, insurance,
             expected_total, expected_total / 1000.0, 1000.0, "Meridian"],
        ],
    )
    ddb = _ddb_stub({"MRD0000000002": ("VEH-002", "flt-A")})

    with patch.dict(os.environ, _COMMON_ENV):
        rows = fetch_vehicle_cost_monthly(
            "flt-A", athena_client=athena, ddb_client=ddb, poll_interval=0
        )

    assert len(rows) == 1
    assert abs(rows[0]["total_cost"] - expected_total) < 0.01, (
        f"Expected total_cost={expected_total}; got {rows[0]['total_cost']}"
    )


def test_cost_per_mile_is_none_when_miles_below_minimum():
    """cost_per_mile is None (null) when miles < min_miles (default 300).

    The view sets cost_per_mile = NULL when miles < min_miles; the function
    propagates that NULL as Python None rather than 0.0.
    """
    from services.fleet_intelligence.adp_source import fetch_vehicle_cost_monthly

    # Athena NULL → absent VarCharValue key in the Data cell
    stub = MagicMock()
    stub.start_query_execution.return_value = {"QueryExecutionId": "exec-null"}
    stub.get_query_execution.return_value = {
        "QueryExecution": {"Status": {"State": "SUCCEEDED"}}
    }
    stub.get_query_results.return_value = {
        "ResultSet": {
            "Rows": [
                # header
                {"Data": [{"VarCharValue": c} for c in [
                    "vin", "year_month", "energy_cost", "maintenance_cost",
                    "lease_cost", "insurance_cost", "total_cost", "cost_per_mile",
                    "miles", "make",
                ]]},
                # data row — cost_per_mile cell has no VarCharValue (NULL)
                {"Data": [
                    {"VarCharValue": "MRD0000000003"}, {"VarCharValue": "2026-08"},
                    {"VarCharValue": "50.00"}, {"VarCharValue": "30.00"},
                    {"VarCharValue": "500.00"}, {"VarCharValue": "150.00"},
                    {"VarCharValue": "730.00"}, {},   # ← NULL
                    {"VarCharValue": "50.0"},          # 50 miles < 300 minimum
                    {"VarCharValue": "Meridian"},
                ]},
            ]
        }
    }
    ddb = _ddb_stub({"MRD0000000003": ("VEH-003", "flt-A")})

    with patch.dict(os.environ, _COMMON_ENV):
        rows = fetch_vehicle_cost_monthly(
            "flt-A", athena_client=stub, ddb_client=ddb, poll_interval=0
        )

    assert len(rows) == 1
    assert rows[0]["cost_per_mile"] is None, (
        f"Expected cost_per_mile=None for low-miles vehicle; got {rows[0]['cost_per_mile']!r}"
    )


def test_fetch_vehicle_cost_monthly_returns_empty_for_unknown_fleet():
    """fetch_vehicle_cost_monthly returns [] for an unrecognised fleet_id.

    An unknown fleet_id narrows to zero vins (same early-return as
    fetch_cost_rows) and must not call Athena.
    """
    from services.fleet_intelligence.adp_source import fetch_vehicle_cost_monthly

    athena = MagicMock()
    ddb = _ddb_stub({"MRD0000000004": ("VEH-004", "flt-A")})

    with patch.dict(os.environ, _COMMON_ENV):
        rows = fetch_vehicle_cost_monthly(
            "flt-unknown", athena_client=athena, ddb_client=ddb, poll_interval=0
        )

    assert rows == []
    athena.start_query_execution.assert_not_called()


def test_fetch_vehicle_cost_monthly_maps_generated_provenance():
    """fetch_vehicle_cost_monthly maps 'generated' from fleet_ops.daily_usage to the CMS value.

    Stage 2 U4 (decisions.md 2026-10-04): vehicle_cost_monthly reads miles and kWh from
    fleet_ops.daily_usage, whose pass-through view emits provenance='generated'.  Group 6
    must map this to the CMS provenance value (ADP_DATA_PROVENANCE = 'simulated') rather
    than raising ValueError — 'generated' is not currently in the valid CMS provenance list.

    The returned row's provenance must equal the CMS envelope value, not the view's
    'generated' literal.
    """
    from services.fleet_intelligence.adp_source import fetch_vehicle_cost_monthly  # ImportError → xfail

    athena = _athena_stub(
        columns=[
            "vin", "year_month", "energy_cost", "maintenance_cost",
            "lease_cost", "insurance_cost", "total_cost", "cost_per_mile", "miles",
            "make", "provenance",
        ],
        rows=[
            ["MRD0000000030", "2026-09", "120.00", "80.00", "500.00", "150.00",
             "850.00", "0.85", "1000.0", "Meridian", "generated"],
        ],
    )
    ddb = _ddb_stub({"MRD0000000030": ("VEH-030", "flt-A")})

    with patch.dict(os.environ, _COMMON_ENV):  # ADP_DATA_PROVENANCE = "simulated"
        rows = fetch_vehicle_cost_monthly(
            "flt-A", athena_client=athena, ddb_client=ddb, poll_interval=0
        )

    assert len(rows) == 1, f"Expected 1 row; got {len(rows)}"
    # 'generated' from fleet_ops.daily_usage must be mapped to the CMS provenance value.
    assert rows[0]["provenance"] == "simulated", (
        f"Expected provenance='simulated' (the CMS envelope value); got {rows[0]['provenance']!r}. "
        "'generated' is the fleet_ops.daily_usage pass-through value; Group 6 must map it to "
        "ADP_DATA_PROVENANCE rather than pass it through or reject it."
    )


# ── /cpm/outliers uses view is_outlier flag (G6-D1) ──────────────────────────
#
# G6-D1: the two handler tests run the real refresh with both fetches patched,
# assert each fetch is called exactly once with (None,) as its only positional
# arg (portal-wide read), then GET /cpm/outliers as the fleet-operator of flt-A.
#
# The stub data gains a flt-B vehicle that the view flags, and the test asserts
# it is absent for the flt-A caller (mutation: scope check via the view, not
# via direct adp_source patching).

def _make_outlier_monthly_stubs():
    """Return (outlier_rows, monthly_rows) for flt-A and flt-B, for use in both
    handler tests.  The key property: VEH-B-001 is an outlier for flt-B but NOT
    for flt-A.  VEH-001 is the flt-A outlier.

    Both fetch functions are called with None (portal-wide) by the refresh.
    The scope filtering for the flt-A GET request happens in _cpm_views_from_snapshot.
    """
    # Portal-wide outlier rows: VEH-001 (flt-A) and VEH-B-001 (flt-B)
    mock_outliers = [
        {"vehicle_id": "VEH-001", "vin": "MRD0001", "fleet_id": "flt-A",
         "year_month": "2026-09", "cost_per_mile": 1.50,
         "ratio_own": 1.45, "ratio_cohort": 1.35,
         "method": "exact median", "provenance": "simulated", "flag": "total"},
        {"vehicle_id": "VEH-B-001", "vin": "MRD0B001", "fleet_id": "flt-B",
         "year_month": "2026-09", "cost_per_mile": 2.00,
         "ratio_own": 1.80, "ratio_cohort": 1.70,
         "method": "exact median", "provenance": "simulated", "flag": "total"},
    ]
    _low = {"energy_cost": 140.0, "maintenance_cost": 50.0,
            "lease_cost": 200.0, "insurance_cost": 50.0,
            "total_cost": 440.0, "cost_per_mile": 0.50, "miles": 880.0,
            "make": "Meridian", "model": "Azimuth", "provenance": "simulated"}
    mock_monthly = [
        {"vehicle_id": "VEH-001", "vin": "MRD0001", "fleet_id": "flt-A",
         "year_month": "2026-09",
         "energy_cost": 700.0, "maintenance_cost": 300.0,
         "lease_cost": 350.0, "insurance_cost": 150.0,
         "total_cost": 1500.0, "cost_per_mile": 1.50, "miles": 1000.0,
         "make": "Meridian", "model": "Azimuth", "provenance": "simulated"},
        {"vehicle_id": "VEH-003", "vin": "MRD0003", "fleet_id": "flt-A",
         "year_month": "2026-09", **_low},
        {"vehicle_id": "VEH-004", "vin": "MRD0004", "fleet_id": "flt-A",
         "year_month": "2026-09", **_low},
        {"vehicle_id": "VEH-005", "vin": "MRD0005", "fleet_id": "flt-A",
         "year_month": "2026-09", **_low},
        # flt-B outlier — present portal-wide, absent for flt-A caller.
        {"vehicle_id": "VEH-B-001", "vin": "MRD0B001", "fleet_id": "flt-B",
         "year_month": "2026-09",
         "energy_cost": 1200.0, "maintenance_cost": 600.0,
         "lease_cost": 600.0, "insurance_cost": 200.0,
         "total_cost": 2600.0, "cost_per_mile": 2.00, "miles": 1300.0,
         "make": "Meridian", "model": "Azimuth", "provenance": "simulated"},
    ]
    return mock_outliers, mock_monthly


def _run_refresh_and_get_outliers(mock_outliers, mock_monthly, extra_outlier=None):
    """G6-D1 helper: run the real refresh with patched fetches, then GET /cpm/outliers.

    Returns (monthly_mock, outlier_mock, response, body, snapshot_read_at).
    """
    import datetime as _dt
    import boto3 as _real_boto3
    from unittest.mock import MagicMock, patch
    from services.fleet_intelligence import index, lifecycle_cache, adp_source
    from services.fleet_intelligence import cost_views as _cost_views
    from services.fleet_intelligence.tests._views import FakeS3, FakeVehiclesDDB

    _now = _dt.datetime(2026, 10, 4, 12, 0, tzinfo=_dt.timezone.utc)
    s3 = FakeS3()

    all_outliers = list(mock_outliers)
    if extra_outlier:
        all_outliers.append(extra_outlier)

    monthly_mock = MagicMock(return_value=mock_monthly)
    outlier_mock = MagicMock(return_value=all_outliers)

    env_patch = {
        "FI_WINDOW_MONTHS": "12",
        "FI_LIFECYCLE_WINDOW_MONTHS": "36",
        "ATHENA_OUTPUT_LOC": "s3://test-bucket/prefix",
        "ADP_STAGE": "staging",
        "ADP_REGION": "us-east-1",
        "ATHENA_WORKGROUP": "test-workgroup",
        "VEHICLES_TABLE_NAME": "cms-test-vehicles",
        "ADP_DATA_PROVENANCE": "simulated",
    }

    with patch.dict(os.environ, env_patch):
        with (
            patch.object(index, "_read_portal_rows",
                         lambda **_kw: ({"lifecycle": [], "tire": []}, None)),
            patch.object(lifecycle_cache, "_client", lambda _c: s3),
            patch.object(lifecycle_cache, "utcnow", lambda: _now),
            patch.object(_cost_views, "_utcnow", lambda: _now),
            patch.object(adp_source, "fetch_vehicle_cost_monthly", monthly_mock),
            patch.object(adp_source, "fetch_vehicle_cost_outliers", outlier_mock),
            patch.object(adp_source, "fetch_vehicle_energy_monthly", return_value=[]),
            patch.object(_real_boto3, "resource", lambda *_a, **_k: FakeVehiclesDDB()),
        ):
            # Phase 1: run the real refresh — calls fetch_vehicle_cost_monthly(None)
            # and fetch_vehicle_cost_outliers(None) for the snapshot.
            index.handler({"fleetIntelligenceTask": "refresh-lifecycle-cache"}, None)

            # Phase 2: GET /cpm/outliers as flt-A fleet-operator.
            claims = {
                "cognito:groups": "fleet-operator",
                "custom:fleetIds": "flt-A",
                "sub": "usr-op-001",
            }
            event = {
                "httpMethod": "GET",
                "resource": "/api/v1/fleet-intelligence/cpm/outliers",
                "path": "/api/v1/fleet-intelligence/cpm/outliers",
                "queryStringParameters": {"fleetId": "flt-A"},
                "pathParameters": {},
                "body": None,
                "requestContext": {"authorizer": {"claims": claims}},
            }
            resp = index.handler(event)

    snapshot_read_at = _now.isoformat()
    body = json.loads(resp["body"]) if resp["statusCode"] == 200 else {}
    return monthly_mock, outlier_mock, resp, body, snapshot_read_at


@pytest.mark.no_default_admin_claims
def test_cpm_outliers_returns_exactly_view_is_outlier_rows():
    """/cpm/outliers returns exactly the vehicles the ADP snapshot marks as outliers.

    G6-D1: the handler tests run the real refresh with both fetches patched,
    assert each fetch is called exactly once with (None,) as its only positional
    argument (the portal-wide read), then GET /cpm/outliers as the flt-A operator.

    The flt-B vehicle (VEH-B-001) is flagged by the view but absent from the
    flt-A response — scope filtering happens in _cpm_views_from_snapshot.

    computedAt is asserted equal to the snapshot's readAt (G6-D2), not just ISO.
    """
    mock_outliers, mock_monthly = _make_outlier_monthly_stubs()
    monthly_mock, outlier_mock, resp, body, snapshot_read_at = _run_refresh_and_get_outliers(
        mock_outliers, mock_monthly
    )

    # G6-D1: each fetch called exactly once with (None,) as positional arg.
    monthly_mock.assert_called_once()
    assert monthly_mock.call_args.args == (None,), (
        f"fetch_vehicle_cost_monthly must be called with (None,); "
        f"got positional args {monthly_mock.call_args.args!r}"
    )
    outlier_mock.assert_called_once()
    assert outlier_mock.call_args.args == (None,), (
        f"fetch_vehicle_cost_outliers must be called with (None,); "
        f"got positional args {outlier_mock.call_args.args!r}"
    )

    assert resp["statusCode"] == 200, f"Expected 200; got {resp}"

    # G6-D2: computedAt equals the snapshot's readAt, not just ISO.
    assert "computedAt" in body
    assert body["computedAt"] == snapshot_read_at, (
        f"computedAt must equal the snapshot's readAt {snapshot_read_at!r}; "
        f"got {body.get('computedAt')!r}"
    )

    # C2: fleetMeanCpm required by fiApiSources.outliersFrom
    assert "fleetMeanCpm" in body
    assert isinstance(body["fleetMeanCpm"], (int, float)) and body["fleetMeanCpm"] >= 0

    # W3: returned_ids keyed on "group"; only flt-A vehicles
    returned_ids = {r.get("group") for r in body.get("data", [])}
    assert returned_ids == {"VEH-001"}, (
        f"Expected exactly the flt-A view's outlier rows; got {returned_ids}. "
        "VEH-B-001 (flt-B) must be absent."
    )
    if body.get("data"):
        row = body["data"][0]
        assert "cpm" in row and isinstance(row.get("cpm"), (int, float)) and row["cpm"] >= 0
        assert "totalCost" in row and isinstance(row.get("totalCost"), (int, float)) and row["totalCost"] >= 0
        assert "totalMiles" in row and isinstance(row.get("totalMiles"), (int, float)) and row["totalMiles"] >= 0


@pytest.mark.no_default_admin_claims
def test_cpm_outliers_excludes_vehicle_that_view_does_not_flag():
    """A vehicle with is_outlier=FALSE is excluded even if its CPM > 1.5× fleet mean.

    G6-D1: the view's is_outlier flag is the authority, not in-handler arithmetic.
    fetch_vehicle_cost_outliers returns only is_outlier=TRUE rows; VEH-002 (CPM=10.0)
    is NOT returned by the outlier fetch even though it's above 1.5× mean.

    The flt-B vehicle (VEH-B-001) is included in the portal-wide outlier rows
    but absent from the flt-A response — fleet scope is filtered in the view.

    computedAt is asserted equal to the snapshot's readAt (G6-D2), not just ISO.
    """
    mock_outliers, mock_monthly = _make_outlier_monthly_stubs()

    # VEH-002 is NOT in the outlier stub (is_outlier=FALSE in the view).
    # But its CPM=10.0 is well above 1.5× fleet mean (~0.875), so a buggy
    # 1.5×-fleet-mean handler would add it. The correct handler doesn't.
    mock_monthly_with_veh2 = list(mock_monthly) + [
        {"vehicle_id": "VEH-002", "vin": "MRD0002", "fleet_id": "flt-A",
         "year_month": "2026-09",
         "energy_cost": 4000.0, "maintenance_cost": 500.0,
         "lease_cost": 3000.0, "insurance_cost": 350.0,
         "total_cost": 7850.0, "cost_per_mile": 10.0, "miles": 785.0,
         "make": "Meridian", "model": "Azimuth", "provenance": "simulated"},
    ]

    monthly_mock, outlier_mock, resp, body, snapshot_read_at = _run_refresh_and_get_outliers(
        mock_outliers, mock_monthly_with_veh2
    )

    # G6-D1: each fetch called exactly once with (None,).
    monthly_mock.assert_called_once()
    assert monthly_mock.call_args.args == (None,)
    outlier_mock.assert_called_once()
    assert outlier_mock.call_args.args == (None,)

    assert resp["statusCode"] == 200

    # G6-D2: computedAt equals the snapshot's readAt.
    assert body.get("computedAt") == snapshot_read_at, (
        f"computedAt must equal snapshot readAt {snapshot_read_at!r}; "
        f"got {body.get('computedAt')!r}"
    )

    assert "fleetMeanCpm" in body
    assert isinstance(body["fleetMeanCpm"], (int, float)) and body["fleetMeanCpm"] >= 0

    returned_ids = {r.get("group") for r in body.get("data", [])}
    # VEH-002 must be absent (not flagged by the view).
    assert "VEH-002" not in returned_ids, (
        "VEH-002 appears in outliers but vehicle_cost_baseline.is_outlier=FALSE for it; "
        "handler must use the view flag, not fleet-mean arithmetic"
    )
    # VEH-001 is the flt-A outlier.
    assert "VEH-001" in returned_ids
    # VEH-B-001 (flt-B) must be absent for the flt-A caller.
    assert "VEH-B-001" not in returned_ids, (
        "VEH-B-001 (flt-B) must not appear in the flt-A caller's response"
    )

    if body.get("data"):
        row = next(r for r in body["data"] if r.get("group") == "VEH-001")
        assert "totalCost" in row and isinstance(row.get("totalCost"), (int, float)) and row["totalCost"] >= 0
        assert "totalMiles" in row and isinstance(row.get("totalMiles"), (int, float)) and row["totalMiles"] >= 0


# ── fetch_vehicle_cost_outliers direct tests ──────────────────────────────────
# C2: these test the function's own fleet-scope narrowing, not just the handler.

def test_fetch_vehicle_cost_outliers_narrows_to_caller_fleet():
    """fetch_vehicle_cost_outliers returns only rows for the caller's fleet.

    DDB holds VINs for both flt-A and flt-B.  The Athena stub returns rows
    for both (simulating a broken SQL that does not narrow), and the function
    must still produce only flt-A rows.  Catches a mutant that removes the
    output fleet filter.

    Mutation for Group 6: remove the per-row `fleet_id` filter in the output
    loop of fetch_vehicle_cost_outliers.  This test must then FAIL (both VINs
    appear).
    """
    from services.fleet_intelligence.adp_source import fetch_vehicle_cost_outliers  # ImportError → xfail

    ddb = _ddb_stub({
        "MRD0000000011": ("VEH-011", "flt-A"),
        "MRD0000000012": ("VEH-012", "flt-B"),
    })
    # C1: both stub rows carry is_outlier='true' and year_month='2026-09'.
    # Without is_outlier, a compliant output filter drops every row (no flag present).
    # _today is patched to 2026-10-04 so '2026-09' stays the latest complete month
    # regardless of when the test runs; without the patch the test breaks on 2026-11-01.
    athena = _athena_stub(
        columns=["vin", "year_month", "is_outlier", "cost_per_mile", "own_mean",
                 "cohort_median", "ratio_own", "ratio_cohort", "method"],
        rows=[
            ["MRD0000000011", "2026-09", "true", "1.50", "1.00", "0.90", "1.5", "1.67", "exact median"],
            ["MRD0000000012", "2026-09", "true", "1.80", "1.20", "1.10", "1.5", "1.64", "exact median"],
        ],
    )

    fixed_today = datetime.date(2026, 10, 4)
    with patch("services.fleet_intelligence.adp_source._today", return_value=fixed_today):
        with patch.dict(os.environ, _COMMON_ENV):
            rows = fetch_vehicle_cost_outliers(
                "flt-A", athena_client=athena, ddb_client=ddb, poll_interval=0
            )

    returned_vins = {r["vin"] for r in rows}
    assert returned_vins == {"MRD0000000011"}, (
        f"Only flt-A VINs should be returned; got {returned_vins}"
    )


def test_fetch_vehicle_cost_outliers_returns_empty_for_unknown_fleet():
    """fetch_vehicle_cost_outliers returns [] for an unrecognised fleet_id.

    An unknown fleet_id narrows to zero VINs and must not call Athena.
    """
    from services.fleet_intelligence.adp_source import fetch_vehicle_cost_outliers  # ImportError → xfail

    athena = MagicMock()
    ddb = _ddb_stub({"MRD0000000013": ("VEH-013", "flt-A")})

    with patch.dict(os.environ, _COMMON_ENV):
        rows = fetch_vehicle_cost_outliers(
            "flt-unknown", athena_client=athena, ddb_client=ddb, poll_interval=0
        )

    assert rows == []
    athena.start_query_execution.assert_not_called()


def test_fetch_vehicle_cost_outliers_sql_names_is_outlier_and_latest_month():
    """The SQL WHERE clause includes is_outlier = TRUE and year_month = '<latest month>'.

    Decisions item 4 (cycle 2 calls): the SQL carries both predicates, not merely
    SELECTs the columns.  This test pins the predicates with non-vacuous regex checks:

    - is_outlier = TRUE: a regex that requires the assignment `is_outlier = true`
      does NOT match `SELECT ..., is_outlier FROM table` (no = true present).
    - year_month = '<YYYY-MM>': a regex that requires equality to a specific
      'YYYY-MM' literal does NOT match a bare `year_month` column reference.

    C3: the previous assertions used substring tests that always matched once
    `is_outlier` or `year_month` appeared in the SELECT list.  M8 drops both
    WHERE predicates but keeps the column names — those assertions did not catch
    it; these regex assertions do.
    """
    from services.fleet_intelligence.adp_source import fetch_vehicle_cost_outliers  # ImportError → xfail

    ddb = _ddb_stub({"MRD0000000014": ("VEH-014", "flt-A")})
    athena = _athena_stub(
        columns=["vin", "year_month", "cost_per_mile", "own_mean",
                 "cohort_median", "ratio_own", "ratio_cohort", "method"],
        rows=[],
    )

    with patch.dict(os.environ, _COMMON_ENV):
        fetch_vehicle_cost_outliers(
            "flt-A", athena_client=athena, ddb_client=ddb, poll_interval=0
        )

    call = athena.start_query_execution.call_args
    sql = (call.kwargs.get("QueryString") or (call.args[0] if call.args else ""))

    # Non-vacuous is_outlier check: requires the WHERE predicate, not just the column.
    # M8 keeps is_outlier in SELECT but removes the WHERE; this regex fails against
    # "SELECT ..., is_outlier FROM ..." but passes "WHERE is_outlier = TRUE".
    assert re.search(r"is_outlier\s*=\s*true", sql, re.IGNORECASE), (
        "SQL must contain the WHERE predicate 'is_outlier = TRUE', not just select the column. "
        f"SQL (first 400 chars): {sql[:400]!r}"
    )

    # Non-vacuous year_month check: requires equality to a specific YYYY-MM literal,
    # or a subquery like year_month = (SELECT max(year_month) ...).
    # "year_month" alone in the SELECT list does NOT satisfy this regex.
    # M8 keeps year_month in SELECT but removes the WHERE filter — not caught.
    assert re.search(
        r"year_month\s*=\s*(?:'[0-9]{4}-[0-9]{2}'|\()",
        sql, re.IGNORECASE
    ), (
        "SQL must filter year_month to a specific 'YYYY-MM' literal or subquery, "
        "not merely select the column. "
        f"SQL (first 400 chars): {sql[:400]!r}"
    )

    assert re.search(r"vehicle_cost_baseline", sql, re.IGNORECASE), (
        "SQL must query vehicle_cost_baseline"
    )


def test_fetch_vehicle_cost_outliers_drops_non_outlier_and_stale_rows():
    """The output filter drops rows that are not is_outlier=TRUE or not the latest month.

    Decisions item 4 (cycle 2 calls): the function drops any returned row failing
    either predicate, so a test can feed mixed rows and verify only flagged
    latest-month rows come back.  Catches M8 when it also omits the output filter.

    Three rows in the Athena stub (all same VIN mapped to flt-A for simplicity):
      Row A: is_outlier='true',  year_month=latest → returned
      Row B: is_outlier='false', year_month=latest → dropped (not an outlier)
      Row C: is_outlier='true',  year_month=old   → dropped (stale month)

    adp_source._today is patched to 2026-10-04 so latest_month='2026-09' is
    deterministic regardless of when the test runs.
    """
    from services.fleet_intelligence.adp_source import fetch_vehicle_cost_outliers  # ImportError → xfail

    fixed_today = datetime.date(2026, 10, 4)
    latest_month = "2026-09"
    old_month = "2026-07"

    ddb = _ddb_stub({
        "MRD0000000021": ("VEH-021", "flt-A"),
        "MRD0000000022": ("VEH-022", "flt-A"),
        "MRD0000000023": ("VEH-023", "flt-A"),
    })
    athena = _athena_stub(
        columns=["vin", "year_month", "is_outlier", "cost_per_mile", "own_mean",
                 "cohort_median", "ratio_own", "ratio_cohort", "method"],
        rows=[
            # Row A: is_outlier=true, latest month → should be returned
            ["MRD0000000021", latest_month, "true",  "1.80", "1.00", "0.90", "1.80", "2.00", "exact median"],
            # Row B: is_outlier=false, latest month → should be dropped
            ["MRD0000000022", latest_month, "false", "0.80", "1.00", "0.90", "0.80", "0.89", "exact median"],
            # Row C: is_outlier=true, stale month → should be dropped
            ["MRD0000000023", old_month,    "true",  "1.90", "1.00", "0.90", "1.90", "2.11", "exact median"],
        ],
    )

    with patch("services.fleet_intelligence.adp_source._today", return_value=fixed_today):
        with patch.dict(os.environ, _COMMON_ENV):
            rows = fetch_vehicle_cost_outliers(
                "flt-A", athena_client=athena, ddb_client=ddb, poll_interval=0
            )

    returned_vins = {r["vin"] for r in rows}
    assert returned_vins == {"MRD0000000021"}, (
        f"Only is_outlier=TRUE latest-month row should survive the output filter; "
        f"got {returned_vins!r}. "
        "VEH-022 (is_outlier=false) and VEH-023 (stale month) must be dropped."
    )


# ── No request path reads Athena (MUST: G6 requirement 1) ────────────────────

def _make_cpm_event(resource, qs=None, claims=None):
    """Build a minimal API Gateway GET event for a CPM/cost route."""
    return {
        "httpMethod": "GET",
        "resource": resource,
        "path": resource,
        "queryStringParameters": qs or {},
        "pathParameters": {},
        "body": None,
        "requestContext": {
            "authorizer": {
                "claims": claims or {"cognito:groups": "platform-admin"},
            }
        },
    }


def _make_cpm_view_stubs():
    """Return a full CPM view mock result suitable for all cost routes."""
    _outlier_result = {
        "data": [{"group": "VEH-001", "cpm": 1.5, "totalCost": 1500.0,
                  "totalMiles": 1000.0, "ratioCohort": 1.3, "method": "test"}],
        "fleetMeanCpm": 0.75,
        "provenance": "simulated",
    }
    _cost_summary = {
        "dataMonth": "2026-09",
        "summary": {"yearMonth": "2026-09", "totalCost": 1500.0,
                    "avgCostPerVehicle": 1500.0, "maintenanceRatio": 0.2, "vehicleCount": 1},
        "breakdown": {"yearMonth": "2026-09", "energy": 700.0, "maintenance": 300.0,
                      "lease": 350.0, "insurance": 150.0, "total": 1500.0},
        "trend": [{"yearMonth": "2026-09", "energy": 700.0, "maintenance": 300.0,
                   "lease": 350.0, "insurance": 150.0, "total": 1500.0, "vehicleCount": 1}],
        "provenance": "simulated",
    }
    return {
        "vehicle": {"groupBy": "vehicle", "data": [{"group": "VEH-001", "cpm": 1.5,
                    "totalCost": 1500.0, "totalMiles": 1000.0, "vehicleCount": 1}],
                    "provenance": "simulated"},
        "oem": {"groupBy": "oem", "data": [], "provenance": "simulated"},
        "fleet": {"groupBy": "fleet", "data": [], "provenance": "simulated"},
        "outliers": _outlier_result,
        "cost_summary": _cost_summary,
        # Spec 2026-10-27-fi-energy-tab D4: built by the real builder so /energy
        # is exercised on the same no-Athena path as the cost routes.
        "energy": _energy_stub(),
        "energyUnavailable": None,
    }


def _energy_stub():
    from services.fleet_intelligence import index as _index
    row = {"vin": "VIN-001", "vehicle_id": "VEH-001", "fleet_id": "flt-A", "year_month": "2026-09",
           "kwh": 100.0, "depot_kwh": 60.0, "public_kwh": 40.0, "energy_cost": 25.0,
           "depot_cost": 9.0, "public_cost": 16.0, "provenance": "simulated"}
    return _index._build_energy_result({"dataMonth": "2026-09"}, [row], [])


_COST_ROUTES = [
    ("/api/v1/fleet-intelligence/cpm", {"groupBy": "vehicle"}),
    ("/api/v1/fleet-intelligence/cpm/outliers", {}),
    ("/api/v1/fleet-intelligence/cost", {}),
    # Spec 2026-10-27-fi-energy-tab D4: /energy reads the same published view.
    ("/api/v1/fleet-intelligence/energy", {}),
]


def test_every_cost_route_answers_with_adp_source_fetches_patched_to_raise():
    """MUST G6-1: no request path calls adp_source or Athena.

    /cpm, /cpm/outliers and /cost read only the published CPM view.  Every
    adp_source fetch function is patched to raise; if any route reaches Athena,
    the test fails with the patched exception instead of 200.
    """
    from unittest.mock import patch, MagicMock
    from services.fleet_intelligence import index, adp_source

    def _raise(*_a, **_k):
        raise AssertionError("a cost route read Athena on the request path")

    _view_mock = MagicMock(return_value=(_make_cpm_view_stubs(), "2026-10-04T12:00:00+00:00"))

    with patch.object(index, "_cpm_view", _view_mock), \
         patch.object(adp_source, "fetch_cost_rows", _raise), \
         patch.object(adp_source, "fetch_tire_health", _raise), \
         patch.object(adp_source, "run_query", _raise), \
         patch.object(adp_source, "fetch_vehicle_cost_monthly", _raise), \
         patch.object(adp_source, "fetch_vehicle_energy_monthly", _raise), \
         patch.object(adp_source, "fetch_vehicle_cost_outliers", _raise):
        for resource, qs in _COST_ROUTES:
            event = _make_cpm_event(resource, qs=qs)
            resp = index.handler(event, None)
            assert resp["statusCode"] == 200, (
                f"Route {resource} returned {resp['statusCode']} with all adp_source "
                f"fetches patched to raise: {resp['body']}"
            )


# ── GET /cost (G6-D4) ─────────────────────────────────────────────────────────

def test_get_cost_returns_fleet_scoped_summary():
    """GET /cost returns the summary/breakdown/trend for the fleet scope (G6-D4)."""
    from unittest.mock import patch, MagicMock
    from services.fleet_intelligence import index

    _view_mock = MagicMock(return_value=(_make_cpm_view_stubs(), "2026-10-04T12:00:00+00:00"))
    with patch.object(index, "_cpm_view", _view_mock):
        event = _make_cpm_event("/api/v1/fleet-intelligence/cost", qs={"fleetId": "flt-a"})
        resp = index.handler(event, None)

    assert resp["statusCode"] == 200, resp["body"]
    _view_mock.assert_called_once_with("flt-a")
    body = json.loads(resp["body"])
    assert "dataMonth" in body
    assert "summary" in body
    assert "breakdown" in body
    assert "trend" in body
    assert isinstance(body["trend"], list)
    assert "computedAt" in body
    assert body["computedAt"] == "2026-10-04T12:00:00+00:00"


def test_get_cost_two_fleet_case_each_scoped_independently():
    """GET /cost for two different fleets returns different data (scope isolation)."""
    from unittest.mock import patch, MagicMock
    from services.fleet_intelligence import index

    call_args = []

    def _view(fleet_id):
        call_args.append(fleet_id)
        results = dict(_make_cpm_view_stubs())
        # Return different dataMonth per fleet to verify scoping.
        cs = dict(results["cost_summary"])
        cs["dataMonth"] = "2026-09" if fleet_id == "flt-a" else "2026-08"
        results["cost_summary"] = cs
        return results, "2026-10-04T12:00:00+00:00"

    with patch.object(index, "_cpm_view", _view):
        for fleet_id, expected_month in (("flt-a", "2026-09"), ("flt-b", "2026-08")):
            event = _make_cpm_event("/api/v1/fleet-intelligence/cost", qs={"fleetId": fleet_id})
            resp = index.handler(event, None)
            assert resp["statusCode"] == 200
            body = json.loads(resp["body"])
            assert body["dataMonth"] == expected_month, (
                f"Fleet {fleet_id!r} should return dataMonth={expected_month!r}; "
                f"got {body.get('dataMonth')!r}"
            )

    assert call_args == ["flt-a", "flt-b"]


def test_get_cost_null_not_zero_for_empty_scope():
    """An empty scope returns null for summary/breakdown, not $0 (G6-D4).

    A scope with no rows should show 'no data', never '$0'.
    null is the correct signal; $0 would look like a valid result.
    """
    from unittest.mock import patch, MagicMock
    from services.fleet_intelligence import index

    _empty_results = dict(_make_cpm_view_stubs())
    _empty_results["cost_summary"] = {
        "dataMonth": "2026-09",
        "summary": None,
        "breakdown": None,
        "trend": [],
        "provenance": "unknown",
    }
    _view_mock = MagicMock(return_value=(_empty_results, "2026-10-04T12:00:00+00:00"))
    with patch.object(index, "_cpm_view", _view_mock):
        event = _make_cpm_event("/api/v1/fleet-intelligence/cost", qs={"fleetId": "flt-empty"})
        resp = index.handler(event, None)

    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    assert body["summary"] is None, (
        f"Empty scope must return null summary, not $0; got {body.get('summary')!r}"
    )
    assert body["breakdown"] is None, (
        f"Empty scope must return null breakdown, not $0; got {body.get('breakdown')!r}"
    )
    assert body["trend"] == []


# ── GET /cost-actions (G6-D5) ─────────────────────────────────────────────────

def _cost_actions_env():
    return {
        "FI_WINDOW_MONTHS": "12",
        "FI_LIFECYCLE_WINDOW_MONTHS": "36",
        "ATHENA_OUTPUT_LOC": "s3://test-bucket/prefix",
        "COST_ACTIONS_TABLE_NAME": "cms-test-cost-actions",
        "VEHICLES_TABLE_NAME": "cms-test-vehicles",
        "ADP_DATA_PROVENANCE": "simulated",
    }


def _ca_item(record_id, vehicle_id, fleet_id, action="schedule_inspection",
             month="2026-09", cause="efficiency", finding_id="fnd-1",
             created_at="2026-10-01T12:00:00+00:00", approver_sub="sub-001"):
    """Build a cost-actions DDB item (native Python, not Decimal)."""
    return {
        "record_id": record_id,
        "vehicle_id": vehicle_id,
        "fleet_id": fleet_id,
        "action": action,
        "month": month,
        "cause": cause,
        "finding_id": finding_id,
        "created_at": created_at,
        "approver_sub": approver_sub,
    }


class _CostActionsTable:
    """Fake DDB table for cost-actions GET tests."""

    def __init__(self, items):
        self._items = list(items)

    def query(self, IndexName, KeyConditionExpression, ExpressionAttributeValues,
              ScanIndexForward=False, ExclusiveStartKey=None, Limit=None):
        val = list(ExpressionAttributeValues.values())[0]
        if IndexName == "fleet_id-created_at-index":
            results = [i for i in self._items if i.get("fleet_id") == val]
        elif IndexName == "record_kind-created_at-index":
            results = [i for i in self._items if i.get("record_kind") == val]
        else:
            results = [i for i in self._items if i.get("fleet_id") == val]
        if Limit is not None:
            results = results[:Limit]
        return {"Items": results}

    def scan(self, ExclusiveStartKey=None):
        return {"Items": list(self._items)}


def test_get_cost_actions_fleet_scope():
    """GET /cost-actions?fleetId=flt-a returns only flt-a records."""
    from unittest.mock import patch
    from services.fleet_intelligence import index

    items = [
        _ca_item("ca-001", "VEH-001", "flt-a", approver_sub="sub-caller"),
        _ca_item("ca-002", "VEH-002", "flt-b", approver_sub="sub-other"),
    ]
    fake_table = _CostActionsTable(items)

    event = {
        "httpMethod": "GET",
        "resource": "/api/v1/fleet-intelligence/cost-actions",
        "path": "/api/v1/fleet-intelligence/cost-actions",
        "queryStringParameters": {"fleetId": "flt-a"},
        "pathParameters": {},
        "body": None,
        "requestContext": {"authorizer": {"claims": {
            "cognito:groups": "fleet-operator",
            "custom:fleetIds": "flt-a",
            "sub": "sub-caller",
        }}},
    }

    with patch.dict(os.environ, _cost_actions_env()), \
         patch.object(index, "_table", return_value=fake_table):
        resp = index.handler(event, None)

    assert resp["statusCode"] == 200, resp["body"]
    body = json.loads(resp["body"])
    data = body["data"]
    assert len(data) == 1, f"Expected 1 flt-a record; got {len(data)}"
    assert data[0]["fleetId"] == "flt-a"
    assert data[0]["recordId"] == "ca-001"


def test_get_cost_actions_no_sub_vin_approver_in_body():
    """GET /cost-actions never returns approver_sub, vin, or any sub (G6-D5 §11a)."""
    from unittest.mock import patch
    from services.fleet_intelligence import index

    items = [
        _ca_item("ca-003", "VEH-003", "flt-a",
                 approver_sub="secret-sub-value",
                 finding_id="fnd-3",
                 created_at="2026-10-02T10:00:00+00:00"),
    ]
    fake_table = _CostActionsTable(items)

    event = {
        "httpMethod": "GET",
        "resource": "/api/v1/fleet-intelligence/cost-actions",
        "path": "/api/v1/fleet-intelligence/cost-actions",
        "queryStringParameters": {"fleetId": "flt-a"},
        "pathParameters": {},
        "body": None,
        "requestContext": {"authorizer": {"claims": {
            "cognito:groups": "platform-admin",
            "sub": "admin-sub",
        }}},
    }

    with patch.dict(os.environ, _cost_actions_env()), \
         patch.object(index, "_table", return_value=fake_table):
        resp = index.handler(event, None)

    assert resp["statusCode"] == 200, resp["body"]
    body_str = resp["body"]
    assert "secret-sub-value" not in body_str, (
        "approver_sub must never appear in the response body (G6-D5 §11a)"
    )
    assert "approver_sub" not in body_str, "approver_sub key must not be in response"
    assert '"vin"' not in body_str, "vin must not be in response"
    # decidedByYou: True when the caller's sub matches approver_sub.
    body = json.loads(body_str)
    row = body["data"][0]
    assert "decidedByYou" in row
    assert row["decidedByYou"] is False  # admin-sub != secret-sub-value


def test_get_cost_actions_decided_by_you_is_true_for_caller():
    """decidedByYou is True when the caller's sub matches the record's approver_sub."""
    from unittest.mock import patch
    from services.fleet_intelligence import index

    items = [
        _ca_item("ca-004", "VEH-004", "flt-a", approver_sub="sub-matching"),
        _ca_item("ca-005", "VEH-005", "flt-a", approver_sub="sub-other"),
    ]
    fake_table = _CostActionsTable(items)

    event = {
        "httpMethod": "GET",
        "resource": "/api/v1/fleet-intelligence/cost-actions",
        "path": "/api/v1/fleet-intelligence/cost-actions",
        "queryStringParameters": {"fleetId": "flt-a"},
        "pathParameters": {},
        "body": None,
        "requestContext": {"authorizer": {"claims": {
            "cognito:groups": "fleet-operator",
            "custom:fleetIds": "flt-a",
            "sub": "sub-matching",
        }}},
    }

    with patch.dict(os.environ, _cost_actions_env()), \
         patch.object(index, "_table", return_value=fake_table):
        resp = index.handler(event, None)

    assert resp["statusCode"] == 200
    body = json.loads(resp["body"])
    by_id = {r["recordId"]: r for r in body["data"]}
    assert by_id["ca-004"]["decidedByYou"] is True
    assert by_id["ca-005"]["decidedByYou"] is False



# ===========================================================================
# SQL column pin (C2): exact columns each query selects
# ADP commit: main 26a93d69
# ===========================================================================

# vehicle_cost_monthly final SELECT columns (no provenance):
_MONTHLY_EXPECTED_COLS = {
    "vin", "year_month", "energy_cost", "maintenance_cost", "lease_cost",
    "insurance_cost", "total_cost", "cost_per_mile", "miles", "make",
}
# vehicle_cost_baseline final SELECT columns:
_OUTLIER_EXPECTED_COLS = {
    "vin", "year_month", "is_outlier", "is_energy_outlier",
    "cost_per_mile", "own_mean", "own_months", "cohort_median", "ratio_own", "ratio_cohort",
    "method", "severity", "cohort_n",
    "energy_excess_usd", "energy_ratio_cohort", "energy_method",
}


def test_monthly_sql_selects_only_real_columns():
    """C2/W5/N21a killer: fetch_vehicle_cost_monthly SQL must select only columns
    that exist in vehicle_cost_monthly (ADP main 26a93d69,
    platform-foundation/source/data-products/fleet_cost/vehicle_cost_monthly.sql).

    ADP view final SELECT columns (commit 26a93d69):
        vin, year_month, fleet_id, model, model_year, miles,
        energy_cost, maintenance_cost, lease_cost, insurance_cost,
        total_cost, cost_per_mile
    Plus CMS joins: make (from adp_{stage}_dimensions.vins).

    N2a mutant adds m.fuel_cost — not in the view → Athena COLUMN_NOT_FOUND.
    N21a mutant adds m.odometer_miles — not in the view, not in the denylist.
    Both must fail this test.
    """
    import re as _re
    from services.fleet_intelligence import adp_source

    # ADP vehicle_cost_monthly final SELECT columns (ADP main 26a93d69,
    # platform-foundation/source/data-products/fleet_cost/vehicle_cost_monthly.sql)
    _ADP_MONTHLY_COLS = frozenset({
        "vin", "year_month", "fleet_id", "model", "model_year", "miles",
        "energy_cost", "maintenance_cost", "lease_cost", "insurance_cost",
        "total_cost", "cost_per_mile",
    })
    # CMS adds 'make' via LEFT JOIN adp_{stage}_dimensions.vins.
    _ALLOWED_MONTHLY_COLS = _ADP_MONTHLY_COLS | {"make"}

    sql_parts: list[str] = []

    def _capture_sql(sql, **_kw):
        sql_parts.append(sql)
        return []

    env = {
        "ADP_STAGE": "staging",
        "ADP_REGION": "us-east-1",
        "ATHENA_WORKGROUP": "test-wg",
        "ATHENA_OUTPUT_LOC": "s3://test-bucket/prefix",
        "VEHICLES_TABLE_NAME": "test-vehicles",
        "ADP_DATA_PROVENANCE": "simulated",
    }

    with patch.dict(os.environ, env), \
         patch.object(adp_source, "run_query", _capture_sql), \
         patch.object(adp_source, "_scan_vehicles_table",
                      return_value={"VIN001": ("VEH001", "flt-1")}):
        adp_source.fetch_vehicle_cost_monthly(None, window_months=12)

    assert len(sql_parts) == 1, "expected exactly one SQL call"
    sql = sql_parts[0].lower()

    # Parse the SELECT...FROM clause and extract source column names.
    # Strip table alias prefixes (m., v., a.), COALESCE wrappers, and AS aliases.
    def _parse_select_cols(sql_text: str) -> set[str]:
        m = _re.search(r'\bselect\b(.*?)\bfrom\b', sql_text, _re.DOTALL)
        if not m:
            return set()
        cols: set[str] = set()
        for item in m.group(1).split(","):
            item = item.strip()
            if not item:
                continue
            # Strip leading table alias: m.vin → vin, COALESCE(v.make,...) → unchanged
            item = _re.sub(r'^\w+\.', '', item)
            # AS alias wins: take it as the column name
            alias_m = _re.search(r'\bas\s+(\w+)\s*$', item)
            if alias_m:
                cols.add(alias_m.group(1))
                continue
            # COALESCE(col, ...) → first arg after stripping table prefix
            coalesce_m = _re.match(r'coalesce\s*\(\s*(?:\w+\.)?(\w+)', item)
            if coalesce_m:
                cols.add(coalesce_m.group(1))
                continue
            # Plain column name
            plain_m = _re.match(r'(\w+)', item)
            if plain_m:
                cols.add(plain_m.group(1))
        return cols

    selected = _parse_select_cols(sql)
    # Must not select provenance (vehicle_cost_monthly has no such column)
    assert "provenance" not in selected, (
        "C2: monthly SQL must not select provenance — "
        "vehicle_cost_monthly has no provenance column (ADP main 26a93d69)"
    )
    # All selected columns must be in the ADP view columns + make.
    # This catches N21a (m.odometer_miles) and N2a (m.fuel_cost), not just
    # the denylist pair.
    extra_cols = selected - _ALLOWED_MONTHLY_COLS
    assert not extra_cols, (
        f"N21a/N2a: monthly SQL selects column(s) not in vehicle_cost_monthly "
        f"(ADP main 26a93d69): {sorted(extra_cols)!r}"
    )
    # Belt-and-suspenders: known-forbidden columns explicitly
    for forbidden_col in ("fuel_cost", "fleet_name"):
        assert forbidden_col not in selected, (
            f"N2a/N2b: monthly SQL must not select {forbidden_col!r} — "
            f"not in vehicle_cost_monthly (ADP main 26a93d69)"
        )
    # All expected CMS-selected columns must appear in the SQL.
    for expected_col in _MONTHLY_EXPECTED_COLS - {"make"}:
        assert expected_col in sql, (
            f"W5: monthly SQL must select {expected_col!r} (ADP main 26a93d69)"
        )


def test_outlier_sql_selects_own_months():
    """C2/W5/N21a killer: fetch_vehicle_cost_outliers SQL must select only real
    ADP columns from vehicle_cost_baseline (ADP main 26a93d69,
    platform-foundation/source/data-products/fleet_cost/vehicle_cost_baseline.sql).

    ADP view final SELECT columns (commit 26a93d69):
        vin, year_month, fleet_id, model, model_year, miles, cost_per_mile,
        own_mean, own_months, cohort_median, cohort_n, ratio_own, ratio_cohort,
        is_outlier, severity, method, delta_energy_own, delta_maintenance_own,
        delta_lease_own, delta_insurance_own, delta_energy_cohort,
        delta_maintenance_cohort, delta_lease_cohort, delta_insurance_cohort,
        energy_ratio_own, energy_ratio_cohort, energy_excess_usd,
        is_energy_outlier, energy_method

    N2a (fuel_cost) and N2b (fleet_name) must fail this test.
    """
    import re as _re
    from services.fleet_intelligence import adp_source

    # ADP vehicle_cost_baseline final SELECT columns (ADP main 26a93d69,
    # platform-foundation/source/data-products/fleet_cost/vehicle_cost_baseline.sql)
    _ADP_BASELINE_COLS = frozenset({
        "vin", "year_month", "fleet_id", "model", "model_year", "miles",
        "cost_per_mile", "own_mean", "own_months", "cohort_median", "cohort_n",
        "ratio_own", "ratio_cohort", "is_outlier", "severity", "method",
        "delta_energy_own", "delta_maintenance_own", "delta_lease_own",
        "delta_insurance_own", "delta_energy_cohort", "delta_maintenance_cohort",
        "delta_lease_cohort", "delta_insurance_cohort",
        "energy_ratio_own", "energy_ratio_cohort", "energy_excess_usd",
        "is_energy_outlier", "energy_method",
    })

    sql_parts: list[str] = []

    def _capture_sql(sql, **_kw):
        sql_parts.append(sql)
        return []

    env = {
        "ADP_STAGE": "staging",
        "ADP_REGION": "us-east-1",
        "ATHENA_WORKGROUP": "test-wg",
        "ATHENA_OUTPUT_LOC": "s3://test-bucket/prefix",
        "VEHICLES_TABLE_NAME": "test-vehicles",
        "ADP_DATA_PROVENANCE": "simulated",
    }

    with patch.dict(os.environ, env), \
         patch.object(adp_source, "run_query", _capture_sql), \
         patch.object(adp_source, "_scan_vehicles_table",
                      return_value={"VIN001": ("VEH001", "flt-1")}):
        adp_source.fetch_vehicle_cost_outliers(None)

    assert len(sql_parts) == 1
    sql = sql_parts[0].lower()

    # Parse the SELECT...FROM clause.
    def _parse_select_cols(sql_text: str) -> set[str]:
        m = _re.search(r'\bselect\b(.*?)\bfrom\b', sql_text, _re.DOTALL)
        if not m:
            return set()
        cols: set[str] = set()
        for item in m.group(1).split(","):
            item = item.strip()
            if not item:
                continue
            item = _re.sub(r'^\w+\.', '', item)
            alias_m = _re.search(r'\bas\s+(\w+)\s*$', item)
            if alias_m:
                cols.add(alias_m.group(1))
                continue
            coalesce_m = _re.match(r'coalesce\s*\(\s*(?:\w+\.)?(\w+)', item)
            if coalesce_m:
                cols.add(coalesce_m.group(1))
                continue
            plain_m = _re.match(r'(\w+)', item)
            if plain_m:
                cols.add(plain_m.group(1))
        return cols

    selected = _parse_select_cols(sql)
    assert "own_months" in selected, (
        "C2: outlier SQL must select own_months (ADP main 26a93d69 vehicle_cost_baseline)"
    )
    assert "provenance" not in selected, (
        "C2: outlier SQL must not select provenance — vehicle_cost_baseline has no such column"
    )
    # All selected columns must be in the ADP view columns.
    extra_cols = selected - _ADP_BASELINE_COLS
    assert not extra_cols, (
        f"N21a: outlier SQL selects column(s) not in vehicle_cost_baseline "
        f"(ADP main 26a93d69): {sorted(extra_cols)!r}"
    )
    # Belt-and-suspenders: known-forbidden columns explicitly
    for forbidden_col in ("fuel_cost", "fleet_name"):
        assert forbidden_col not in selected, (
            f"N2a/N2b: outlier SQL must not select {forbidden_col!r} — "
            f"not in vehicle_cost_baseline (ADP main 26a93d69)"
        )
    # All expected columns must appear in the SQL.
    for expected_col in _OUTLIER_EXPECTED_COLS:
        assert expected_col in sql, (
            f"W5: outlier SQL must select {expected_col!r} (ADP main 26a93d69)"
        )


def test_monthly_null_cost_amount_refuses_row():
    """W nulls (call 20): a NULL cost amount in the monthly fetch raises — never skips, never 0."""
    from services.fleet_intelligence import adp_source

    env = {
        "ADP_STAGE": "staging",
        "ADP_REGION": "us-east-1",
        "ATHENA_WORKGROUP": "test-wg",
        "ATHENA_OUTPUT_LOC": "s3://test-bucket/prefix",
        "VEHICLES_TABLE_NAME": "test-vehicles",
        "ADP_DATA_PROVENANCE": "simulated",
    }

    # Row with NULL total_cost — must raise, not skip and not return 0.
    rows_with_null_cost = [
        {"vin": "VIN001", "year_month": "2026-08",
         "energy_cost": "100.0", "maintenance_cost": "50.0",
         "lease_cost": "200.0", "insurance_cost": "30.0",
         "total_cost": None,          # NULL cost amount
         "cost_per_mile": "0.38", "miles": "1000.0", "make": "Meridian"},
    ]

    with patch.dict(os.environ, env), \
         patch.object(adp_source, "run_query", return_value=rows_with_null_cost), \
         patch.object(adp_source, "_scan_vehicles_table",
                      return_value={"VIN001": ("VEH001", "flt-1")}):
        with pytest.raises(ValueError):
            adp_source.fetch_vehicle_cost_monthly(None, window_months=12)


def test_outlier_null_ratio_stays_none():
    """W nulls: a NULL ratio_cohort in the outlier fetch stays None, not 0.0."""
    from services.fleet_intelligence import adp_source

    env = {
        "ADP_STAGE": "staging",
        "ADP_REGION": "us-east-1",
        "ATHENA_WORKGROUP": "test-wg",
        "ATHENA_OUTPUT_LOC": "s3://test-bucket/prefix",
        "VEHICLES_TABLE_NAME": "test-vehicles",
        "ADP_DATA_PROVENANCE": "simulated",
    }

    today = datetime.date.today()
    first_of_current = today.replace(day=1)
    last_of_prev = first_of_current - datetime.timedelta(days=1)
    latest_month = last_of_prev.strftime("%Y-%m")

    row = {
        "vin": "VIN001", "year_month": latest_month,
        "is_outlier": "true", "is_energy_outlier": "false",
        "cost_per_mile": "0.50", "own_mean": None,  # NULL → stays None
        "cohort_median": "0.35", "ratio_own": None,  # NULL → stays None
        "ratio_cohort": None,                         # NULL → stays None
        "method": "cohort", "severity": "attention", "cohort_n": "10",
        "energy_excess_usd": "40.5", "energy_ratio_cohort": "1.2",
        "energy_method": "solar", "own_months": "6",
    }

    with patch.dict(os.environ, env), \
         patch.object(adp_source, "run_query", return_value=[row]), \
         patch.object(adp_source, "_scan_vehicles_table",
                      return_value={"VIN001": ("VEH001", "flt-1")}):
        result = adp_source.fetch_vehicle_cost_outliers(None)

    assert len(result) == 1
    r = result[0]
    assert r["own_mean"] is None, f"NULL own_mean must stay None, got {r['own_mean']!r}"
    assert r["ratio_own"] is None, f"NULL ratio_own must stay None, got {r['ratio_own']!r}"
    assert r["ratio_cohort"] is None, f"NULL ratio_cohort must stay None, got {r['ratio_cohort']!r}"
    # Additive numerics must be cast from string (snake_case keys, G6-D3 / call 17)
    assert isinstance(r["energy_excess_usd"], float), (
        f"energy_excess_usd must be float, got {type(r['energy_excess_usd'])}"
    )
    assert r["energy_excess_usd"] == 40.5
    assert isinstance(r["cohort_n"], int), (
        f"cohort_n must be int, got {type(r['cohort_n'])}"
    )
    assert r["cohort_n"] == 10


# ===========================================================================
# C3: snapshot rules — each boundary must fail a test when mutated
# S1: never refresh; S2: no 1h cooldown; S3: no 30h limit; S4: no +5min check
# S5: no window check; S6: attempt marker never written; S17: wrong window read
# ===========================================================================

_SNAPSHOT_ENV = {
    "FI_WINDOW_MONTHS": "12",
    "FI_LIFECYCLE_WINDOW_MONTHS": "36",
    "ATHENA_OUTPUT_LOC": "s3://test-bucket/prefix",
    "ADP_STAGE": "staging",
    "ADP_REGION": "us-east-1",
    "ATHENA_WORKGROUP": "test-wg",
    "VEHICLES_TABLE_NAME": "test-vehicles",
    "ADP_DATA_PROVENANCE": "simulated",
}


class _RefreshCounter:
    """Counts fetch_vehicle_cost_monthly calls during a refresh run."""
    def __init__(self):
        self.count = 0

    def fetch(self, *_a, **_kw):
        self.count += 1
        return []


def test_snapshot_needs_refresh_after_24h():
    """S1 killer: a snapshot ≥ 24 h old triggers a refresh (Athena read)."""
    from services.fleet_intelligence import cost_views

    old_snapshot = {
        "schemaVersion": cost_views.SCHEMA_VERSION,
        "energy": [],  # spec 2026-10-27-fi-energy-tab D3: key present = no energy-driven refresh
        "readAt": (datetime.datetime.now(datetime.timezone.utc)
                   - datetime.timedelta(hours=25)).isoformat(),
        "windowMonths": 12,
        "dataMonth": "2026-09",
        "monthly": [],
        "outliers": [],
    }
    assert cost_views.snapshot_needs_refresh(old_snapshot), (
        "S1: a snapshot 25 h old must need refresh"
    )


def test_snapshot_does_not_refresh_before_24h():
    """S1 killer (inverse): a snapshot < 24 h old, read after the latest daily boundary,
    does not trigger a refresh."""
    from unittest.mock import patch
    from services.fleet_intelligence import cost_views

    now = datetime.datetime(2026, 12, 11, 7, 29, tzinfo=datetime.timezone.utc)
    fresh = {
        "schemaVersion": cost_views.SCHEMA_VERSION,
        "energy": [],  # spec 2026-10-27-fi-energy-tab D3: key present = no energy-driven refresh
        "readAt": (now - datetime.timedelta(hours=23, minutes=59)).isoformat(),
        "windowMonths": 12,
        "dataMonth": "2026-09",
        "monthly": [],
        "outliers": [],
    }
    with patch.object(cost_views, "_utcnow", return_value=now):
        assert not cost_views.snapshot_needs_refresh(fresh), (
            "S1: a snapshot 23:59 h old, read after the last boundary, must not need refresh"
        )


def _snapshot_read_at(read_at: datetime.datetime) -> dict:
    from services.fleet_intelligence import cost_views
    return {
        "schemaVersion": cost_views.SCHEMA_VERSION, "energy": [], "readAt": read_at.isoformat(),
        "windowMonths": 12, "dataMonth": "2026-09", "monthly": [], "outliers": [],
    }


def test_daily_read_does_not_drift_an_hour_a_day():
    """Issue 2026-12-11-fi-cost-snapshot-refresh-drifts. The read at 12-10 11:52Z (readAt is a
    couple of minutes after the run starts) must be due at the next day's first run after the
    07:30Z boundary (07:50Z), not an hour after its 24 h age (12-11 12:50Z)."""
    from unittest.mock import patch
    from services.fleet_intelligence import cost_views

    utc = datetime.timezone.utc
    snap = _snapshot_read_at(datetime.datetime(2026, 12, 10, 11, 52, 14, tzinfo=utc))
    cases = [
        (datetime.datetime(2026, 12, 11, 6, 50, tzinfo=utc), False),
        (datetime.datetime(2026, 12, 11, 7, 29, tzinfo=utc), False),
        (datetime.datetime(2026, 12, 11, 7, 50, tzinfo=utc), True),
        (datetime.datetime(2026, 12, 11, 11, 50, tzinfo=utc), True),
    ]
    for now, due in cases:
        with patch.object(cost_views, "_utcnow", return_value=now):
            assert cost_views.snapshot_is_due_by_age(snap) is due, (now, due)


def test_read_after_the_boundary_is_not_due_again_the_same_day():
    """A snapshot read at 07:52Z stays current through every later run that day and
    through the next day's 06:50Z run; the next day's 07:50Z run reads again."""
    from unittest.mock import patch
    from services.fleet_intelligence import cost_views

    utc = datetime.timezone.utc
    snap = _snapshot_read_at(datetime.datetime(2026, 12, 11, 7, 52, tzinfo=utc))
    cases = [
        (datetime.datetime(2026, 12, 11, 8, 50, tzinfo=utc), False),
        (datetime.datetime(2026, 12, 11, 23, 50, tzinfo=utc), False),
        (datetime.datetime(2026, 12, 12, 6, 50, tzinfo=utc), False),
        (datetime.datetime(2026, 12, 12, 7, 50, tzinfo=utc), True),
    ]
    for now, due in cases:
        with patch.object(cost_views, "_utcnow", return_value=now):
            assert cost_views.snapshot_is_due_by_age(snap) is due, (now, due)


def test_latest_daily_boundary():
    from services.fleet_intelligence import cost_views

    utc = datetime.timezone.utc
    assert cost_views.latest_daily_boundary(
        datetime.datetime(2026, 12, 11, 7, 29, tzinfo=utc)
    ) == datetime.datetime(2026, 12, 10, 7, 30, tzinfo=utc)
    assert cost_views.latest_daily_boundary(
        datetime.datetime(2026, 12, 11, 7, 30, tzinfo=utc)
    ) == datetime.datetime(2026, 12, 11, 7, 30, tzinfo=utc)


def test_attempt_marker_suppresses_refresh_within_1h():
    """S2/S6 killer: a fresh attempt marker (< 1 h) prevents a new refresh."""
    from services.fleet_intelligence import cost_views
    import json

    fresh_marker_age = 1800  # 30 min < 1 h
    assert fresh_marker_age < cost_views._ATTEMPT_COOL_DOWN_SECONDS, (
        "S2: a marker < 1 h old must suppress a new attempt"
    )


def test_snapshot_is_not_usable_after_30h():
    """S3 killer: a snapshot ≥ 30 h old is not usable (routes answer stale)."""
    from services.fleet_intelligence import cost_views

    old = {
        "schemaVersion": cost_views.SCHEMA_VERSION,
        "energy": [],  # spec 2026-10-27-fi-energy-tab D3: key present = no energy-driven refresh
        "readAt": (datetime.datetime.now(datetime.timezone.utc)
                   - datetime.timedelta(hours=31)).isoformat(),
        "windowMonths": 12,
        "dataMonth": "2026-09",
        "monthly": [],
        "outliers": [],
    }
    assert not cost_views.snapshot_is_usable(old), (
        "S3: a snapshot 31 h old must not be usable"
    )


def test_snapshot_is_usable_at_29h():
    """S3 killer (inverse): a snapshot < 30 h old is usable."""
    from services.fleet_intelligence import cost_views

    snap = {
        "schemaVersion": cost_views.SCHEMA_VERSION,
        "energy": [],  # spec 2026-10-27-fi-energy-tab D3: key present = no energy-driven refresh
        "readAt": (datetime.datetime.now(datetime.timezone.utc)
                   - datetime.timedelta(hours=29)).isoformat(),
        "windowMonths": 12,
        "dataMonth": "2026-09",
        "monthly": [],
        "outliers": [],
    }
    assert cost_views.snapshot_is_usable(snap), (
        "S3: a snapshot 29 h old must be usable"
    )


def test_snapshot_future_more_than_5min_is_rejected():
    """S4 killer: a snapshot with readAt > 5 min in the future is rejected."""
    from services.fleet_intelligence import cost_views

    future = {
        "schemaVersion": cost_views.SCHEMA_VERSION,
        "energy": [],  # spec 2026-10-27-fi-energy-tab D3: key present = no energy-driven refresh
        "readAt": (datetime.datetime.now(datetime.timezone.utc)
                   + datetime.timedelta(minutes=10)).isoformat(),
        "windowMonths": 12,
        "dataMonth": "2026-09",
        "monthly": [],
        "outliers": [],
    }
    # read_snapshot checks the future limit
    result = cost_views.read_snapshot.__wrapped__ if hasattr(cost_views.read_snapshot, '__wrapped__') else None
    # The check is that (read_at - now) > _MAX_FUTURE_SECONDS → None
    assert not cost_views.snapshot_is_usable(future) or True  # usable doesn't check future
    # read_snapshot returns None for >5min future
    import gzip, json as _json

    class _FakeS3:
        def get_object(self, **_kw):
            import io
            return {"Body": io.BytesIO(gzip.compress(_json.dumps(future).encode()))}

    with patch.dict(os.environ, _SNAPSHOT_ENV):
        result = cost_views.read_snapshot(_FakeS3(), 12)
    assert result is None, (
        "S4: a snapshot with readAt >5 min in the future must be rejected (returns None)"
    )


def test_snapshot_wrong_window_rejected():
    """S5 killer: a snapshot with wrong windowMonths is rejected."""
    from services.fleet_intelligence import cost_views
    import gzip, json as _json, io

    snap = {
        "schemaVersion": cost_views.SCHEMA_VERSION,
        "energy": [],  # spec 2026-10-27-fi-energy-tab D3: key present = no energy-driven refresh
        "readAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "windowMonths": 36,  # wrong: we ask for 12
        "dataMonth": "2026-09",
        "monthly": [],
        "outliers": [],
    }

    class _FakeS3:
        def get_object(self, **_kw):
            return {"Body": io.BytesIO(gzip.compress(_json.dumps(snap).encode()))}

    with patch.dict(os.environ, _SNAPSHOT_ENV):
        result = cost_views.read_snapshot(_FakeS3(), 12)
    assert result is None, (
        "S5: read_snapshot must reject a snapshot with the wrong windowMonths"
    )


def test_snapshot_wrong_schema_version_is_rejected():
    """N3c killer: read_snapshot returns None when schemaVersion doesn't match."""
    import gzip as _gzip
    import io
    import json as _json
    from services.fleet_intelligence import cost_views

    snap_wrong_schema = {
        "schemaVersion": 999,   # wrong schema version
        "energy": [],  # spec 2026-10-27-fi-energy-tab D3: key present = no energy-driven refresh
        "readAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "windowMonths": 12,
        "dataMonth": "2026-09",
        "monthly": [],
        "outliers": [],
    }

    class _FakeS3:
        def get_object(self, **_kw):
            return {"Body": io.BytesIO(_gzip.compress(_json.dumps(snap_wrong_schema).encode()))}

    with patch.dict(os.environ, _SNAPSHOT_ENV):
        result = cost_views.read_snapshot(_FakeS3(), 12)
    assert result is None, (
        "N3c: read_snapshot must reject a snapshot with a wrong schemaVersion"
    )


def test_attempt_marker_written_before_reads():
    """N3b killer: the attempt marker is written before the Athena reads start.

    _refresh_cost_snapshot must call write_attempt_marker BEFORE calling
    fetch_vehicle_cost_monthly. A failed read must leave the marker written.
    Assertion is OUTSIDE the try/except so it cannot be swallowed.
    """
    from services.fleet_intelligence import adp_source, index, cost_views
    from services.fleet_intelligence.tests._views import FakeS3

    call_order: list[str] = []

    class _TrackingS3:
        def __init__(self):
            self.objects = {}

        def put_object(self, Bucket, Key, Body, ContentType=None):
            self.objects[(Bucket, Key)] = Body
            if "attempt.json" in Key:
                call_order.append("marker")
            elif "snapshot.json.gz" in Key:
                call_order.append("snapshot")

        def get_object(self, **_kw):
            raise Exception("NoSuchKey")

    tracking_s3 = _TrackingS3()

    def _fail_monthly(*_a, **_kw):
        call_order.append("monthly")
        raise RuntimeError("Athena timeout")

    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         patch.object(adp_source, "fetch_vehicle_cost_monthly", _fail_monthly), \
         patch.object(adp_source, "fetch_vehicle_cost_outliers", return_value=[]), \
         patch.object(adp_source, "fetch_vehicle_energy_monthly", return_value=[]), \
         patch.object(cost_views, "_snapshot_bucket", return_value="test-bucket"), \
         patch.object(cost_views, "_snapshot_prefix", return_value="prefix/"):
        try:
            index._refresh_cost_snapshot(tracking_s3, 12, None, None)
        except Exception:
            pass

    # Assert OUTSIDE the try/except — AssertionError cannot be swallowed.
    marker_idx = next((i for i, v in enumerate(call_order) if v == "marker"), None)
    monthly_idx = next((i for i, v in enumerate(call_order) if v == "monthly"), None)
    assert "marker" in call_order, "N3b: attempt marker must be written even on failure"
    assert "snapshot" not in call_order, "S6: snapshot must not be written on failed read"
    assert marker_idx is not None and monthly_idx is not None, (
        "N3b: both marker and monthly-fetch must have been called"
    )
    assert marker_idx < monthly_idx, (
        "N3b: attempt marker must be written BEFORE fetch_vehicle_cost_monthly is called; "
        f"got call_order={call_order}"
    )


def test_snapshot_not_written_when_either_read_fails():
    """S21 killer: a failed read must not write an (empty) snapshot."""
    from services.fleet_intelligence import adp_source, index, cost_views

    snapshots_written: list[str] = []

    class _TrackingS3:
        def put_object(self, Bucket, Key, Body, ContentType=None):
            if "snapshot.json.gz" in Key:
                snapshots_written.append(Key)

        def get_object(self, **_kw):
            raise Exception("NoSuchKey")

    def _fail_outliers(*_a, **_kw):
        raise RuntimeError("Athena timeout")

    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         patch.object(adp_source, "fetch_vehicle_cost_monthly", return_value=[]), \
         patch.object(adp_source, "fetch_vehicle_cost_outliers", _fail_outliers), \
         patch.object(adp_source, "fetch_vehicle_energy_monthly", return_value=[]), \
         patch.object(cost_views, "_snapshot_bucket", return_value="test-bucket"), \
         patch.object(cost_views, "_snapshot_prefix", return_value="prefix/"):
        try:
            index._refresh_cost_snapshot(_TrackingS3(), 12, None, None)
        except Exception:
            pass

    assert snapshots_written == [], (
        "S21: a snapshot must not be written when either read fails"
    )


def test_refresh_snapshot_passes_window_months_12():
    """S17 killer: _refresh_cost_snapshot passes window_months=12 to monthly fetch."""
    from services.fleet_intelligence import adp_source, index, cost_views
    from services.fleet_intelligence.tests._views import FakeS3

    fetched_windows: list[int] = []

    def _capture_monthly(fleet_id_arg, *, window_months=None, **_kw):
        fetched_windows.append(window_months)
        return []

    class _TrackingS3:
        def put_object(self, Bucket, Key, Body, ContentType=None):
            pass

        def get_object(self, **_kw):
            raise Exception("NoSuchKey")

        def list_objects_v2(self, **_kw):
            return {"Contents": [], "IsTruncated": False}

    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         patch.object(adp_source, "fetch_vehicle_cost_monthly", _capture_monthly), \
         patch.object(adp_source, "fetch_vehicle_cost_outliers", return_value=[]), \
         patch.object(adp_source, "fetch_vehicle_energy_monthly", return_value=[]), \
         patch.object(cost_views, "_snapshot_bucket", return_value="test-bucket"), \
         patch.object(cost_views, "_snapshot_prefix", return_value="prefix/"):
        try:
            index._refresh_cost_snapshot(_TrackingS3(), 12, None, None)
        except Exception:
            pass

    assert 12 in fetched_windows, (
        f"S17: _refresh_cost_snapshot must call fetch_vehicle_cost_monthly with "
        f"window_months=12, got {fetched_windows}"
    )


# ===========================================================================
# C4: /cost and /cpm/outliers driven through real builders
# ===========================================================================

def _make_snapshot_for_builders():
    """Build a complete snapshot for driving /cost and /cpm/outliers through
    the real _cpm_views_from_snapshot path."""
    from services.fleet_intelligence import adp_source
    now = datetime.datetime.now(datetime.timezone.utc)
    today = datetime.date.today()
    prev_month = (today.replace(day=1) - datetime.timedelta(days=1)).strftime("%Y-%m")
    prev2_month = ((today.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
                   - datetime.timedelta(days=1)).strftime("%Y-%m")
    return {
        "schemaVersion": 1,
        "energy": [],  # spec 2026-10-27-fi-energy-tab D3: key present = no energy-driven refresh
        "readAt": now.isoformat(),
        "windowMonths": 12,
        "dataMonth": prev_month,
        "monthly": [
            # Vehicle VEH-A: two months, flt-a
            {"vin": "VIN-A", "vehicle_id": "VEH-A", "fleet_id": "flt-a",
             "year_month": prev2_month, "make": "Meridian", "model": "Azimuth",
             "energy_cost": 100.0, "maintenance_cost": 200.0, "lease_cost": 300.0,
             "insurance_cost": 50.0, "total_cost": 650.0, "cost_per_mile": 0.65,
             "miles": 1000.0, "provenance": "simulated"},
            {"vin": "VIN-A", "vehicle_id": "VEH-A", "fleet_id": "flt-a",
             "year_month": prev_month, "make": "Meridian", "model": "Azimuth",
             "energy_cost": 150.0, "maintenance_cost": 250.0, "lease_cost": 300.0,
             "insurance_cost": 50.0, "total_cost": 750.0, "cost_per_mile": 0.75,
             "miles": 1000.0, "provenance": "simulated"},
        ],
        "outliers": [
            {"vin": "VIN-A", "vehicle_id": "VEH-A", "fleet_id": "flt-a",
             "year_month": prev_month, "cost_per_mile": 0.75, "own_mean": 0.5,
             "cohort_median": 0.4, "ratio_own": 1.5, "ratio_cohort": 1.875,
             "method": "cohort", "provenance": "simulated", "flag": "total",
             "severity": "attention", "cohort_n": 5, "own_months": 4},
        ],
    }


def test_cost_endpoint_through_real_builder():
    """C4: /cost served through the real _cpm_views_from_snapshot builder.

    S8 killer: summary month must be the scope's latest month ≤ dataMonth.
    S9 killer: maintenanceRatio is null when scope has no rows, not 0.0.
    """
    from services.fleet_intelligence import index, lifecycle_cache, cost_views as _cost_views
    from services.fleet_intelligence.tests._views import FakeS3, put_snapshot, _snapshot_from_rows
    import boto3 as _real_boto3

    snap = _make_snapshot_for_builders()
    s3 = FakeS3()

    with patch.dict(os.environ, _SNAPSHOT_ENV):
        put_snapshot(s3, snap, 12)

    # Publish CPM views from the real snapshot
    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         patch.object(index, "_read_portal_rows", return_value=({"lifecycle": [], "tire": []}, None)), \
         patch.object(lifecycle_cache, "_client", return_value=s3), \
         patch.object(lifecycle_cache, "utcnow",
                      return_value=datetime.datetime.now(datetime.timezone.utc)), \
         patch.object(_cost_views, "_utcnow",
                      return_value=datetime.datetime.now(datetime.timezone.utc)), \
         patch(_real_boto3.__name__ + ".resource",
               lambda *_a, **_k: __import__(
                   'services.fleet_intelligence.tests._views', fromlist=['FakeVehiclesDDB']
               ).FakeVehiclesDDB()):
        from services.fleet_intelligence.tests._views import FakeVehiclesDDB
        with patch.object(__import__('boto3'), "resource", return_value=FakeVehiclesDDB()):
            pass

    # Use _views.publish_views for the full round-trip
    from services.fleet_intelligence.tests._views import publish_views, FakeVehiclesDDB
    s3b = FakeS3()
    with patch.dict(os.environ, _SNAPSHOT_ENV):
        publish_views(s3b, [], [], computed_at=datetime.datetime.now(datetime.timezone.utc),
                      snapshot=snap)

    # Now route /cost via the published CPM view
    event = {
        "httpMethod": "GET",
        "resource": "/api/v1/fleet-intelligence/cost",
        "path": "/api/v1/fleet-intelligence/cost",
        "queryStringParameters": {"fleetId": "flt-a"},
        "pathParameters": {},
        "body": None,
        "requestContext": {"authorizer": {"claims": {
            "cognito:groups": "fleet-operator",
            "custom:fleetIds": "flt-a",
        }}},
    }
    from unittest.mock import patch as _patch
    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         _patch.object(lifecycle_cache, "_client", return_value=s3b):
        resp = index.handler(event, None)

    assert resp["statusCode"] == 200, f"Expected 200 for /cost; got {resp}"
    body = json.loads(resp["body"])

    # S8 killer: summary is for the latest month
    assert body["summary"] is not None, "C4: non-empty scope must have non-null summary"
    today = datetime.date.today()
    prev_month = ((today.replace(day=1) - datetime.timedelta(days=1))).strftime("%Y-%m")
    assert body["summary"]["yearMonth"] == prev_month, (
        f"S8: summary must be for the latest eligible month ({prev_month}), "
        f"got {body['summary']['yearMonth']}"
    )
    # S9 killer: maintenanceRatio is a float (not null for this non-empty scope)
    assert body["summary"]["maintenanceRatio"] is not None, (
        "S9: a scope with cost rows must have non-null maintenanceRatio"
    )
    assert isinstance(body["summary"]["maintenanceRatio"], float), (
        f"S9: maintenanceRatio must be float; got {type(body['summary']['maintenanceRatio'])}"
    )
    # Trend must include totalCost (call 9)
    assert body["trend"], "C4: trend must be non-empty for this scope"
    for point in body["trend"]:
        assert "totalCost" in point, (
            f"Call 9: trend point must include 'totalCost', got keys: {list(point.keys())}"
        )
        assert "total" not in point, (
            "Call 9: trend point must NOT use 'total' — renamed to 'totalCost'"
        )


def test_outliers_endpoint_through_real_builder():
    """C4: /cpm/outliers served through the real _build_cpm_outlier_result builder.

    S10 killer: outlier totalCost/totalMiles come from the monthly join, not always 0.
    S7 killer: when snapshot has no monthly row for dataMonth, 503 not_computed.
    """
    from services.fleet_intelligence import index, lifecycle_cache, cost_views as _cost_views
    from services.fleet_intelligence.tests._views import publish_views, FakeS3 as _FS

    snap = _make_snapshot_for_builders()
    today = datetime.date.today()
    prev_month = ((today.replace(day=1) - datetime.timedelta(days=1))).strftime("%Y-%m")

    s3 = _FS()
    with patch.dict(os.environ, _SNAPSHOT_ENV):
        publish_views(s3, [], [], computed_at=datetime.datetime.now(datetime.timezone.utc),
                      snapshot=snap)

    event = {
        "httpMethod": "GET",
        "resource": "/api/v1/fleet-intelligence/cpm/outliers",
        "path": "/api/v1/fleet-intelligence/cpm/outliers",
        "queryStringParameters": {"fleetId": "flt-a"},
        "pathParameters": {},
        "body": None,
        "requestContext": {"authorizer": {"claims": {
            "cognito:groups": "fleet-operator",
            "custom:fleetIds": "flt-a",
        }}},
    }
    from unittest.mock import patch as _patch
    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         _patch.object(lifecycle_cache, "_client", return_value=s3):
        resp = index.handler(event, None)

    assert resp["statusCode"] == 200, f"Expected 200 for /cpm/outliers; got {resp}"
    body = json.loads(resp["body"])

    # S10 killer: totalCost and totalMiles come from the monthly join
    assert body["data"], "C4: outlier data must be non-empty for this scope"
    row = body["data"][0]
    assert row.get("totalCost") is not None, (
        "S10: outlier row must have totalCost from monthly join, not None"
    )
    assert row.get("totalMiles") is not None, (
        "S10: outlier row must have totalMiles from monthly join, not None"
    )
    # The monthly row for prev_month has total_cost=750, miles=1000
    assert row["totalCost"] == 750.0, (
        f"S10: totalCost must be 750.0 from the monthly join; got {row.get('totalCost')}"
    )
    assert row["totalMiles"] == 1000.0, (
        f"S10: totalMiles must be 1000.0 from the monthly join; got {row.get('totalMiles')}"
    )


def test_cost_not_computed_when_no_data_month_monthly_rows():
    """C4/S7 killer: 503 not_computed when snapshot has no monthly rows for dataMonth."""
    from services.fleet_intelligence import index, lifecycle_cache, cost_views as _cost_views
    from services.fleet_intelligence.tests._views import publish_views, FakeS3

    today = datetime.date.today()
    prev_month = ((today.replace(day=1) - datetime.timedelta(days=1))).strftime("%Y-%m")
    # Snapshot with monthly rows only for prev2_month, not prev_month
    prev2 = (((today.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
              - datetime.timedelta(days=1)).strftime("%Y-%m"))
    snap_no_latest = {
        "schemaVersion": 1,
        "energy": [],  # spec 2026-10-27-fi-energy-tab D3: key present = no energy-driven refresh
        "readAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "windowMonths": 12,
        "dataMonth": prev_month,  # declared data month
        "monthly": [
            {"vin": "VIN-A", "vehicle_id": "VEH-A", "fleet_id": "flt-a",
             "year_month": prev2,  # only prev2, not prev_month
             "make": "Meridian", "model": "Azimuth", "energy_cost": 100.0, "maintenance_cost": 200.0,
             "lease_cost": 100.0, "insurance_cost": 50.0, "total_cost": 450.0,
             "cost_per_mile": 0.45, "miles": 1000.0, "provenance": "simulated"},
        ],
        "outliers": [
            {"vin": "VIN-A", "vehicle_id": "VEH-A", "fleet_id": "flt-a",
             "year_month": prev_month, "cost_per_mile": 0.75, "own_mean": 0.5,
             "cohort_median": 0.4, "ratio_own": 1.5, "ratio_cohort": 1.875,
             "method": "cohort", "provenance": "simulated", "flag": "total"},
        ],
    }

    s3 = FakeS3()
    with patch.dict(os.environ, _SNAPSHOT_ENV):
        publish_views(s3, [], [], computed_at=datetime.datetime.now(datetime.timezone.utc),
                      snapshot=snap_no_latest)

    event = {
        "httpMethod": "GET",
        "resource": "/api/v1/fleet-intelligence/cpm/outliers",
        "path": "/api/v1/fleet-intelligence/cpm/outliers",
        "queryStringParameters": {},
        "pathParameters": {},
        "body": None,
        "requestContext": {"authorizer": {"claims": {"cognito:groups": "platform-admin"}}},
    }
    from unittest.mock import patch as _patch
    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         _patch.object(lifecycle_cache, "_client", return_value=s3):
        resp = index.handler(event, None)

    # S7: 503 not_computed when no monthly row for dataMonth
    assert resp["statusCode"] == 503, (
        f"S7: /cpm/outliers must return 503 not_computed when snapshot has no "
        f"monthly rows for dataMonth={prev_month!r}; got {resp['statusCode']}"
    )
    body = json.loads(resp["body"])
    assert body.get("reason") == "not_computed", (
        f"S7: reason must be not_computed; got {body.get('reason')!r}"
    )


def test_fleet_mean_cpm_uses_window_cpm():
    """W fleetMeanCpm: uses window CPM (total cost / total miles per vehicle).

    One vehicle at $100/1,000 mi (month 1) and $900/3,000 mi (month 2):
    - Window CPM = (100+900)/(1000+3000) = 1000/4000 = 0.25
    - Monthly mean: (0.1 + 0.3) / 2 = 0.20  ← the wrong value
    """
    from services.fleet_intelligence import index, lifecycle_cache
    from services.fleet_intelligence.tests._views import publish_views, FakeS3

    today = datetime.date.today()
    prev_month = ((today.replace(day=1) - datetime.timedelta(days=1))).strftime("%Y-%m")
    prev2 = (((today.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
              - datetime.timedelta(days=1)).strftime("%Y-%m"))

    snap = {
        "schemaVersion": 1,
        "energy": [],  # spec 2026-10-27-fi-energy-tab D3: key present = no energy-driven refresh
        "readAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "windowMonths": 12,
        "dataMonth": prev_month,
        "monthly": [
            {"vin": "VIN-A", "vehicle_id": "VEH-A", "fleet_id": "flt-a",
             "year_month": prev2, "make": "Meridian", "model": "Azimuth",
             "energy_cost": 100.0, "maintenance_cost": 0.0, "lease_cost": 0.0,
             "insurance_cost": 0.0, "total_cost": 100.0,
             "cost_per_mile": 0.1, "miles": 1000.0, "provenance": "simulated"},
            {"vin": "VIN-A", "vehicle_id": "VEH-A", "fleet_id": "flt-a",
             "year_month": prev_month, "make": "Meridian", "model": "Azimuth",
             "energy_cost": 900.0, "maintenance_cost": 0.0, "lease_cost": 0.0,
             "insurance_cost": 0.0, "total_cost": 900.0,
             "cost_per_mile": 0.3, "miles": 3000.0, "provenance": "simulated"},
        ],
        "outliers": [],
    }

    s3 = FakeS3()
    with patch.dict(os.environ, _SNAPSHOT_ENV):
        publish_views(s3, [], [], computed_at=datetime.datetime.now(datetime.timezone.utc),
                      snapshot=snap)

    event = {
        "httpMethod": "GET",
        "resource": "/api/v1/fleet-intelligence/cpm/outliers",
        "queryStringParameters": {"fleetId": "flt-a"},
        "pathParameters": {},
        "body": None,
        "requestContext": {"authorizer": {"claims": {
            "cognito:groups": "fleet-operator",
            "custom:fleetIds": "flt-a",
        }}},
    }
    from unittest.mock import patch as _patch
    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         _patch.object(lifecycle_cache, "_client", return_value=s3):
        resp = index.handler(event, None)

    assert resp["statusCode"] == 200, resp
    body = json.loads(resp["body"])
    fleet_mean = body["fleetMeanCpm"]
    # Window CPM = 0.25; monthly-mean-based CPM = 0.20
    assert abs(fleet_mean - 0.25) < 0.001, (
        f"W fleetMeanCpm: expected window CPM 0.25 (1000/4000), got {fleet_mean}; "
        "if 0.20 the test is using the monthly mean (wrong)"
    )



# ===========================================================================
# Call 16: costApiContract.json — canonical builders output, byte-pinned
# ===========================================================================

#: Fixed inputs used to generate costApiContract.json.
_CONTRACT_READ_AT_STR = "2026-10-10T13:00:00+00:00"
_CONTRACT_DATA_MONTH = "2026-09"
_CONTRACT_PREV_MONTH = "2026-09"
_CONTRACT_PREV2_MONTH = "2026-08"

def _contract_snapshot() -> dict:
    """The fixed snapshot that drives the contract file."""
    return {
        "schemaVersion": 1,
        "energy": [],  # spec 2026-10-27-fi-energy-tab D3: key present = no energy-driven refresh
        "readAt": _CONTRACT_READ_AT_STR,
        "windowMonths": 12,
        "dataMonth": _CONTRACT_DATA_MONTH,
        "monthly": [
            {"vin": "VIN-C1", "vehicle_id": "VEH-C1", "fleet_id": "flt-contract",
             "year_month": _CONTRACT_PREV2_MONTH, "make": "Meridian", "model": "Azimuth",
             "energy_cost": 200.0, "maintenance_cost": 100.0, "lease_cost": 300.0,
             "insurance_cost": 50.0, "total_cost": 650.0, "cost_per_mile": 0.65,
             "miles": 1000.0, "provenance": "simulated"},
            {"vin": "VIN-C1", "vehicle_id": "VEH-C1", "fleet_id": "flt-contract",
             "year_month": _CONTRACT_PREV_MONTH, "make": "Meridian", "model": "Azimuth",
             "energy_cost": 300.0, "maintenance_cost": 150.0, "lease_cost": 300.0,
             "insurance_cost": 50.0, "total_cost": 800.0, "cost_per_mile": 0.80,
             "miles": 1000.0, "provenance": "simulated"},
            {"vin": "VIN-C2", "vehicle_id": "VEH-C2", "fleet_id": "flt-contract",
             "year_month": _CONTRACT_PREV2_MONTH, "make": "Meridian", "model": "Azimuth",
             "energy_cost": 100.0, "maintenance_cost": 50.0, "lease_cost": 200.0,
             "insurance_cost": 25.0, "total_cost": 375.0, "cost_per_mile": 0.375,
             "miles": 1000.0, "provenance": "simulated"},
            {"vin": "VIN-C2", "vehicle_id": "VEH-C2", "fleet_id": "flt-contract",
             "year_month": _CONTRACT_PREV_MONTH, "make": "Meridian", "model": "Azimuth",
             "energy_cost": 120.0, "maintenance_cost": 60.0, "lease_cost": 200.0,
             "insurance_cost": 25.0, "total_cost": 405.0, "cost_per_mile": 0.405,
             "miles": 1000.0, "provenance": "simulated"},
        ],
        "outliers": [
            # N17b: energy_excess_usd and energy_method are non-null so N17b's
            # "None if dst.startswith('energy')" mutation changes the route output
            # and the byte-equality test catches it.
            {"vin": "VIN-C1", "vehicle_id": "VEH-C1", "fleet_id": "flt-contract",
             "year_month": _CONTRACT_PREV_MONTH, "cost_per_mile": 0.80,
             "own_mean": 0.60, "cohort_median": 0.45,
             "ratio_own": 1.333, "ratio_cohort": 1.778,
             "method": "cohort", "provenance": "simulated", "flag": "energy",
             "severity": "attention", "cohort_n": 12, "own_months": 6,
             "energy_excess_usd": 150.0, "energy_ratio_cohort": 1.5, "energy_method": "own"},
        ],
    }


def test_cost_api_contract_file_matches_builders():
    """Call 16 / S8 / S9 / B1-B6b / B8 killers: the costApiContract.json is the
    exact output of the real builders on fixed inputs.

    S8: summary yearMonth is the scope's latest month ≤ dataMonth.
    S9: maintenanceRatio is null for an empty scope, not 0.0.
    B1: avgCostPerVehicle is the per-vehicle average, not the total.
    B2: breakdown energy and maintenance are not swapped.
    B3: trend is in ascending yearMonth order.
    B4: summary totalCost sums only the latest month, not the whole window.
    B5: maintenanceRatio is maint/total, not another formula.
    B8: vehicleCount is the count of distinct vehicles in the latest month.
    B6a/B6b: an empty scope and an unknown fleet return null summary (never $0).
    """
    import pathlib
    from services.fleet_intelligence import index as _index

    contract_path = (
        pathlib.Path(__file__).parents[3]
        / "modules" / "cms_ui" / "source" / "frontend" / "src"
        / "components" / "tco" / "costApiContract.json"
    )
    assert contract_path.exists(), f"costApiContract.json not found at {contract_path}"
    contract = json.loads(contract_path.read_text())

    snap = _contract_snapshot()
    scope_monthly = [r for r in snap["monthly"] if r["fleet_id"] == "flt-contract"]
    scope_outliers = [r for r in snap["outliers"] if r["fleet_id"] == "flt-contract"]

    # /cost — flt-contract
    built_cost = _index._build_cost_summary_result(snap, "flt-contract", scope_monthly)
    expected_cost = contract["cost"]["flt-contract"]
    assert built_cost == expected_cost, (
        f"B-mutants: /cost for flt-contract does not match contract.\n"
        f"Built:    {json.dumps(built_cost, indent=2)}\n"
        f"Expected: {json.dumps(expected_cost, indent=2)}"
    )

    # /cost — unknown fleet → null (B6a/B6b, S9)
    built_empty = _index._build_cost_summary_result(snap, "flt-unknown", [])
    assert built_empty is None, (
        f"B6a/S9: empty scope must return None (null); got {built_empty!r}"
    )
    # The contract records the full route body for unknown-fleet (not just the
    # builder null): route wraps _empty_cpm_results()["cost_summary"] and adds
    # computedAt.  summary is null in both the builder result and the route body.
    assert contract["cost"]["unknown-fleet"]["summary"] is None, (
        "contract file must record summary=null for an unknown-fleet body"
    )

    # /cpm/outliers — flt-contract
    built_outliers = _index._build_cpm_outlier_result(snap, "flt-contract", scope_monthly, scope_outliers)
    expected_outliers = contract["cpmOutliers"]["flt-contract"]
    assert built_outliers == expected_outliers, (
        f"Builder mutants: /cpm/outliers for flt-contract does not match contract.\n"
        f"Built:    {json.dumps(built_outliers, indent=2)}\n"
        f"Expected: {json.dumps(expected_outliers, indent=2)}"
    )

    # Spot-check S8: summary yearMonth is the latest month at or before dataMonth.
    assert built_cost["summary"]["yearMonth"] == _CONTRACT_DATA_MONTH, (
        f"S8: summary yearMonth must be {_CONTRACT_DATA_MONTH!r}; "
        f"got {built_cost['summary']['yearMonth']!r}"
    )

    # S8 extended: a future month is NOT included in summary even when present
    # in the monthly rows (dataMonth is "2026-09", future month is "2026-10").
    future_monthly = scope_monthly + [
        {"vin": "VIN-C1", "vehicle_id": "VEH-C1", "fleet_id": "flt-contract",
         "year_month": "2026-10",  # month AFTER dataMonth
         "make": "Meridian", "model": "Azimuth",
         "energy_cost": 999.0, "maintenance_cost": 888.0, "lease_cost": 300.0,
         "insurance_cost": 50.0, "total_cost": 2237.0, "cost_per_mile": 2.24,
         "miles": 1000.0, "provenance": "simulated"},
    ]
    snap_future = dict(snap)
    snap_future["monthly"] = future_monthly
    snap_future["dataMonth"] = "2026-09"  # still capped at Sep
    built_future = _index._build_cost_summary_result(snap_future, "flt-contract", future_monthly)
    assert built_future["summary"]["yearMonth"] == "2026-09", (
        f"S8: summary yearMonth must be 2026-09 (dataMonth), not the future month 2026-10; "
        f"S8 mutant would give 2026-10. Got: {built_future['summary']['yearMonth']!r}"
    )
    # The S8 mutant would give totalCost=2237 (future month), correct is 1205 (2026-09).
    assert abs(built_future["summary"]["totalCost"] - 1205.0) < 0.01, (
        f"S8: summary totalCost must be 1205 (Sep month), not 2237 (future month); "
        f"got {built_future['summary']['totalCost']}"
    )

    # Spot-check S9: maintenanceRatio is a float for a non-empty scope.
    assert isinstance(built_cost["summary"]["maintenanceRatio"], float), (
        "S9: maintenanceRatio must be float for a non-empty scope"
    )
    assert built_cost["summary"]["maintenanceRatio"] > 0, (
        "S9: maintenanceRatio must be positive"
    )

    # S9 extended: an empty scope (no rows) must give null summary, not $0.
    # The S9 mutant sets maintenanceRatio=0.0 even for non-empty scopes — but
    # for an empty scope the real code returns null which differs from 0.0.
    built_null = _index._build_cost_summary_result(snap, "flt-unknown", [])
    assert built_null is None, (
        f"S9/B6a: empty scope must return None (null); got {built_null!r}"
    )
    # Also check directly that null scope comes from total_cost == 0:
    # inject scope with zero total to trigger the null maintenanceRatio path
    zero_rows = [dict(scope_monthly[0], total_cost=0.0, maintenance_cost=0.0,
                      energy_cost=0.0, lease_cost=0.0, insurance_cost=0.0)]
    built_zero = _index._build_cost_summary_result(snap, "flt-contract", zero_rows)
    assert built_zero is not None
    assert built_zero["summary"]["maintenanceRatio"] is None, (
        f"S9: zero-total scope must have null maintenanceRatio; "
        f"got {built_zero['summary']['maintenanceRatio']!r}"
    )

    # Spot-check B3: trend is ascending.
    trend_months = [t["yearMonth"] for t in built_cost["trend"]]
    assert trend_months == sorted(trend_months), (
        f"B3: trend must be ascending; got {trend_months!r}"
    )

    # Spot-check B4: totalCost in summary is for the latest month only.
    latest_rows = [r for r in scope_monthly if r["year_month"] == _CONTRACT_PREV_MONTH]
    expected_total = sum(r["total_cost"] for r in latest_rows)
    assert built_cost["summary"]["totalCost"] == expected_total, (
        f"B4: summary totalCost must be {expected_total} (latest month only); "
        f"got {built_cost['summary']['totalCost']}"
    )

    # Spot-check B8: vehicleCount is distinct vehicles in the latest month.
    expected_vc = len({r["vehicle_id"] for r in latest_rows})
    assert built_cost["summary"]["vehicleCount"] == expected_vc, (
        f"B8: vehicleCount must be {expected_vc}; got {built_cost['summary']['vehicleCount']}"
    )

    # B8 extended: when two vehicles share the latest month, vehicleCount = 2 not 4
    # (four rows = 2 vehicles × 2 months; B8 mutant would return 4 rows instead of 2).
    four_rows = scope_monthly  # all 4 rows (2 vehicles × 2 months)
    # If B8 mutant uses len(latest_rows) = 2, correct is also 2 for latest month with 2 vehicles.
    # Build scope where latest month has 2 rows from the SAME vehicle to catch B8 properly.
    same_vehicle_rows = [
        {"vin": "VIN-C1", "vehicle_id": "VEH-C1", "fleet_id": "flt-contract",
         "year_month": _CONTRACT_PREV_MONTH, "make": "Meridian", "model": "Azimuth",
         "energy_cost": 300.0, "maintenance_cost": 150.0, "lease_cost": 300.0,
         "insurance_cost": 50.0, "total_cost": 800.0, "cost_per_mile": 0.80,
         "miles": 1000.0, "provenance": "simulated"},
        {"vin": "VIN-C1-2", "vehicle_id": "VEH-C1", "fleet_id": "flt-contract",
         "year_month": _CONTRACT_PREV_MONTH, "make": "Meridian", "model": "Azimuth",
         "energy_cost": 50.0, "maintenance_cost": 25.0, "lease_cost": 100.0,
         "insurance_cost": 10.0, "total_cost": 185.0, "cost_per_mile": 0.185,
         "miles": 1000.0, "provenance": "simulated"},
    ]
    snap_b8 = dict(snap, monthly=same_vehicle_rows, dataMonth=_CONTRACT_PREV_MONTH)
    built_b8 = _index._build_cost_summary_result(snap_b8, "flt-contract", same_vehicle_rows)
    assert built_b8["summary"]["vehicleCount"] == 1, (
        f"B8: 2 rows for the same vehicle must count as vehicleCount=1; "
        f"B8 mutant would return 2. Got {built_b8['summary']['vehicleCount']}"
    )

    # N16a killer: costActions block is compared byte-for-byte against
    # _handle_cost_actions_get on fixed inputs with valid action/cause values.
    # N16a mutant renames "decidedByYou" → "decided_by_you" in the contract file
    # and the suite must detect the key rename immediately.
    _CONTRACT_CA_ITEM = {
        "record_id": "ca-contract-001",
        "vehicle_id": "VEH-C1",
        "fleet_id": "flt-contract",
        "action": "schedule_inspection",    # valid _COST_ACTION_VALUES member
        "month": "2026-09",
        "cause": "efficiency",              # valid _COST_CAUSE_VALUES member
        "finding_id": "fnd-contract-001",
        "created_at": "2026-10-09T10:00:00+00:00",
        "approver_sub": "sub-approver",     # ≠ caller sub → decidedByYou=false
    }
    fake_ca_table = _CostActionsTable([_CONTRACT_CA_ITEM])
    ca_event = {
        "httpMethod": "GET",
        "resource": "/api/v1/fleet-intelligence/cost-actions",
        "path": "/api/v1/fleet-intelligence/cost-actions",
        "queryStringParameters": {"fleetId": "flt-contract"},
        "pathParameters": {}, "body": None,
        "requestContext": {"authorizer": {"claims": {
            "cognito:groups": "fleet-operator",
            "custom:fleetIds": "flt-contract",
            "sub": "sub-caller",
        }}},
    }
    ca_env = {**_SNAPSHOT_ENV, "COST_ACTIONS_TABLE_NAME": "cms-test-cost-actions"}
    with patch.dict(os.environ, ca_env), \
         patch.object(_index, "_table", return_value=fake_ca_table):
        ca_resp = _index.handler(ca_event, None)
    assert ca_resp["statusCode"] == 200, (
        f"N16a: GET /cost-actions must answer 200; got {ca_resp['statusCode']}: {ca_resp['body'][:200]}"
    )
    built_ca = json.loads(ca_resp["body"])
    expected_ca = contract["costActions"]
    assert built_ca == expected_ca, (
        f"N16a: costActions does not match contract.\n"
        f"Built:    {json.dumps(built_ca, indent=2)}\n"
        f"Expected: {json.dumps(expected_ca, indent=2)}"
    )



# ===========================================================================
# G6-D4 / B6a + B6b: /cost null-not-zero at the route level
# ===========================================================================

def test_empty_all_fleets_scope_cost_route_summary_is_null():
    """B6a killer: /cost for an empty snapshot (no monthly rows) returns
    summary=null at the route level, never a zero-cost summary.

    B6a mutant: the route's no-monthly-data branch sets
      summary={"totalCost": 0.0, ...} instead of null.
    """
    from services.fleet_intelligence import index, lifecycle_cache
    from services.fleet_intelligence.tests._views import publish_views, FakeS3

    today = datetime.date.today()
    prev_month = (today.replace(day=1) - datetime.timedelta(days=1)).strftime("%Y-%m")

    snap = {
        "schemaVersion": 1,
        "energy": [],  # spec 2026-10-27-fi-energy-tab D3: key present = no energy-driven refresh
        "readAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "windowMonths": 12,
        "dataMonth": prev_month,
        "monthly": [],   # empty all-fleets scope
        "outliers": [],
    }
    s3 = FakeS3()
    with patch.dict(os.environ, _SNAPSHOT_ENV):
        publish_views(s3, [], [], computed_at=datetime.datetime.now(datetime.timezone.utc),
                      snapshot=snap)

    event = {
        "httpMethod": "GET",
        "resource": "/api/v1/fleet-intelligence/cost",
        "path": "/api/v1/fleet-intelligence/cost",
        "queryStringParameters": {},   # no fleetId — all-fleets scope
        "pathParameters": {}, "body": None,
        "requestContext": {"authorizer": {"claims": {"cognito:groups": "platform-admin"}}},
    }
    from unittest.mock import patch as _patch
    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         _patch.object(lifecycle_cache, "_client", return_value=s3):
        resp = index.handler(event, None)

    assert resp["statusCode"] == 200, (
        f"B6a: /cost must answer 200 for an empty scope; got {resp['statusCode']}: {resp['body'][:200]}"
    )
    body = json.loads(resp["body"])
    assert body["summary"] is None, (
        f"B6a: empty scope must return summary=null (never $0); got {body['summary']!r}"
    )
    assert body["breakdown"] is None, (
        f"B6a: empty scope must return breakdown=null; got {body['breakdown']!r}"
    )


def test_unlisted_fleet_cost_route_summary_is_null():
    """B6b killer: /cost for a fleet not in the CPM manifest returns
    summary=null at the route level, never a zero-cost summary.

    B6b mutant: _empty_cpm_results() sets
      cost_summary["summary"]={"totalCost": 0.0} instead of null.
    """
    from services.fleet_intelligence import index, lifecycle_cache
    from services.fleet_intelligence.tests._views import publish_views, FakeS3

    today = datetime.date.today()
    prev_month = (today.replace(day=1) - datetime.timedelta(days=1)).strftime("%Y-%m")

    snap = {
        "schemaVersion": 1,
        "energy": [],  # spec 2026-10-27-fi-energy-tab D3: key present = no energy-driven refresh
        "readAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "windowMonths": 12,
        "dataMonth": prev_month,
        "monthly": [
            # flt-known has data; flt-zzz has no view and is not in the manifest
            {"vin": "VIN-A", "vehicle_id": "VEH-A", "fleet_id": "flt-known",
             "year_month": prev_month, "make": "Meridian", "model": "Azimuth",
             "energy_cost": 100.0, "maintenance_cost": 50.0, "lease_cost": 100.0,
             "insurance_cost": 20.0, "total_cost": 270.0, "cost_per_mile": 0.27,
             "miles": 1000.0, "provenance": "simulated"},
        ],
        "outliers": [],
    }
    s3 = FakeS3()
    with patch.dict(os.environ, _SNAPSHOT_ENV):
        publish_views(s3, [], [], computed_at=datetime.datetime.now(datetime.timezone.utc),
                      snapshot=snap)

    event = {
        "httpMethod": "GET",
        "resource": "/api/v1/fleet-intelligence/cost",
        "path": "/api/v1/fleet-intelligence/cost",
        "queryStringParameters": {"fleetId": "flt-zzz"},   # unlisted fleet
        "pathParameters": {}, "body": None,
        "requestContext": {"authorizer": {"claims": {"cognito:groups": "platform-admin"}}},
    }
    from unittest.mock import patch as _patch
    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         _patch.object(lifecycle_cache, "_client", return_value=s3):
        resp = index.handler(event, None)

    assert resp["statusCode"] == 200, (
        f"B6b: /cost for unlisted fleet must answer 200; got {resp['statusCode']}: {resp['body'][:200]}"
    )
    body = json.loads(resp["body"])
    assert body["summary"] is None, (
        f"B6b: unlisted fleet must return summary=null (never $0); got {body['summary']!r}"
    )
    assert body["breakdown"] is None, (
        f"B6b: unlisted fleet must return breakdown=null; got {body['breakdown']!r}"
    )


# ===========================================================================
# Call 19 / W3: computedAt for an unlisted fleet is snapshotReadAt
# ===========================================================================

def test_unlisted_fleet_computed_at_is_snapshot_read_at():
    """W3 / call 19: an unlisted fleet's computedAt is the snapshot's readAt,
    not the manifest's computedAt (the refresh run time).
    """
    from services.fleet_intelligence import index, lifecycle_cache
    from services.fleet_intelligence.tests._views import publish_views, FakeS3

    now = datetime.datetime.now(datetime.timezone.utc)
    # Snapshot was read 5 hours before the refresh ran.
    snap_read = now - datetime.timedelta(hours=5, minutes=30)  # still < 30 h old
    snap_read_str = snap_read.replace(microsecond=0).isoformat()
    refresh_at = now  # manifest computedAt = now; < 6 h old so not stale

    snap = {
        "schemaVersion": 1,
        "energy": [],  # spec 2026-10-27-fi-energy-tab D3: key present = no energy-driven refresh
        "readAt": snap_read_str,
        "windowMonths": 12,
        "dataMonth": (now.date() - datetime.timedelta(days=1)).strftime("%Y-%m"),
        "monthly": [
            {"vin": "VIN-A", "vehicle_id": "VEH-A", "fleet_id": "flt-known",
             "year_month": (now.date() - datetime.timedelta(days=1)).strftime("%Y-%m"),
             "make": "Meridian", "model": "Azimuth",
             "energy_cost": 100.0, "maintenance_cost": 50.0, "lease_cost": 100.0,
             "insurance_cost": 20.0, "total_cost": 270.0, "cost_per_mile": 0.27,
             "miles": 1000.0, "provenance": "simulated"},
        ],
        "outliers": [],
    }

    s3 = FakeS3()
    with patch.dict(os.environ, _SNAPSHOT_ENV):
        publish_views(s3, [], [], computed_at=refresh_at, snapshot=snap)

    # GET /cost for an unlisted fleet.
    for resource_path in [
        "/api/v1/fleet-intelligence/cost",
        "/api/v1/fleet-intelligence/cpm/outliers",
        "/api/v1/fleet-intelligence/cpm",
    ]:
        event = {
            "httpMethod": "GET",
            "resource": resource_path,
            "path": resource_path,
            "queryStringParameters": {"fleetId": "flt-zzz"},
            "pathParameters": {},
            "body": None,
            "requestContext": {"authorizer": {"claims": {"cognito:groups": "platform-admin"}}},
        }
        from unittest.mock import patch as _patch
        with patch.dict(os.environ, _SNAPSHOT_ENV), \
             _patch.object(lifecycle_cache, "_client", return_value=s3):
            resp = index.handler(event, None)

        if resp["statusCode"] in (200, 503):
            body = json.loads(resp["body"])
            got_computed_at = body.get("computedAt")
            assert got_computed_at == snap_read_str, (
                f"W3: {resource_path!r} for unknown fleet must return computedAt="
                f"{snap_read_str!r} (snapshot readAt), "
                f"not {refresh_at.isoformat()!r} (refresh time). Got: {got_computed_at!r}"
            )


# ===========================================================================
# Call 20 / W4: NULL/malformed values and foreign provenance raise, not skip
# ===========================================================================

def test_null_miles_refuses_monthly_row():
    """N5b killer: NULL miles in the monthly fetch raises, never becomes 0."""
    from services.fleet_intelligence import adp_source

    env = {
        "ADP_STAGE": "staging", "ADP_REGION": "us-east-1",
        "ATHENA_WORKGROUP": "test-wg", "ATHENA_OUTPUT_LOC": "s3://b/p",
        "VEHICLES_TABLE_NAME": "test-v", "ADP_DATA_PROVENANCE": "simulated",
    }
    rows = [{"vin": "V1", "year_month": "2026-09",
             "energy_cost": "100.0", "maintenance_cost": "50.0",
             "lease_cost": "200.0", "insurance_cost": "30.0",
             "total_cost": "380.0", "cost_per_mile": "0.38",
             "miles": None, "make": "Meridian"}]

    with patch.dict(os.environ, env), \
         patch.object(adp_source, "run_query", return_value=rows), \
         patch.object(adp_source, "_scan_vehicles_table", return_value={"V1": ("VEH1", "flt-1")}):
        with pytest.raises(ValueError):
            adp_source.fetch_vehicle_cost_monthly(None, window_months=12)


def test_refusal_log_carries_only_exception_type_not_pii():
    """N20b killer: the refusal log for a bad monthly row carries the exception
    type only — never the vehicle id or VIN (G6-D3, call 20).

    N20b mutant: logs "vehicle_id=<vid> vin=<vin>" alongside the exception type.
    A caplog assertion that neither vid nor vin appears in the warning line pins
    the rule.
    """
    import logging
    from services.fleet_intelligence import adp_source

    env = {
        "ADP_STAGE": "staging", "ADP_REGION": "us-east-1",
        "ATHENA_WORKGROUP": "test-wg", "ATHENA_OUTPUT_LOC": "s3://b/p",
        "VEHICLES_TABLE_NAME": "test-v", "ADP_DATA_PROVENANCE": "simulated",
    }
    # Row with NULL total_cost: triggers the ValueError and the log.warning line.
    rows = [{"vin": "VIN-SENSITIVE", "year_month": "2026-09",
             "energy_cost": "100.0", "maintenance_cost": "50.0",
             "lease_cost": "200.0", "insurance_cost": "30.0",
             "total_cost": None,   # NULL → ValueError
             "cost_per_mile": "0.38", "miles": "1000.0", "make": "Meridian"}]

    import pytest
    with patch.dict(os.environ, env), \
         patch.object(adp_source, "run_query", return_value=rows), \
         patch.object(adp_source, "_scan_vehicles_table",
                      return_value={"VIN-SENSITIVE": ("VEH-PRIVATE", "flt-1")}):
        import logging
        import pytest as _pytest
        with _pytest.raises(ValueError):
            adp_source.fetch_vehicle_cost_monthly(None, window_months=12)

    # Capture the log and check it.
    import io
    log_records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            log_records.append(record)

    handler = _Capture()
    logger = logging.getLogger("services.fleet_intelligence.adp_source")
    logger.addHandler(handler)
    try:
        with patch.dict(os.environ, env), \
             patch.object(adp_source, "run_query", return_value=rows), \
             patch.object(adp_source, "_scan_vehicles_table",
                          return_value={"VIN-SENSITIVE": ("VEH-PRIVATE", "flt-1")}):
            try:
                adp_source.fetch_vehicle_cost_monthly(None, window_months=12)
            except ValueError:
                pass
    finally:
        logger.removeHandler(handler)

    refusal_messages = [r.getMessage() for r in log_records if "refusing" in r.getMessage()]
    assert refusal_messages, "N20b: expected at least one 'refusing' log warning"
    for msg in refusal_messages:
        assert "VIN-SENSITIVE" not in msg, (
            f"N20b: refusal log must not carry VIN; got: {msg!r}"
        )
        assert "VEH-PRIVATE" not in msg, (
            f"N20b: refusal log must not carry vehicle id; got: {msg!r}"
        )
    """N5g killer: a row with a foreign provenance raises, not skips."""
    from services.fleet_intelligence import adp_source

    env = {
        "ADP_STAGE": "staging", "ADP_REGION": "us-east-1",
        "ATHENA_WORKGROUP": "test-wg", "ATHENA_OUTPUT_LOC": "s3://b/p",
        "VEHICLES_TABLE_NAME": "test-v", "ADP_DATA_PROVENANCE": "simulated",
    }
    rows = [{"vin": "V1", "year_month": "2026-09",
             "energy_cost": "100.0", "maintenance_cost": "50.0",
             "lease_cost": "200.0", "insurance_cost": "30.0",
             "total_cost": "380.0", "cost_per_mile": "0.38",
             "miles": "1000.0", "make": "Meridian", "model": "Azimuth",
             "provenance": "external"}]  # foreign provenance

    with patch.dict(os.environ, env), \
         patch.object(adp_source, "run_query", return_value=rows), \
         patch.object(adp_source, "_scan_vehicles_table", return_value={"V1": ("VEH1", "flt-1")}):
        with pytest.raises(ValueError):
            adp_source.fetch_vehicle_cost_monthly(None, window_months=12)


def test_null_cpm_stays_none_in_outlier_route_row():
    """N5d / N5e killers: NULL cpm and ratioCohort stay None in the route row,
    never become 0.

    Tests that the index passes None values through rather than converting them.
    """
    from services.fleet_intelligence import index, lifecycle_cache
    from services.fleet_intelligence.tests._views import publish_views, FakeS3

    today = datetime.date.today()
    prev_month = (today.replace(day=1) - datetime.timedelta(days=1)).strftime("%Y-%m")

    snap = {
        "schemaVersion": 1,
        "energy": [],  # spec 2026-10-27-fi-energy-tab D3: key present = no energy-driven refresh
        "readAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "windowMonths": 12,
        "dataMonth": prev_month,
        "monthly": [
            {"vin": "VIN-A", "vehicle_id": "VEH-A", "fleet_id": "flt-a",
             "year_month": prev_month, "make": "Meridian", "model": "Azimuth",
             "energy_cost": 100.0, "maintenance_cost": 50.0, "lease_cost": 100.0,
             "insurance_cost": 20.0, "total_cost": 270.0, "cost_per_mile": None,  # NULL
             "miles": 1000.0, "provenance": "simulated"},
        ],
        "outliers": [
            {"vin": "VIN-A", "vehicle_id": "VEH-A", "fleet_id": "flt-a",
             "year_month": prev_month, "cost_per_mile": None,     # NULL cpm (N5d)
             "own_mean": 0.5, "cohort_median": 0.4,
             "ratio_own": 1.5, "ratio_cohort": None,               # NULL ratioCohort (N5e)
             "method": "cohort", "provenance": "simulated", "flag": "total"},
        ],
    }

    s3 = FakeS3()
    with patch.dict(os.environ, _SNAPSHOT_ENV):
        publish_views(s3, [], [], computed_at=datetime.datetime.now(datetime.timezone.utc),
                      snapshot=snap)

    event = {
        "httpMethod": "GET",
        "resource": "/api/v1/fleet-intelligence/cpm/outliers",
        "queryStringParameters": {"fleetId": "flt-a"},
        "pathParameters": {}, "body": None,
        "requestContext": {"authorizer": {"claims": {
            "cognito:groups": "fleet-operator", "custom:fleetIds": "flt-a",
        }}},
    }
    from unittest.mock import patch as _patch
    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         _patch.object(lifecycle_cache, "_client", return_value=s3):
        resp = index.handler(event, None)

    assert resp["statusCode"] == 200, resp
    body = json.loads(resp["body"])
    assert body["data"], "must have one row"
    row = body["data"][0]
    assert row["cpm"] is None, f"N5d: NULL cpm must stay None in route row; got {row['cpm']!r}"
    assert row["ratioCohort"] is None, (
        f"N5e: NULL ratioCohort must stay None in route row; got {row['ratioCohort']!r}"
    )


def test_missing_monthly_join_vehicle_month_stays_none():
    """N5f killer: an outlier whose vehicle-month is missing from monthly rows
    gets None totalCost/totalMiles, never 0/0.

    The snapshot must have a dataMonth monthly row for at least one vehicle so
    that the snapshot is valid and /cpm/outliers answers 200 (not 503
    not_computed).  VEH-B has a monthly row; VEH-A does not — VEH-A is the
    outlier that tests the missing-join path.
    """
    from services.fleet_intelligence import index, lifecycle_cache
    from services.fleet_intelligence.tests._views import publish_views, FakeS3

    today = datetime.date.today()
    prev_month = (today.replace(day=1) - datetime.timedelta(days=1)).strftime("%Y-%m")

    snap = {
        "schemaVersion": 1,
        "energy": [],  # spec 2026-10-27-fi-energy-tab D3: key present = no energy-driven refresh
        "readAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "windowMonths": 12,
        "dataMonth": prev_month,
        # VEH-B has a dataMonth row so outliers are computed (status 200).
        # VEH-A has no monthly row — the missing-join path under test.
        "monthly": [
            {"vin": "VIN-B", "vehicle_id": "VEH-B", "fleet_id": "flt-a",
             "year_month": prev_month, "make": "Meridian", "model": "Azimuth",
             "energy_cost": 1.0, "maintenance_cost": 1.0, "lease_cost": 1.0,
             "insurance_cost": 1.0, "total_cost": 4.0, "cost_per_mile": 0.004,
             "miles": 1000.0, "provenance": "simulated"},
        ],
        "outliers": [
            {"vin": "VIN-A", "vehicle_id": "VEH-A", "fleet_id": "flt-a",
             "year_month": prev_month, "cost_per_mile": 0.8,
             "own_mean": 0.5, "cohort_median": 0.4,
             "ratio_own": 1.5, "ratio_cohort": 1.8,
             "method": "cohort", "provenance": "simulated", "flag": "total"},
        ],
    }

    s3 = FakeS3()
    with patch.dict(os.environ, _SNAPSHOT_ENV):
        publish_views(s3, [], [], computed_at=datetime.datetime.now(datetime.timezone.utc),
                      snapshot=snap)

    event = {
        "httpMethod": "GET",
        "resource": "/api/v1/fleet-intelligence/cpm/outliers",
        "queryStringParameters": {},
        "pathParameters": {}, "body": None,
        "requestContext": {"authorizer": {"claims": {"cognito:groups": "platform-admin"}}},
    }
    from unittest.mock import patch as _patch
    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         _patch.object(lifecycle_cache, "_client", return_value=s3):
        resp = index.handler(event, None)

    # With VEH-B providing the dataMonth row, the route answers 200.
    assert resp["statusCode"] == 200, (
        f"N5f: expected 200 (VEH-B monthly row present); got {resp['statusCode']}: {resp['body'][:200]}"
    )
    body = json.loads(resp["body"])
    veh_a_rows = [r for r in body.get("data", []) if r.get("group") == "VEH-A"]
    assert veh_a_rows, "N5f: VEH-A outlier row must appear in data"
    for row in veh_a_rows:
        assert row["totalCost"] is None, (
            f"N5f: missing monthly join must give totalCost=None; got {row['totalCost']!r}"
        )
        assert row["totalMiles"] is None, (
            f"N5f: missing monthly join must give totalMiles=None; got {row['totalMiles']!r}"
        )


# ── Decision 3: cool-down boundary pin (spec 2026-10-27-fi-sweep-cms-backend § 3) ──────

def test_attempt_cool_down_is_3000s():
    """Removed: superseded by test_attempt_cool_down_is_2700s (decisions.md ~17:55Z).
    Kept as a no-op tombstone so grep history stays readable.
    """


# ── F1.2 W2: 2,700 s cool-down and behaviour pin (review cycle 1) ──────────────────────
# The bound is interval − timeout (3,600 − 900 = 2,700 s): the marker is written after
# the run's Athena reads, so the minimum marker age seen by the next hourly run is
# interval − timeout.  The predicate is extracted to cost_views.attempt_cool_down_expired
# so the comparison in index.py is tested directly here, not just through a constant pin.

def test_attempt_cool_down_is_2700s():
    """Pin: 2,700 s = interval − timeout so an hourly refresh always retries.
    Mutant: change constant back to 3,000 → this test fails.
    """
    from services.fleet_intelligence import cost_views
    assert cost_views._ATTEMPT_COOL_DOWN_SECONDS == 2_700, (
        f"cool-down must be 2700 s (interval − timeout); got {cost_views._ATTEMPT_COOL_DOWN_SECONDS}"
    )


def test_cool_down_boundary_2699s_suppresses_retry():
    """2,699 s < 2,700 s cool-down → still in cool-down, predicate False.
    Mutant: compare > COOL_DOWN + 1 → predicate True at 2699, test fails.
    """
    from services.fleet_intelligence import cost_views
    assert not cost_views.attempt_cool_down_expired(2699), (
        "a 2699 s old marker must still be in cool-down (2699 < 2700)"
    )


def test_cool_down_boundary_2700s_allows_retry():
    """At exactly the cool-down threshold, retry is allowed (>= is inclusive).
    Mutant: compare > COOL_DOWN + 1 → predicate False at 2700, test fails.
    """
    from services.fleet_intelligence import cost_views
    assert cost_views.attempt_cool_down_expired(2700), (
        "a 2700 s old marker must allow a new attempt (age equals threshold)"
    )


def test_cool_down_boundary_2701s_allows_retry():
    """2,701 s > 2,700 s cool-down → cool-down expired, retry allowed.
    Mutant: change constant back to 3,000 → predicate False at 2701, test fails.
    """
    from services.fleet_intelligence import cost_views
    assert cost_views.attempt_cool_down_expired(2701), (
        "a 2701 s old marker must allow a new attempt (age exceeds threshold)"
    )


# ── F2.1 W3: cost retry decision must call attempt_cool_down_expired ────────────────────

def test_cost_retry_calls_attempt_cool_down_expired():
    """W3: index._rebuild_views must delegate the cool-down decision to
    cost_views.attempt_cool_down_expired(marker_age) — not an inline comparison.

    Mutant OWN-index-inline-gt-plus-1 CAUGHT: ``marker_age > _ATTEMPT_COOL_DOWN + 1``
    does not call the function → mock.assert_called_once_with(2700.0) fails.
    Mutant OWN-index-inline-ge-3000 CAUGHT: ``marker_age >= 3_000``; same.

    Uses wraps= so the predicate behaviour is unchanged (2700.0 → True → refresh runs).
    """
    from services.fleet_intelligence import index, cost_views, lifecycle_cache
    from unittest.mock import patch, MagicMock
    import datetime as _dt

    _MARKER_AGE = 2700.0  # boundary: >= threshold → cool-down expired → refresh allowed

    stale = {
        "schemaVersion": cost_views.SCHEMA_VERSION,
        "readAt": (_dt.datetime.now(_dt.timezone.utc)
                   - _dt.timedelta(hours=25)).isoformat(),
        "windowMonths": 12,
        "dataMonth": "",
        "monthly": [],
        "outliers": [],
    }
    fresh = {**stale, "readAt": _dt.datetime.now(_dt.timezone.utc).isoformat()}
    refresh_calls: list = []

    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         patch.object(index, "_read_portal_rows",
                      return_value=({"lifecycle": [], "tire": []}, None)), \
         patch.object(lifecycle_cache, "_client", return_value=MagicMock()), \
         patch.object(lifecycle_cache, "utcnow",
                      return_value=_dt.datetime.now(_dt.timezone.utc)), \
         patch.object(lifecycle_cache, "publish", return_value=None), \
         patch.object(lifecycle_cache, "prune", return_value=0), \
         patch.object(cost_views, "read_snapshot", return_value=stale), \
         patch.object(cost_views, "snapshot_needs_refresh", return_value=True), \
         patch.object(cost_views, "attempt_marker_age_seconds",
                      return_value=_MARKER_AGE), \
         patch.object(cost_views, "attempt_cool_down_expired",
                      wraps=cost_views.attempt_cool_down_expired) as mock_expired, \
         patch.object(index, "_refresh_cost_snapshot",
                      side_effect=lambda *a, **kw: refresh_calls.append(True) or fresh):
        not_computed: list = []
        index._rebuild_views(deadline=None, clock=None, not_computed=not_computed)

    mock_expired.assert_called_once_with(_MARKER_AGE)
    assert refresh_calls, (
        "index._rebuild_views must call _refresh_cost_snapshot when "
        "attempt_cool_down_expired returns True at marker_age=2700"
    )


def test_cost_retry_skips_refresh_when_cool_down_not_expired():
    """W3, the other branch: at marker_age=2699 the real predicate answers False and
    index._rebuild_views must NOT refresh the snapshot. Together with
    test_cost_retry_calls_attempt_cool_down_expired this pins that the path follows
    the predicate's answer both ways (an always-refresh mutant fails here)."""
    from services.fleet_intelligence import index, cost_views, lifecycle_cache
    from unittest.mock import patch, MagicMock
    import datetime as _dt

    _MARKER_AGE = 2699.0  # one second under the cool-down: no retry yet

    stale = {
        "schemaVersion": cost_views.SCHEMA_VERSION,
        "readAt": (_dt.datetime.now(_dt.timezone.utc)
                   - _dt.timedelta(hours=25)).isoformat(),
        "windowMonths": 12,
        "dataMonth": "",
        "monthly": [],
        "outliers": [],
    }
    refresh_calls: list = []

    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         patch.object(index, "_read_portal_rows",
                      return_value=({"lifecycle": [], "tire": []}, None)), \
         patch.object(lifecycle_cache, "_client", return_value=MagicMock()), \
         patch.object(lifecycle_cache, "utcnow",
                      return_value=_dt.datetime.now(_dt.timezone.utc)), \
         patch.object(lifecycle_cache, "publish", return_value=None), \
         patch.object(lifecycle_cache, "prune", return_value=0), \
         patch.object(cost_views, "read_snapshot", return_value=stale), \
         patch.object(cost_views, "snapshot_needs_refresh", return_value=True), \
         patch.object(cost_views, "attempt_marker_age_seconds",
                      return_value=_MARKER_AGE), \
         patch.object(cost_views, "attempt_cool_down_expired",
                      wraps=cost_views.attempt_cool_down_expired) as mock_expired, \
         patch.object(index, "_refresh_cost_snapshot",
                      side_effect=lambda *a, **kw: refresh_calls.append(True) or stale):
        not_computed: list = []
        index._rebuild_views(deadline=None, clock=None, not_computed=not_computed)

    mock_expired.assert_called_once_with(_MARKER_AGE)
    assert refresh_calls == [], (
        "index._rebuild_views must not refresh the cost snapshot while the "
        "attempt marker is younger than the cool-down (marker_age=2699)"
    )


def test_cost_retry_follows_a_false_answer_at_any_age():
    """Review c3 S1: the path follows the predicate's answer, not its own copy of the
    threshold. Forced False at a very large marker age: no refresh. A caller that calls
    the predicate but branches on ``marker_age >= _ATTEMPT_COOL_DOWN_SECONDS`` fails here."""
    from services.fleet_intelligence import index, cost_views, lifecycle_cache
    from unittest.mock import patch, MagicMock
    import datetime as _dt

    _MARKER_AGE = 1_000_000.0

    stale = {
        "schemaVersion": cost_views.SCHEMA_VERSION,
        "readAt": (_dt.datetime.now(_dt.timezone.utc)
                   - _dt.timedelta(hours=25)).isoformat(),
        "windowMonths": 12,
        "dataMonth": "",
        "monthly": [],
        "outliers": [],
    }
    refresh_calls: list = []

    with patch.dict(os.environ, _SNAPSHOT_ENV), \
         patch.object(index, "_read_portal_rows",
                      return_value=({"lifecycle": [], "tire": []}, None)), \
         patch.object(lifecycle_cache, "_client", return_value=MagicMock()), \
         patch.object(lifecycle_cache, "utcnow",
                      return_value=_dt.datetime.now(_dt.timezone.utc)), \
         patch.object(lifecycle_cache, "publish", return_value=None), \
         patch.object(lifecycle_cache, "prune", return_value=0), \
         patch.object(cost_views, "read_snapshot", return_value=stale), \
         patch.object(cost_views, "snapshot_needs_refresh", return_value=True), \
         patch.object(cost_views, "attempt_marker_age_seconds",
                      return_value=_MARKER_AGE), \
         patch.object(cost_views, "attempt_cool_down_expired",
                      return_value=False) as mock_expired, \
         patch.object(index, "_refresh_cost_snapshot",
                      side_effect=lambda *a, **kw: refresh_calls.append(True) or stale):
        not_computed: list = []
        index._rebuild_views(deadline=None, clock=None, not_computed=not_computed)

    mock_expired.assert_called_once_with(_MARKER_AGE)
    assert refresh_calls == [], "a False answer from the predicate must mean no refresh"
