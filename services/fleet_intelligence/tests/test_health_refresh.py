"""health_refresh — parsers, readers, views and _refresh_health_cache (spec D4/D6/D7)."""
from __future__ import annotations

import datetime
import json

import pytest

from services.fleet_intelligence import adp_source, health_refresh, lifecycle_cache
from services.fleet_intelligence.tests._views import FakeS3


# ---------------------------------------------------------------------------
# Shared fixture & helpers
# ---------------------------------------------------------------------------
@pytest.fixture
def env_vars(monkeypatch):
    monkeypatch.setenv("ADP_STAGE", "staging")
    monkeypatch.setenv("ATHENA_WORKGROUP", "fi-wg")
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", "s3://b/fleet-intelligence/")


_VID: dict = {"VIN001": "VEH-0001", "VIN002": "VEH-0002", "VIN003": "VEH-0003"}

_FAULT_ROW = {
    "vin": "VIN001", "code": "P0AA6", "fleet_id": "flt-a",
    "first_seen": "2026-01-01", "last_seen": "2026-10-01", "occurrences": "3",
    "severity_band": "attention", "system": "hv_battery", "component_id": None,
    "status": "open", "repair_ref": None, "repaired_on": None,
    "catalog_version": "1.0", "data_as_of": "2026-10-09",
    "model": "Azimuth", "model_year": "2024",
}
_PM_ROW = {
    "vin": "VIN001", "fleet_id": "flt-a", "task_code": "OIL",
    "basis": "calendar", "interval_value": "90",
    "last_done_date": "2026-09-01", "last_done_source": "dealer",
    "next_due_date": "2026-12-01", "next_due_miles": None,
    "status": "current", "data_as_of": "2026-10-09",
}


def _make_query_stub(by_table: dict):
    """run_query stub — dispatches on substring of SQL."""
    def _stub(sql, **_kw):
        for key, rows in by_table.items():
            if key in sql:
                return rows
        return []
    return _stub


# ---------------------------------------------------------------------------
# Parser tests
# ---------------------------------------------------------------------------
class TestParseFaultNulls:
    @pytest.mark.parametrize("col", [
        "vin", "code", "fleet_id", "first_seen", "last_seen",
        "occurrences", "severity_band", "system", "catalog_version", "data_as_of",
    ])
    def test_null_in_nonnullable_raises(self, col):
        with pytest.raises(ValueError):
            health_refresh.parse_fault({**_FAULT_ROW, col: None}, _VID)

    def test_repair_ref_and_repaired_on_both_or_neither(self):
        """interface.md § 4: repaired_on is non-null exactly when repair_ref is."""
        ok = health_refresh.parse_fault({**_FAULT_ROW, "repair_ref": "RO-1", "repaired_on": "2026-10-03"}, _VID)
        assert (ok["repairRef"], ok["repairedOn"]) == ("RO-1", "2026-10-03")
        for bad in ({"repair_ref": "RO-1", "repaired_on": None}, {"repair_ref": None, "repaired_on": "2026-10-03"}):
            with pytest.raises(ValueError):
                health_refresh.parse_fault({**_FAULT_ROW, **bad}, _VID)

    def test_ints_are_ints(self):
        out = health_refresh.parse_fault(_FAULT_ROW, _VID)
        assert isinstance(out["occurrences"], int) and out["occurrences"] == 3
        assert isinstance(out["modelYear"], int) and out["modelYear"] == 2024

    def test_bad_severity_band_raises(self):
        with pytest.raises(ValueError):
            health_refresh.parse_fault({**_FAULT_ROW, "severity_band": "bad"}, _VID)

    def test_bad_status_raises(self):
        with pytest.raises(ValueError):
            health_refresh.parse_fault({**_FAULT_ROW, "status": "resolved"}, _VID)



class TestParsePmBothOrNeither:
    def test_date_without_source_raises(self):
        with pytest.raises(ValueError):
            health_refresh.parse_pm({**_PM_ROW, "last_done_source": None}, _VID)

    def test_source_without_date_raises(self):
        with pytest.raises(ValueError):
            health_refresh.parse_pm({**_PM_ROW, "last_done_date": None}, _VID)

    def test_both_none_ok(self):
        out = health_refresh.parse_pm(
            {**_PM_ROW, "last_done_date": None, "last_done_source": None}, _VID)
        assert out["lastDoneDate"] is None and out["lastDoneSource"] is None

    def test_both_set_ok(self):
        out = health_refresh.parse_pm(_PM_ROW, _VID)
        assert out["lastDoneDate"] == "2026-09-01"


# ---------------------------------------------------------------------------
# read_faults / read_pm
# ---------------------------------------------------------------------------
class TestReadFaultsDuplicate:
    def test_duplicate_vin_code_raises(self, monkeypatch, env_vars):
        rows = [dict(_FAULT_ROW), dict(_FAULT_ROW)]
        monkeypatch.setattr(adp_source, "run_query",
            _make_query_stub({"vehicle_fault_status": rows, "fault_fleet_summary": []}))
        with pytest.raises(ValueError, match="duplicate"):
            health_refresh.read_faults(None, _VID)

    def test_different_code_ok(self, monkeypatch, env_vars):
        rows = [dict(_FAULT_ROW), {**_FAULT_ROW, "code": "P0B00"}]
        monkeypatch.setattr(adp_source, "run_query",
            _make_query_stub({"vehicle_fault_status": rows, "fault_fleet_summary": []}))
        faults, _ = health_refresh.read_faults(None, _VID)
        assert len(faults) == 2


class TestReadPmUrgency:
    _OVERDUE = {**_PM_ROW, "status": "overdue"}
    _CURRENT = {**_PM_ROW, "status": "current"}

    def test_more_urgent_row_wins(self, monkeypatch, env_vars):
        monkeypatch.setattr(adp_source, "run_query",
            _make_query_stub({"pm_vehicle_status": [self._CURRENT, self._OVERDUE]}))
        pm = health_refresh.read_pm(None, _VID)
        assert len(pm) == 1 and pm[0]["status"] == "overdue"

    def test_input_order_does_not_affect_winner(self, monkeypatch, env_vars):
        monkeypatch.setattr(adp_source, "run_query",
            _make_query_stub({"pm_vehicle_status": [self._OVERDUE, self._CURRENT]}))
        pm = health_refresh.read_pm(None, _VID)
        assert len(pm) == 1 and pm[0]["status"] == "overdue"


# ---------------------------------------------------------------------------
# read_health_findings helpers
# ---------------------------------------------------------------------------
class FakeDdb:
    """DynamoDB stub: pages keyed by fleet id, encoded as {_page: {N: idx}}."""

    def __init__(self, pages_per_fleet: dict):
        self._pages = {fid: list(pages) for fid, pages in pages_per_fleet.items()}

    def query(self, *, ExpressionAttributeValues, ExclusiveStartKey=None, **_kw):
        fid = ExpressionAttributeValues[":f"]["S"]
        pages = self._pages.get(fid, [[]])
        idx = int((ExclusiveStartKey or {}).get("_page", {}).get("N", "0"))
        page = pages[idx] if idx < len(pages) else []
        resp = {"Items": page}
        if idx + 1 < len(pages):
            resp["LastEvaluatedKey"] = {"_page": {"N": str(idx + 1)}}
        return resp


def _raw_finding(fid, finding_id, agent=None, exp="2099-01-01T00:00:00+00:00"):
    return {
        "finding_id": {"S": finding_id}, "fleet_id": {"S": fid},
        "agent_id": {"S": agent or health_refresh.AGENT_2}, "expires_at": {"S": exp},
        "finding_kind": {"S": "health.brake"}, "severity": {"S": "attention"},
        "computed_at": {"S": "2026-10-09T10:00:00+00:00"}, "headline": {"S": "wear"},
        "vin": {"S": "VIN001"}, "evidence": {"L": []},
    }


_FINDINGS_NOW = datetime.datetime(2026, 10, 9, 12, 0, tzinfo=datetime.timezone.utc)



# ---------------------------------------------------------------------------
# read_health_findings tests
# ---------------------------------------------------------------------------
class TestReadHealthFindings:
    def test_follows_pagination_to_end_in_order(self):
        pages = [
            [_raw_finding("flt-a", "F-1")],
            [_raw_finding("flt-a", "F-2")],
            [_raw_finding("flt-a", "F-3")],
        ]
        rows = health_refresh.read_health_findings(
            FakeDdb({"flt-a": pages}), "tbl", ["flt-a"], {}, now=_FINDINGS_NOW)
        assert len(rows) == 3
        assert [r["findingId"] for r in rows] == ["F-1", "F-2", "F-3"]

    def test_drops_other_fleet_row(self):
        wrong = {**_raw_finding("flt-b", "F-X"), "fleet_id": {"S": "flt-b"}}
        rows = health_refresh.read_health_findings(
            FakeDdb({"flt-a": [[_raw_finding("flt-a", "F-OK"), wrong]]}),
            "tbl", ["flt-a"], {}, now=_FINDINGS_NOW)
        assert len(rows) == 1 and rows[0]["findingId"] == "F-OK"

    def test_drops_other_agent(self):
        rows = health_refresh.read_health_findings(
            FakeDdb({"flt-a": [[_raw_finding("flt-a", "F-1", agent="agent-x")]]}),
            "tbl", ["flt-a"], {}, now=_FINDINGS_NOW)
        assert rows == []

    def test_drops_expired(self):
        old = _raw_finding("flt-a", "F-OLD", exp="2020-01-01T00:00:00+00:00")
        new_ = _raw_finding("flt-a", "F-NEW")
        rows = health_refresh.read_health_findings(
            FakeDdb({"flt-a": [[old, new_]]}), "tbl", ["flt-a"], {}, now=_FINDINGS_NOW)
        assert len(rows) == 1 and rows[0]["findingId"] == "F-NEW"

    def test_raises_past_page_cap(self):
        cap = health_refresh.FINDINGS_MAX_PAGES_PER_FLEET
        pages = [[_raw_finding("flt-a", f"F-{i}")] for i in range(cap + 1)]
        with pytest.raises(RuntimeError, match="page cap"):
            health_refresh.read_health_findings(
                FakeDdb({"flt-a": pages}), "tbl", ["flt-a"], {}, now=_FINDINGS_NOW)

    def test_raises_with_empty_table_name(self):
        with pytest.raises(ValueError):
            health_refresh.read_health_findings(
                FakeDdb({}), "", ["flt-a"], {}, now=_FINDINGS_NOW)


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------
class TestViews:
    _CT = "2026-10-09T12:00:00+00:00"
    _SN = staticmethod(lifecycle_cache.scope_name)

    def test_both_datasets_get_per_fleet_view_even_when_dataset_has_no_rows(self):
        # flt-a only in faults; flt-b only in summary → both must appear in both datasets.
        faults = [{"vin": "VIN001", "fleetId": "flt-a"}]
        summary = [{"fleetId": "flt-b", "code": "P0AA6"}]
        views = health_refresh.fault_group_views(
            faults, summary, self._CT, None, scope_name=self._SN)
        flt_b_fault = [v for v in views
                       if v[1].get("dataset") == "faults" and v[1].get("fleetId") == "flt-b"]
        assert len(flt_b_fault) == 1
        assert flt_b_fault[0][2]["items"] == []

    def test_exactly_16_shards_written_for_faults(self):
        views = health_refresh.fault_group_views([], [], self._CT, None, scope_name=self._SN)
        shards = [v for v in views if v[1].get("shard") is not None]
        assert len(shards) == health_refresh.VIN_SHARDS

    def test_coverage_view_present_when_managed_fleets_given(self):
        views = health_refresh.fault_group_views(
            [], [], self._CT, {"flt-a": 10}, scope_name=self._SN)
        cov = [v for v in views if v[1].get("dataset") == "coverage"]
        assert len(cov) == 1 and cov[0][2]["managedFleets"] == {"flt-a": 10}

    def test_coverage_view_absent_when_managed_fleets_none(self):
        views = health_refresh.fault_group_views([], [], self._CT, None, scope_name=self._SN)
        assert not any(v[1].get("dataset") == "coverage" for v in views)



# ---------------------------------------------------------------------------
# _refresh_health_cache helpers
# ---------------------------------------------------------------------------
def _raise(exc_cls, msg="boom"):
    """Return a callable that raises exc_cls(msg) regardless of its arguments."""
    def _fn(*a, **kw):
        raise exc_cls(msg)
    return _fn


class FakeSession:
    """boto3.session.Session stub; clients are never called (readers are patched)."""
    def client(self, service, **_kw):
        return object()


_PARSED_FAULT_A = {
    "vin": "VIN001", "vehicleId": "VEH-0001", "code": "P0AA6", "fleetId": "flt-a",
    "firstSeen": "2026-01-01", "lastSeen": "2026-10-01", "occurrences": 1,
    "severityBand": "attention", "system": "hv_battery", "componentId": None,
    "status": "open", "repairRef": None, "repairedOn": None,
    "catalogVersion": "1.0", "dataAsOf": "2026-10-09",
    "model": "Azimuth", "modelYear": 2024,
}
_PARSED_PM_A = {
    "vin": "VIN001", "vehicleId": "VEH-0001", "fleetId": "flt-a",
    "taskCode": "OIL", "basis": "calendar", "intervalValue": 90,
    "lastDoneDate": None, "lastDoneSource": None,
    "nextDueDate": None, "nextDueMiles": None,
    "status": "current", "dataAsOf": "2026-10-09",
}


@pytest.fixture
def _refresh_env(monkeypatch, env_vars):
    """Fully-patched environment for _refresh_health_cache: all readers succeed."""
    import boto3
    from services.fleet_intelligence import index, health_refresh as hr

    monkeypatch.setenv("AVX_FINDINGS_TABLE_NAME", "avx-tbl")
    fs = FakeS3()
    monkeypatch.setattr(lifecycle_cache, "_DEFAULT_CLIENT", fs)
    monkeypatch.setattr(boto3.session, "Session", FakeSession)
    monkeypatch.setattr(index, "_scan_vehicles_dedup_map",
                        lambda *a, **kw: {"VIN001": ("VEH-0001", "flt-a")})
    monkeypatch.setattr(hr, "read_faults",
                        lambda *a, **kw: ([_PARSED_FAULT_A], []))
    monkeypatch.setattr(hr, "read_pm",  lambda *a, **kw: [_PARSED_PM_A])
    monkeypatch.setattr(hr, "read_health_findings", lambda *a, **kw: [])
    monkeypatch.setattr(hr, "read_coverage", lambda *a, **kw: {"flt-a": 5})
    return fs, index, hr


# ---------------------------------------------------------------------------
# _refresh_health_cache tests
# ---------------------------------------------------------------------------
class TestRefreshHealthCache:
    def test_all_ok_returns_refreshed_and_writes_three_manifests(self, _refresh_env):
        fs, index, _ = _refresh_env
        result = index._refresh_health_cache()
        assert result["status"] == "refreshed"
        manifests = [k for _, k in fs.puts if k.endswith("manifest.json")]
        assert len(manifests) == 3

    def test_one_group_fail_status_partial_others_published(self, monkeypatch, _refresh_env):
        fs, index, hr = _refresh_env
        monkeypatch.setattr(hr, "read_faults", _raise(RuntimeError))
        result = index._refresh_health_cache()
        assert result["status"] == "partial"
        assert result["groups"]["faults"] == "failed"
        assert result["groups"]["pm"] == "ok"
        assert result["groups"]["findings"] == "ok"
        manifests = [k for _, k in fs.puts if k.endswith("manifest.json")]
        assert len(manifests) == 2


    def test_metrics_emf_printed_with_failed_1_on_partial(self, monkeypatch, _refresh_env, capsys):
        _, index, hr = _refresh_env
        monkeypatch.setattr(hr, "read_faults", _raise(RuntimeError))
        index._refresh_health_cache()
        out = capsys.readouterr().out
        emf = json.loads(out.strip().split("\n")[-1])
        assert emf.get("HealthRefreshFailed") == 1

    def test_all_groups_failing_raises_runtime_error(self, monkeypatch, _refresh_env):
        _, index, hr = _refresh_env
        for fn in ("read_faults", "read_pm", "read_health_findings"):
            monkeypatch.setattr(hr, fn, _raise(RuntimeError))
        with pytest.raises(RuntimeError):
            index._refresh_health_cache()

    def test_all_fail_message_holds_type_names_only_not_secret(self, monkeypatch, _refresh_env):
        _SECRET = "xsecretsx-must-not-appear-in-msg"
        _, index, hr = _refresh_env
        monkeypatch.setattr(hr, "read_faults", _raise(RuntimeError, _SECRET))
        monkeypatch.setattr(hr, "read_pm", _raise(ValueError, _SECRET))
        monkeypatch.setattr(hr, "read_health_findings", _raise(TypeError, _SECRET))
        with pytest.raises(RuntimeError) as exc_info:
            index._refresh_health_cache()
        msg = str(exc_info.value)
        assert "RuntimeError" in msg and "ValueError" in msg and "TypeError" in msg
        assert _SECRET not in msg

    def test_coverage_fail_still_refreshed_and_no_coverage_view_written(
        self, monkeypatch, _refresh_env
    ):
        fs, index, hr = _refresh_env
        monkeypatch.setattr(hr, "read_coverage", _raise(RuntimeError))
        result = index._refresh_health_cache()
        assert result["status"] == "refreshed"
        assert result["coverage"] == "failed"
        cov_puts = [k for _, k in fs.puts if "coverage" in k]
        assert cov_puts == []


# ---------------------------------------------------------------------------
# Round-trip tests
# ---------------------------------------------------------------------------
class TestRoundTrip:
    _FLEET_A = "flt-alpha"
    _FLEET_B = "flt-beta"
    _CLAIMS_OP_A = {
        "sub": "u-a", "cognito:groups": "fleet-operator",
        "custom:fleetIds": "flt-alpha",
    }

    def _event(self, resource, qs=None, claims=None):
        return {
            "httpMethod": "GET", "resource": resource,
            "pathParameters": {}, "body": None,
            "queryStringParameters": qs or {},
            "requestContext": {"authorizer": {
                "claims": claims or self._CLAIMS_OP_A,
            }},
        }

    def test_faults_get_returns_exactly_fleet_a_rows(self, monkeypatch, _refresh_env):
        fs, index, hr = _refresh_env
        flt_a = [
            {**_PARSED_FAULT_A, "fleetId": self._FLEET_A},
            {**_PARSED_FAULT_A, "code": "P0B00", "fleetId": self._FLEET_A},
        ]
        flt_b = [{**_PARSED_FAULT_A, "vin": "VIN003", "fleetId": self._FLEET_B}]
        monkeypatch.setattr(hr, "read_faults", lambda *a, **kw: (flt_a + flt_b, []))
        index._refresh_health_cache()
        resp = index.handler(self._event(
            "/api/v1/fleet-intelligence/faults",
            qs={"fleetId": self._FLEET_A},
        ))
        body = json.loads(resp["body"])
        assert resp["statusCode"] == 200
        assert len(body["data"]) >= 1             # non-empty before fleet check
        assert {r["fleetId"] for r in body["data"]} == {self._FLEET_A}
        assert body["total"] == 2

    def test_faults_summary_no_rows_returns_200_with_empty_data_not_unavailable(
        self, monkeypatch, _refresh_env
    ):
        fs, index, hr = _refresh_env
        from services.fleet_intelligence import groundings as gr
        monkeypatch.setattr(gr, "open_groundings_for_fleet", lambda *a, **kw: [])
        # flt-alpha has fault rows but no summary rows
        monkeypatch.setattr(hr, "read_faults",
            lambda *a, **kw: ([{**_PARSED_FAULT_A, "fleetId": self._FLEET_A}], []))
        index._refresh_health_cache()
        resp = index.handler(self._event(
            "/api/v1/fleet-intelligence/faults/summary",
            qs={"fleetId": self._FLEET_A},
        ))
        body = json.loads(resp["body"])
        assert resp["statusCode"] == 200
        assert body.get("data") == []              # empty list, not null/unavailable
        assert "unavailableReason" not in body



class TestOpenVehiclesByBand:
    """Distinct vehicles under their most severe OPEN band; the summary views carry it."""

    def test_counts_each_vehicle_once_under_its_worst_open_band(self):
        rows = [
            {**_PARSED_FAULT_A, "vin": "V1", "severityBand": "attention", "status": "open"},
            {**_PARSED_FAULT_A, "vin": "V1", "code": "X2", "severityBand": "p0", "status": "open"},
            {**_PARSED_FAULT_A, "vin": "V2", "severityBand": "soon", "status": "open"},
            {**_PARSED_FAULT_A, "vin": "V3", "severityBand": "p0", "status": "cleared"},
        ]
        assert health_refresh.open_vehicles_by_band(rows) == {"p0": 1, "attention": 0, "soon": 1, "routine": 0}

    def test_summary_views_carry_counts_for_their_own_scope(self):
        faults = [
            {**_PARSED_FAULT_A, "vin": "V1", "fleetId": "flt-a", "severityBand": "p0", "status": "open"},
            {**_PARSED_FAULT_A, "vin": "V2", "fleetId": "flt-b", "severityBand": "soon", "status": "open"},
        ]
        views = health_refresh.fault_group_views(faults, [], "2026-10-09T10:00:00+00:00", None,
                                                 scope_name=lifecycle_cache.scope_name)
        by_scope = {v[1].get("fleetId", "?"): v[2]["openVehiclesByBand"] for v in views if v[1].get("dataset") == "summary"}
        assert by_scope[None] == {"p0": 1, "attention": 0, "soon": 1, "routine": 0}
        assert by_scope["flt-a"] == {"p0": 1, "attention": 0, "soon": 0, "routine": 0}
        assert by_scope["flt-b"] == {"p0": 0, "attention": 0, "soon": 1, "routine": 0}


class TestCoveredFleetWithNoFaultRows:
    """G7F1.3 (review cycle 1 area A W2): a fleet with no fault rows anywhere gets zero band
    counts, not ``null``: the refresh read the whole source, so the true answer is zero."""

    def test_summary_band_counts_are_zero_for_a_fleet_absent_from_the_manifest(self, monkeypatch, _refresh_env):
        fs, index, hr = _refresh_env
        from services.fleet_intelligence import groundings as gr
        monkeypatch.setattr(gr, "open_groundings_for_fleet", lambda *a, **kw: [])
        monkeypatch.setattr(hr, "read_coverage", lambda *a, **kw: {"flt-a": 5, "flt-beta": 3})
        index._refresh_health_cache()
        claims = {"sub": "u-b", "cognito:groups": "fleet-operator", "custom:fleetIds": "flt-beta"}
        resp = index.handler(TestRoundTrip()._event(
            "/api/v1/fleet-intelligence/faults/summary", qs={"fleetId": "flt-beta"}, claims=claims))
        body = json.loads(resp["body"])
        assert resp["statusCode"] == 200, body
        assert body["fleetCovered"] is True
        assert body["data"] == []
        assert body["openVehiclesByBand"] == {"p0": 0, "attention": 0, "soon": 0, "routine": 0}
        # control: the fleet with rows still reads its real counts
        resp_a = index.handler(TestRoundTrip()._event(
            "/api/v1/fleet-intelligence/faults/summary", qs={"fleetId": "flt-a"},
            claims={"sub": "u-a", "cognito:groups": "fleet-operator", "custom:fleetIds": "flt-a"}))
        assert sum(json.loads(resp_a["body"])["openVehiclesByBand"].values()) >= 1

    @pytest.mark.parametrize("coverage", [{"flt-a": 5}, None], ids=["fleet-not-covered", "coverage-unknown"])
    def test_band_counts_stay_unknown_unless_the_fleet_is_covered(self, monkeypatch, _refresh_env, coverage):
        """Cycle 2 A-W1: zeros only for a covered fleet; not covered or unknown coverage → null."""
        fs, index, hr = _refresh_env
        from services.fleet_intelligence import groundings as gr
        monkeypatch.setattr(gr, "open_groundings_for_fleet", lambda *a, **kw: [])
        monkeypatch.setattr(hr, "read_coverage", lambda *a, **kw: coverage)
        index._refresh_health_cache()
        claims = {"sub": "u-b", "cognito:groups": "fleet-operator", "custom:fleetIds": "flt-beta"}
        resp = index.handler(TestRoundTrip()._event(
            "/api/v1/fleet-intelligence/faults/summary", qs={"fleetId": "flt-beta"}, claims=claims))
        body = json.loads(resp["body"])
        assert resp["statusCode"] == 200, body
        assert body["fleetCovered"] is (False if coverage else None)
        assert body["openVehiclesByBand"] is None
