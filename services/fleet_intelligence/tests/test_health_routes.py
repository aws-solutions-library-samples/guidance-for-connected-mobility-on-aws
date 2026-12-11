"""Route tests for fleet-health GET routes (task 7.1).

All tests call index.handler; index._health_views patched to (view, None).
"""
from __future__ import annotations
import datetime, json, os, shutil, subprocess, sys
from pathlib import Path
from unittest.mock import MagicMock, call, patch
import pytest
from services.fleet_intelligence import index, lifecycle_cache

_A = "flt-meridian-range-001"
_B = "flt-meridian-other-002"
_VIN_A = "MRDNAZ2024000001"
_VIN_B = "MRDNAZ2024000002"
_ADMIN = {"cognito:groups": "platform-admin"}
_OP_A = {"sub": "op-a", "cognito:groups": "fleet-operator", "custom:fleetIds": _A}
_OP_B = {"sub": "op-b", "cognito:groups": "fleet-operator", "custom:fleetIds": _B}
_OP_AB = {"sub": "op-ab", "cognito:groups": "fleet-operator",
          "custom:fleetIds": f"{_A},{_B}"}
_BASE = "/api/v1/fleet-intelligence"
_FAULTS = f"{_BASE}/faults"
_FAULTS_SUM = f"{_BASE}/faults/summary"
_VEH_FAULTS = f"{_BASE}/vehicles/{{vin}}/faults"
_HF = f"{_BASE}/health-findings"
_PM_COMP = f"{_BASE}/pm/compliance"
_PM_SCHED = f"{_BASE}/pm/schedules"
_PM_SCHED_POST = f"{_BASE}/pm/schedules"
_PM_SCHED_COMPLETE = f"{_BASE}/pm/schedules/{{id}}/complete"
_HV = "services.fleet_intelligence.index._health_views"
_GRD = "services.fleet_intelligence.index.groundings"


def _fresh_at() -> str:
    t = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1)
    return t.isoformat()


def _view(items: list, gen: str = "g") -> dict:
    return {"computed_at": _fresh_at(), "generation": gen, "items": items}


def _fault(vin: str, code: str, fleet: str, **kw) -> dict:
    row = {
        "vin": vin, "vehicleId": f"VEH-{vin[-4:]}", "code": code, "fleetId": fleet,
        "firstSeen": "2026-10-01", "lastSeen": "2026-10-08", "occurrences": 1,
        "severityBand": "attention", "system": "hv_battery", "componentId": None,
        "status": "open", "repairRef": None, "repairedOn": None,
        "catalogVersion": "1.0.0", "dataAsOf": "2026-10-08",
        "model": "Azimuth", "modelYear": 2024,
    }
    row.update(kw)
    return row


def _evt(method, resource, claims=None, qs=None, pp=None):
    return {
        "httpMethod": method, "resource": resource, "path": resource,
        "pathParameters": pp or {}, "queryStringParameters": qs or {},
        "body": None,
        "requestContext": {"authorizer": {"claims": claims or _ADMIN}},
    }


class TestFaultsGet:
    def _mixed(self):
        return _view([_fault(_VIN_A, "P0AA6", _A), _fault(_VIN_B, "P0BB7", _B)])

    def test_operator_a_sees_only_fleet_a_and_not_nothing(self):
        v = self._mixed()
        with patch(_HV, return_value=(v, None)):
            r = index.handler(_evt("GET", _FAULTS, _OP_A, {"fleetId": _A}))
        body = json.loads(r["body"])
        assert r["statusCode"] == 200
        assert body["data"], "expected non-empty data for fleet-A operator"
        assert all(row["fleetId"] == _A for row in body["data"])

    def test_operator_a_asking_b_gets_403_health_views_not_called(self):
        with patch(_HV) as hv:
            r = index.handler(_evt("GET", _FAULTS, _OP_A, {"fleetId": _B}))
        assert r["statusCode"] == 403
        hv.assert_not_called()

    def test_scoped_caller_no_fleetid_gets_403(self):
        with patch(_HV) as hv:
            r = index.handler(_evt("GET", _FAULTS, _OP_A))
        assert r["statusCode"] == 403
        hv.assert_not_called()

    def test_admin_no_fleetid_calls_health_views_fleet_id_none(self):
        with patch(_HV, return_value=(_view([]), None)) as hv:
            r = index.handler(_evt("GET", _FAULTS, _ADMIN))
        assert r["statusCode"] == 200
        hv.assert_called_once_with("faults", "faults", fleet_id=None)

    def test_view_unavailable_stale_gives_200_data_null(self):
        exc = lifecycle_cache.ViewUnavailable("stale", "2026-10-01T00:00:00+00:00")
        with patch(_HV, side_effect=exc):
            r = index.handler(_evt("GET", _FAULTS, _ADMIN))
        body = json.loads(r["body"])
        assert r["statusCode"] == 200
        assert body["data"] is None
        assert body["unavailableReason"] == "stale"

    def test_two_fleet_op_faults_fleetid_a_no_b_rows(self):
        """C1: two-fleet operator (A+B) requesting fleetId=A must get only fleet-A rows."""
        v = self._mixed()
        with patch(_HV, return_value=(v, None)):
            r = index.handler(_evt("GET", _FAULTS, _OP_AB, {"fleetId": _A}))
        body = json.loads(r["body"])
        assert r["statusCode"] == 200
        assert body["data"], "expected non-empty data for fleet A"
        assert all(row["fleetId"] == _A for row in body["data"]), "only fleet-A rows expected"
        assert not any(row["fleetId"] == _B for row in body["data"]), "no fleet-B rows allowed"



# ---------------------------------------------------------------------------
# Group 2: GET /faults/summary — portal-wide admin; groundings per fleet
# ---------------------------------------------------------------------------
def _sum_row(fleet: str, code: str) -> dict:
    return {
        "fleetId": fleet, "code": code, "severityBand": "attention",
        "vehiclesOpen": 2, "vehiclesCleared": 0,
        "firstSeenFleet": "2026-10-01", "lastSeenFleet": "2026-10-08",
        "dataAsOf": "2026-10-08",
    }


def _grounding(vid: str, fleet: str, codes: list) -> dict:
    return {"vehicleId": vid, "fleetId": fleet, "reason": "fault",
            "faultCodes": codes, "returnedAt": None}


class TestFaultsSummary:
    def _sum_view(self):
        return _view([_sum_row(_A, "P0AA6"), _sum_row(_B, "P1B0F")])

    def test_open_groundings_called_once_per_distinct_fleet(self):
        v = self._sum_view()
        with patch(_HV, return_value=(v, None)):
            with patch(_GRD) as grd:
                grd.open_groundings_for_fleet.return_value = []
                r = index.handler(_evt("GET", _FAULTS_SUM, _ADMIN))
        assert r["statusCode"] == 200
        fleets_queried = sorted(
            c.args[2] for c in grd.open_groundings_for_fleet.call_args_list
        )
        assert fleets_queried == sorted([_A, _B])
        assert grd.open_groundings_for_fleet.call_count == 2

    def test_vehicles_grounded_counts_open_fault_groundings_for_fleet_and_code(self):
        v = self._sum_view()
        g_a = _grounding("VEH-0001", _A, ["P0AA6"])

        def _open(table_fn, gt, fid):
            return [g_a] if fid == _A else []

        with patch(_HV, return_value=(v, None)):
            with patch(_GRD) as grd:
                grd.open_groundings_for_fleet.side_effect = _open
                r = index.handler(_evt("GET", _FAULTS_SUM, _ADMIN))
        body = json.loads(r["body"])
        assert r["statusCode"] == 200
        by_fleet = {row["fleetId"]: row for row in body["data"]}
        assert by_fleet[_A]["vehiclesGrounded"] == 1  # one grounding for P0AA6
        assert by_fleet[_B]["vehiclesGrounded"] == 0   # no groundings

    def test_two_fleet_op_summary_fleetid_a_no_b_rows(self):
        """C1: two-fleet operator (A+B) requesting fleetId=A sees only fleet-A summary rows."""
        v = self._sum_view()
        with patch(_HV, return_value=(v, None)):
            with patch(_GRD) as grd:
                grd.open_groundings_for_fleet.return_value = []
                r = index.handler(_evt("GET", _FAULTS_SUM, _OP_AB, {"fleetId": _A}))
        body = json.loads(r["body"])
        assert r["statusCode"] == 200
        assert all(row["fleetId"] == _A for row in body["data"]), "only fleet-A rows expected"
        assert not any(row["fleetId"] == _B for row in body["data"]), "no fleet-B rows allowed"


# ---------------------------------------------------------------------------
# Group 3: GET /vehicles/{vin}/faults
# ---------------------------------------------------------------------------
def _reg_row(vin: str = _VIN_A, fleet: str = _A) -> dict:
    return {"vehicleId": f"VEH-{vin[-4:]}", "vin": vin, "fleetId": fleet}


class TestVehicleFaults:
    def _shard_view(self, vin: str = _VIN_A, fleet: str = _A) -> dict:
        return _view([_fault(vin, "P0AA6", fleet)])

    def test_blank_fleetid_returns_400_resolve_vehicle_not_called(self):
        with patch(_GRD) as grd:
            r = index.handler(
                _evt("GET", _VEH_FAULTS, _OP_A,
                     qs={"fleetId": "  "}, pp={"vin": _VIN_A})
            )
        assert r["statusCode"] == 400
        grd.resolve_vehicle.assert_not_called()

    def test_registry_fleet_a_caller_op_b_gets_403_no_view_read(self):
        with patch(_GRD) as grd, patch(_HV) as hv:
            grd.resolve_vehicle.return_value = (_reg_row(_VIN_A, _A), None)
            r = index.handler(
                _evt("GET", _VEH_FAULTS, _OP_B,
                     qs={"fleetId": _A}, pp={"vin": _VIN_A})
            )
        assert r["statusCode"] == 403
        hv.assert_not_called()

    def test_fleetid_not_matching_registry_fleet_gets_403(self):
        with patch(_GRD) as grd, patch(_HV) as hv:
            grd.resolve_vehicle.return_value = (_reg_row(_VIN_A, _A), None)
            # caller is op_a (has fleet A), registry says A, but qs says B
            r = index.handler(
                _evt("GET", _VEH_FAULTS, _OP_A,
                     qs={"fleetId": _B}, pp={"vin": _VIN_A})
            )
        assert r["statusCode"] == 403
        hv.assert_not_called()

    def test_shard_read_uses_health_refresh_vin_shard(self):
        from services.fleet_intelligence import health_refresh
        expected_shard = health_refresh.vin_shard(_VIN_A)
        v = self._shard_view()
        with patch(_GRD) as grd, patch(_HV, return_value=(v, None)) as hv:
            grd.resolve_vehicle.return_value = (_reg_row(_VIN_A, _A), None)
            r = index.handler(
                _evt("GET", _VEH_FAULTS, _OP_A, pp={"vin": _VIN_A})
            )
        assert r["statusCode"] == 200
        hv.assert_called_once_with("faults", "faults", shard=expected_shard)

    def test_row_under_another_fleet_not_returned(self):
        # shard view has only a fleet-B row; caller is op_a (fleet A)
        v = _view([_fault(_VIN_A, "P0AA6", _B)])
        with patch(_GRD) as grd, patch(_HV, return_value=(v, None)):
            grd.resolve_vehicle.return_value = (_reg_row(_VIN_A, _A), None)
            r = index.handler(
                _evt("GET", _VEH_FAULTS, _OP_A, pp={"vin": _VIN_A})
            )
        assert r["statusCode"] == 404



# ---------------------------------------------------------------------------
# Group 4: health-findings, pm/compliance, pm/schedules
# ---------------------------------------------------------------------------
def _finding(fid: str, fleet: str, kind: str = "tire", severity: str = "attention") -> dict:
    return {
        "findingId": fid, "vin": _VIN_A, "vehicleId": "VEH-0001",
        "fleetId": fleet, "kind": kind, "severity": severity,
        "agentId": "agent-1", "computedAt": _fresh_at(),
        "expiresAt": None, "headline": "Test finding", "evidence": [],
    }


def _pm_row(vin: str, fleet: str, task: str = "TIRE_ROTATION",
            status: str = "current") -> dict:
    return {
        "vin": vin, "vehicleId": f"VEH-{vin[-4:]}", "fleetId": fleet,
        "taskCode": task, "basis": "calendar", "intervalValue": 90,
        "lastDoneDate": "2026-09-01", "lastDoneSource": "manual",
        "nextDueDate": "2026-11-29", "nextDueMiles": None,
        "status": status, "dataAsOf": "2026-10-08",
    }


class TestHealthFindings:
    def test_fleet_scoped_operator_sees_only_own_fleet(self):
        v = _view([_finding("F1", _A), _finding("F2", _B)])
        with patch(_HV, return_value=(v, None)):
            r = index.handler(_evt("GET", _HF, _OP_A, {"fleetId": _A}))
        body = json.loads(r["body"])
        assert r["statusCode"] == 200
        assert all(f["fleetId"] == _A for f in body["data"])

    def test_kind_filter_passed_through(self):
        v = _view([_finding("F1", _A, kind="tire"),
                   _finding("F2", _A, kind="recall")])
        with patch(_HV, return_value=(v, None)):
            r = index.handler(_evt("GET", _HF, _OP_A,
                                   {"fleetId": _A, "kind": "tire"}))
        body = json.loads(r["body"])
        assert r["statusCode"] == 200
        assert all(f["kind"] == "tire" for f in body["data"])


class TestPMComplianceSchedules:
    def test_pm_compliance_fleet_scoped(self):
        v = _view([_pm_row(_VIN_A, _A), _pm_row(_VIN_B, _B)])
        with patch(_HV, return_value=(v, None)):
            r = index.handler(_evt("GET", _PM_COMP, _OP_A, {"fleetId": _A}))
        body = json.loads(r["body"])
        assert r["statusCode"] == 200
        assert all(row["fleetId"] == _A for row in body["data"])

    def test_pm_schedules_returns_same_as_compliance(self):
        """GET /pm/schedules delegates to _handle_pm_compliance (G7-D6)."""
        v = _view([_pm_row(_VIN_A, _A)])
        with patch(_HV, return_value=(v, None)):
            r_comp = index.handler(_evt("GET", _PM_COMP, _ADMIN))
            r_sched = index.handler(_evt("GET", _PM_SCHED, _ADMIN))
        # Same structure; data may vary by timestamp jitter but statusCode matches
        assert r_comp["statusCode"] == r_sched["statusCode"] == 200
        body_c = json.loads(r_comp["body"])
        body_s = json.loads(r_sched["body"])
        assert [row["vin"] for row in body_c["data"]] == \
               [row["vin"] for row in body_s["data"]]

    def test_taskcode_filter_passed_through(self):
        v = _view([_pm_row(_VIN_A, _A, task="TIRE_ROTATION"),
                   _pm_row(_VIN_B, _A, task="OIL_CHANGE")])
        with patch(_HV, return_value=(v, None)):
            r = index.handler(_evt("GET", _PM_COMP, _ADMIN,
                                   {"taskCode": "TIRE_ROTATION"}))
        body = json.loads(r["body"])
        assert r["statusCode"] == 200
        assert all(row["taskCode"] == "TIRE_ROTATION" for row in body["data"])

    def test_unknown_query_param_window_start_ignored_returns_200(self):
        v = _view([_pm_row(_VIN_A, _A)])
        with patch(_HV, return_value=(v, None)):
            r = index.handler(_evt("GET", _PM_COMP, _ADMIN,
                                   {"windowStart": "NOT-A-DATE"}))
        assert r["statusCode"] == 200



# ---------------------------------------------------------------------------
# Group 5: Retired POST /pm/schedules endpoints — 410, _table never called
# ---------------------------------------------------------------------------
class TestRetiredPMSchedules:
    @pytest.mark.parametrize("resource", [_PM_SCHED_POST, _PM_SCHED_COMPLETE])
    def test_post_returns_410_table_never_called(self, resource):
        with patch("services.fleet_intelligence.index._table") as tbl:
            r = index.handler(_evt("POST", resource, _ADMIN))
        assert r["statusCode"] == 410
        tbl.assert_not_called()

    @pytest.mark.parametrize("resource", [_PM_SCHED_POST, _PM_SCHED_COMPLETE])
    def test_post_returns_410_even_for_platform_admin(self, resource):
        with patch("services.fleet_intelligence.index._table") as tbl:
            r = index.handler(_evt("POST", resource, _ADMIN))
        assert r["statusCode"] == 410
        tbl.assert_not_called()


# ---------------------------------------------------------------------------
# Group 6: Flat Lambda layout — every fallback module is bound on index
# ---------------------------------------------------------------------------
_SRC_PKG = Path(__file__).resolve().parent.parent


class TestFlatLambdaLayout:
    def test_recall_health_refresh_pm_plans_bound_in_flat_import(self, tmp_path):
        """Copy fleet_intelligence (no tests) to tmp_path; import index flat;
        verify all fallback modules that were added in G7 spec are attributes."""
        dst = tmp_path / "fi_flat"
        shutil.copytree(
            _SRC_PKG, dst,
            ignore=shutil.ignore_patterns("tests", "__pycache__", "*.pyc"),
        )
        env = {k: v for k, v in os.environ.items()
               if k not in {"AWS_PROFILE", "AWS_ACCESS_KEY_ID",
                             "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"}}
        env["AWS_ENDPOINT_URL"] = "http://127.0.0.1:1"
        script = (
            "import sys; sys.path.insert(0, r'" + str(dst) + "'); "
            "import index; "
            "print(hasattr(index,'recall_source'),"
            "hasattr(index,'health_source'),"
            "hasattr(index,'health_refresh'),"
            "hasattr(index,'pm_plans'))"
        )
        result = subprocess.run(
            [sys.executable, "-c", script],
            env=env, capture_output=True, text=True,
        )
        assert result.returncode == 0, (
            f"flat import failed:\nstdout={result.stdout}\nstderr={result.stderr}"
        )
        assert result.stdout.strip() == "True True True True"
