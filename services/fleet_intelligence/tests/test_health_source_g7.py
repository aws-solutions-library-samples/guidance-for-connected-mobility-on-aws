"""Group 7 (task 7.1) tests for health_source beyond the Group 1 red tests.

Spec: AVX `.kiro/specs/2026-10-05-fi-fleet-health-stage-d/` D4, D6, D7, D9;
design `group7-notes.md` G7-D1..D8. Each scope test asserts a NON-empty result first, so
a filter that drops everything can't pass as "only fleet A".
"""
from __future__ import annotations

import datetime
import json

import pytest

from services.fleet_intelligence import health_source as hs

_NOW = datetime.datetime(2026, 10, 9, 12, 0, tzinfo=datetime.timezone.utc)
_FRESH = "2026-10-09T11:00:00+00:00"
_A = "flt-a"
_B = "flt-b"
_ADMIN = {"cognito:groups": "platform-admin"}
_OP_A = {"sub": "s-a", "cognito:groups": "fleet-operator", "custom:fleetIds": _A}
_GUEST_A = {"sub": "s-g", "cognito:groups": "fleet-guest", "custom:fleetIds": _A}
_ENGINEER = {"cognito:groups": "product-engineer"}
_CS = {"cognito:groups": "connected-services"}


def _body(resp):
    return resp["statusCode"], json.loads(resp["body"])


def _fault(vin, code, fleet, band="attention", last="2026-10-01", **kw):
    row = {
        "vin": vin, "vehicleId": f"VEH-{vin[-4:]}", "code": code, "fleetId": fleet,
        "firstSeen": "2026-09-01", "lastSeen": last, "occurrences": 1, "severityBand": band,
        "system": "hv_battery", "componentId": None, "status": "open", "repairRef": None,
        "repairedOn": None, "catalogVersion": "1.0.0", "dataAsOf": "2026-10-09",
        "model": "Azimuth", "modelYear": 2024,
    }
    row.update(kw)
    return row


def _view(items, generation="g1", computed_at=_FRESH):
    return {"computed_at": computed_at, "generation": generation, "provenance": "generated", "items": items}


_MIXED = _view([
    _fault("MRD0000000000001A", "P0AA6", _A, band="p0", last="2026-10-02"),
    _fault("MRD0000000000002A", "P1A0F", _A, band="attention", last="2026-10-05"),
    _fault("MRD0000000000003A", "P1A0F", _A, band="attention", last="2026-10-07"),
    _fault("MRD0000000000004B", "P0AA6", _B, band="p0", last="2026-10-08"),
    _fault("MRD0000000000005A", "U0073", _A, band="soon", last="2026-10-08", model="Vela", modelYear=2023),
])


class TestFaultsScope:
    def test_operator_sees_only_own_fleet_and_not_nothing(self):
        status, body = _body(hs.get_faults(_OP_A, _A, _MIXED, now_utc=_NOW))
        assert status == 200
        assert len(body["data"]) == 4 and body["total"] == 4
        assert {r["fleetId"] for r in body["data"]} == {_A}

    def test_cross_fleet_portal_wide_sees_both(self):
        _, body = _body(hs.get_faults(_ADMIN, None, _MIXED, now_utc=_NOW))
        assert {r["fleetId"] for r in body["data"]} == {_A, _B}

    @pytest.mark.parametrize("claims", [_ENGINEER, _CS, {}])
    def test_maker_and_groupless_callers_refused_on_every_route(self, claims):
        for resp in (
            hs.get_faults(claims, _A, _MIXED, now_utc=_NOW),
            hs.get_faults_summary(claims, _A, _view([]), now_utc=_NOW),
            hs.get_vehicle_faults(claims, _A, "MRD0000000000001A", _MIXED, now_utc=_NOW),
            hs.get_health_findings(claims, _A, _view([]), now_utc=_NOW),
            hs.get_pm_compliance(claims, _A, _view([]), now_utc=_NOW),
        ):
            assert resp["statusCode"] == 403

    def test_guest_of_other_fleet_refused_on_pm_and_findings(self):
        assert hs.get_pm_compliance(_GUEST_A, _B, _view([]), now_utc=_NOW)["statusCode"] == 403
        assert hs.get_health_findings(_GUEST_A, _B, _view([]), now_utc=_NOW)["statusCode"] == 403


class TestFaultsOrderingPagingFilters:
    def test_most_severe_first_then_latest_sighting(self):
        _, body = _body(hs.get_faults(_ADMIN, _A, _MIXED, now_utc=_NOW))
        assert [r["vin"] for r in body["data"]] == [
            "MRD0000000000001A", "MRD0000000000003A", "MRD0000000000002A", "MRD0000000000005A",
        ]

    def test_pages_cover_every_row_once(self):
        seen, token, pages = [], None, 0
        while True:
            _, body = _body(hs.get_faults(_ADMIN, None, _MIXED, limit=2, page_token=token, now_utc=_NOW))
            seen += [(r["vin"], r["code"]) for r in body["data"]]
            pages += 1
            token = body.get("nextPageToken")
            if token is None:
                break
        assert pages == 3 and len(seen) == 5 and len(set(seen)) == 5

    def test_token_from_another_refresh_is_400(self):
        _, body = _body(hs.get_faults(_ADMIN, None, _MIXED, limit=2, now_utc=_NOW))
        other = {**_MIXED, "generation": "g2"}
        assert hs.get_faults(_ADMIN, None, other, page_token=body["nextPageToken"], now_utc=_NOW)["statusCode"] == 400

    @pytest.mark.parametrize("kw", [
        {"page_token": "!!notbase64"}, {"limit": 0}, {"limit": 501}, {"limit": "abc"},
        {"limit": True}, {"code": "p0aa6"}, {"severity": "critical"}, {"status": "closed"},
        {"model_year": "24"}, {"model": "<script>"},
    ])
    def test_bad_parameter_is_400(self, kw):
        assert hs.get_faults(_ADMIN, _A, _MIXED, now_utc=_NOW, **kw)["statusCode"] == 400

    def test_filters_apply(self):
        _, body = _body(hs.get_faults(_ADMIN, _A, _MIXED, code="P1A0F", now_utc=_NOW))
        assert {r["code"] for r in body["data"]} == {"P1A0F"} and body["total"] == 2
        _, body = _body(hs.get_faults(_ADMIN, _A, _MIXED, model="Vela", model_year="2023", now_utc=_NOW))
        assert [r["vin"] for r in body["data"]] == ["MRD0000000000005A"]

    def test_coverage_says_whether_fleet_is_in_adp(self):
        cov = {"managedFleets": {_A: 3}}
        _, body = _body(hs.get_faults(_ADMIN, _A, _MIXED, coverage=cov, now_utc=_NOW))
        assert (body["fleetCovered"], body["managedVehicles"]) == (True, 3)
        _, body = _body(hs.get_faults(_ADMIN, _B, _MIXED, coverage=cov, now_utc=_NOW))
        assert (body["fleetCovered"], body["managedVehicles"]) == (False, 0)
        _, body = _body(hs.get_faults(_ADMIN, _A, _MIXED, now_utc=_NOW))
        assert body["fleetCovered"] is None

    def test_unreadable_timestamp_never_echoed(self):
        _, body = _body(hs.get_faults(_ADMIN, _A, {"computed_at": "<b>x</b>", "items": []}, now_utc=_NOW))
        assert body["data"] is None and body["lastComputedAt"] is None



class TestSummaryAndVehicle:
    _SUMMARY = _view([
        {"fleetId": _A, "code": "P0AA6", "severityBand": "p0", "vehiclesOpen": 2,
         "vehiclesCleared": 0, "firstSeenFleet": "2026-09-01", "lastSeenFleet": "2026-10-02",
         "dataAsOf": "2026-10-09"},
        {"fleetId": _B, "code": "P0AA6", "severityBand": "p0", "vehiclesOpen": 1,
         "vehiclesCleared": 0, "firstSeenFleet": "2026-09-01", "lastSeenFleet": "2026-10-08",
         "dataAsOf": "2026-10-09"},
    ])
    _GROUNDINGS = [
        {"vehicleId": "V1", "fleetId": _A, "reason": "fault", "faultCodes": ["P0AA6"]},
        {"vehicleId": "V1", "fleetId": _A, "reason": "fault", "faultCodes": ["P0AA6", "P0A80"]},
        {"vehicleId": "V2", "fleetId": _A, "reason": "fault", "faultCodes": ["P0AA6"],
         "returnedAt": "2026-10-08T00:00:00+00:00"},
        {"vehicleId": "V3", "fleetId": _B, "reason": "fault", "faultCodes": ["P0AA6"]},
        {"vehicleId": "V4", "fleetId": _A, "campaignId": "MRD-2026-004"},
    ]

    def test_grounded_counts_open_fault_groundings_per_fleet_and_code(self):
        _, body = _body(hs.get_faults_summary(_OP_A, _A, self._SUMMARY, self._GROUNDINGS, now_utc=_NOW))
        assert [(r["fleetId"], r["vehiclesGrounded"]) for r in body["data"]] == [(_A, 1)]
        assert body["groundedVehicles"] == 2  # V1 (fault) and V4 (recall); V2 returned

    def test_cross_fleet_summary_counts_each_fleet_separately(self):
        _, body = _body(hs.get_faults_summary(_ADMIN, None, self._SUMMARY, self._GROUNDINGS, now_utc=_NOW))
        assert sorted((r["fleetId"], r["vehiclesGrounded"]) for r in body["data"]) == [(_A, 1), (_B, 1)]
        # G7-D16: a cross-fleet read can't list every fleet's groundings, so the total is unknown.
        assert body["groundedVehicles"] is None

    def test_vehicle_rows_held_under_another_fleet_are_hidden(self):
        moved = _view([_fault("MRD0000000000001A", "P0AA6", _B)])
        assert hs.get_vehicle_faults(_ADMIN, _A, "MRD0000000000001A", moved, now_utc=_NOW)["statusCode"] == 404
        status, body = _body(hs.get_vehicle_faults(_ADMIN, _A, "MRD0000000000001A", _MIXED, now_utc=_NOW))
        assert status == 200 and [r["code"] for r in body["data"]] == ["P0AA6"]
        assert "vin" not in body["data"][0] and "fleetId" not in body["data"][0]


class TestHealthFindingsAndPm:
    _FINDINGS = _view([
        {"findingId": "f1", "vin": "V1", "fleetId": _A, "kind": "brakes", "severity": "attention",
         "agentId": "agent-2-vehicle-health", "computedAt": "2026-10-09T02:10:00+00:00"},
        {"findingId": "f2", "vin": "V2", "fleetId": _A, "kind": "battery", "severity": "routine",
         "agentId": "agent-2-vehicle-health", "computedAt": "2026-10-09T02:20:00+00:00"},
        {"findingId": "f3", "vin": "V3", "fleetId": _B, "kind": "brakes", "severity": "attention",
         "agentId": "agent-2-vehicle-health", "computedAt": "2026-10-09T02:30:00+00:00"},
    ])

    def test_findings_summary_and_filter_are_scoped(self):
        _, body = _body(hs.get_health_findings(_OP_A, _A, self._FINDINGS, severity="attention", now_utc=_NOW))
        assert body["summary"] == {"p0": 0, "attention": 1, "soon": 0, "routine": 1, "informational": 0}
        assert body["byKind"] == {"battery": 1, "brakes": 1}
        assert [r["findingId"] for r in body["data"]] == ["f1"]

    _PM = _view([
        {"vin": "V1", "vehicleId": "VEH-1", "fleetId": _A, "taskCode": "TIRE_ROTATION",
         "status": "overdue", "nextDueDate": "2026-09-01", "dataAsOf": "2026-10-09"},
        {"vin": "V1", "vehicleId": "VEH-1", "fleetId": _A, "taskCode": "CABIN_FILTER",
         "status": "no_history", "nextDueDate": None, "dataAsOf": "2026-10-09"},
        {"vin": "V2", "vehicleId": "VEH-2", "fleetId": _A, "taskCode": "TIRE_ROTATION",
         "status": "current", "nextDueDate": "2027-01-01", "dataAsOf": "2026-10-09"},
        {"vin": "V3", "vehicleId": "VEH-3", "fleetId": _B, "taskCode": "TIRE_ROTATION",
         "status": "overdue", "nextDueDate": "2026-08-01", "dataAsOf": "2026-10-09"},
    ])

    def test_no_history_is_not_overdue_and_counts_are_scoped(self):
        _, body = _body(hs.get_pm_compliance(_OP_A, _A, self._PM, now_utc=_NOW))
        assert body["summary"]["byStatus"] == {"overdue": 1, "due": 0, "current": 1, "no_history": 1}
        assert body["summary"]["byTask"]["CABIN_FILTER"]["no_history"] == 1
        assert body["summary"]["byTask"]["CABIN_FILTER"]["overdue"] == 0
        assert [r["status"] for r in body["data"]] == ["overdue", "no_history", "current"]

    def test_pm_filters_and_bad_values(self):
        _, body = _body(hs.get_pm_compliance(_ADMIN, None, self._PM, status="overdue", now_utc=_NOW))
        assert sorted(r["vin"] for r in body["data"]) == ["V1", "V3"]
        assert hs.get_pm_compliance(_ADMIN, None, self._PM, task_code="OIL", now_utc=_NOW)["statusCode"] == 400

    def test_stale_pm_view_is_unavailable_not_empty(self):
        stale = {**self._PM, "computed_at": "2026-10-08T09:00:00+00:00"}
        _, body = _body(hs.get_pm_compliance(_ADMIN, _A, stale, now_utc=_NOW))
        assert body["data"] is None and body["unavailableReason"] == "stale"


class TestFaultRepairBlockers:
    """G7-D8: every code on the open fault groundings needs a repair dated on or after its
    latest sighting, read from a fresh view."""

    _VIN = "MRD0000000000001A"

    def _cache(self, **kw):
        row = _fault(self._VIN, "P0AA6", _A, band="p0", last="2026-10-02",
                     repairRef="RO-1", repairedOn="2026-10-03", status="cleared")
        row.update(kw)
        return _view([row])

    def test_repaired_after_last_sighting_passes(self):
        assert hs.fault_repair_blockers(self._VIN, ["P0AA6"], self._cache(), now_utc=_NOW) == (None, [])

    def test_same_day_repair_counts(self):
        cache = self._cache(repairedOn="2026-10-02")
        assert hs.fault_repair_blockers(self._VIN, ["P0AA6"], cache, now_utc=_NOW) == (None, [])

    def test_cleared_without_a_repair_is_refused(self):
        cache = self._cache(repairRef=None, repairedOn=None)
        assert hs.fault_repair_blockers(self._VIN, ["P0AA6"], cache, now_utc=_NOW) == ("fault_not_repaired", ["P0AA6"])

    def test_repair_date_without_a_repair_record_is_refused(self):
        """A repairedOn with no repairRef is not a repair (G7-D8 mutation R1)."""
        cache = self._cache(repairRef=None)
        assert hs.fault_repair_blockers(self._VIN, ["P0AA6"], cache, now_utc=_NOW) == ("fault_not_repaired", ["P0AA6"])
        cache = self._cache(repairRef="   ")
        assert hs.fault_repair_blockers(self._VIN, ["P0AA6"], cache, now_utc=_NOW) == ("fault_not_repaired", ["P0AA6"])

    def test_repair_older_than_latest_sighting_is_refused(self):
        cache = self._cache(lastSeen="2026-10-05")
        assert hs.fault_repair_blockers(self._VIN, ["P0AA6"], cache, now_utc=_NOW) == ("fault_not_repaired", ["P0AA6"])

    def test_stale_view_is_refused(self):
        cache = {**self._cache(), "computed_at": "2026-10-08T10:00:00+00:00"}
        assert hs.fault_repair_blockers(self._VIN, ["P0AA6"], cache, now_utc=_NOW)[0] == "health_cache_unavailable"

    def test_missing_row_is_refused(self):
        assert hs.fault_repair_blockers(self._VIN, ["P0A80"], self._cache(), now_utc=_NOW) == ("fault_not_repaired", ["P0A80"])

    def test_old_data_as_of_is_refused(self):
        cache = self._cache(dataAsOf="2026-10-07")
        assert hs.fault_repair_blockers(self._VIN, ["P0AA6"], cache, now_utc=_NOW)[0] == "health_cache_unavailable"

    def test_duplicate_rows_for_a_code_are_refused(self):
        cache = self._cache()
        cache["items"].append(dict(cache["items"][0]))
        assert hs.fault_repair_blockers(self._VIN, ["P0AA6"], cache, now_utc=_NOW)[0] == "health_cache_unavailable"

    def test_names_only_the_unrepaired_codes(self):
        cache = self._cache()
        cache["items"].append(_fault(self._VIN, "P0A80", _A, band="p0", last="2026-10-02"))
        assert hs.fault_repair_blockers(self._VIN, ["P0A80", "P0AA6"], cache, now_utc=_NOW) == ("fault_not_repaired", ["P0A80"])
        assert hs.fault_not_repaired_message(["P0A80"]) == "No repair is recorded for P0A80 yet."

    def test_another_vehicles_repair_does_not_count(self):
        cache = _view([_fault("MRD0000000000009A", "P0AA6", _A, repairRef="RO-9", repairedOn="2026-10-03")])
        assert hs.fault_repair_blockers(self._VIN, ["P0AA6"], cache, now_utc=_NOW) == ("fault_not_repaired", ["P0AA6"])


class TestOpenVehiclesByBand:
    def test_summary_passes_the_refresh_count_through_and_refuses_a_bad_one(self):
        good = {**TestSummaryAndVehicle._SUMMARY, "openVehiclesByBand": {"p0": 1, "attention": 2, "soon": 0, "routine": 0}}
        _, body = _body(hs.get_faults_summary(_ADMIN, _A, good, [], now_utc=_NOW))
        assert body["openVehiclesByBand"] == {"p0": 1, "attention": 2, "soon": 0, "routine": 0}
        for bad in ({"p0": "1", "attention": 0, "soon": 0, "routine": 0}, {"p0": 1}, {"p0": -1, "attention": 0, "soon": 0, "routine": 0}):
            _, body = _body(hs.get_faults_summary(_ADMIN, _A, {**good, "openVehiclesByBand": bad}, [], now_utc=_NOW))
            assert body["openVehiclesByBand"] is None
        _, body = _body(hs.get_faults_summary(_ADMIN, _A, TestSummaryAndVehicle._SUMMARY, [], now_utc=_NOW))
        assert body["openVehiclesByBand"] is None


class TestDataAsOfOnFaultRoutes:
    """G7F1.4 (review cycle 1 area A W3, G7-D14): /faults and /faults/summary say how old ADP's
    data is, so a stopped ADP job reads as old data rather than as a fresh answer."""

    def _view(self, rows):
        return {"computed_at": _NOW.isoformat(), "generation": "g1", "provenance": "generated", "items": rows}

    def test_faults_and_summary_carry_the_newest_data_as_of_in_scope(self):
        fault = {"vin": "VIN1", "vehicleId": "V1", "code": "P0AA6", "fleetId": _A, "firstSeen": "2026-09-01",
                 "lastSeen": "2026-10-08", "occurrences": 1, "severityBand": "p0", "system": "hv",
                 "componentId": "c", "status": "open", "repairRef": None, "repairedOn": None,
                 "catalogVersion": "2.0.0", "model": "Azimuth", "modelYear": 2024}
        rows = [{**fault, "dataAsOf": "2026-09-29"}, {**fault, "code": "P0A80", "dataAsOf": "2026-09-30"},
                {**fault, "fleetId": _B, "vin": "VIN9", "dataAsOf": "2026-10-09"}]
        _, body = _body(hs.get_faults(_OP_A, _A, self._view(rows), now_utc=_NOW))
        assert body["dataAsOf"] == "2026-09-30"  # fleet A's newest, not fleet B's
        summ = [{"fleetId": _A, "code": "P0AA6", "severityBand": "p0", "vehiclesOpen": 1, "vehiclesCleared": 0,
                 "firstSeenFleet": "2026-09-01", "lastSeenFleet": "2026-10-08", "dataAsOf": "2026-09-29"}]
        _, sbody = _body(hs.get_faults_summary(_OP_A, _A, self._view(summ), [], now_utc=_NOW))
        assert sbody["dataAsOf"] == "2026-09-29"

    def test_a_scope_with_no_rows_says_unknown_not_today(self):
        _, body = _body(hs.get_faults(_OP_A, _A, self._view([]), now_utc=_NOW))
        assert "dataAsOf" in body and body["dataAsOf"] is None



class TestPmComplianceSummaryNullGate:
    """Cycle 3 W2: no rows + not covered / unknown → summary null; covered → zeros; rows → counts."""

    _EMPTY = _view([])
    _WITH_ROWS = _view([
        {"vin": "V1", "vehicleId": "VEH-1", "fleetId": _A, "taskCode": "TIRE_ROTATION",
         "status": "overdue", "nextDueDate": "2026-09-01", "dataAsOf": "2026-10-09"},
    ])
    _COV_A = {"managedFleets": {_A: 3}}  # fleet A covered, fleet B not
    _COV_AB = {"managedFleets": {_A: 3, _B: 2}}

    @pytest.mark.parametrize("coverage,expected_covered", [
        (None, None),
        ({"managedFleets": {_B: 5}}, False),  # _A not in coverage → fleetCovered False
    ], ids=["coverage-unknown", "fleet-not-covered"])
    def test_no_rows_and_not_covered_returns_null_summary(self, coverage, expected_covered):
        _, body = _body(hs.get_pm_compliance(_ADMIN, _A, self._EMPTY, coverage=coverage, now_utc=_NOW))
        assert body["fleetCovered"] is expected_covered
        assert body["summary"] is None, f"expected null summary, got {body['summary']}"

    def test_no_rows_and_covered_returns_zero_counts(self):
        _, body = _body(hs.get_pm_compliance(_ADMIN, _A, self._EMPTY, coverage=self._COV_A, now_utc=_NOW))
        assert body["fleetCovered"] is True
        assert body["summary"]["byStatus"] == {"overdue": 0, "due": 0, "current": 0, "no_history": 0}

    def test_rows_returns_counts_regardless_of_coverage(self):
        _, body = _body(hs.get_pm_compliance(_OP_A, _A, self._WITH_ROWS, coverage=None, now_utc=_NOW))
        assert body["summary"]["byStatus"]["overdue"] == 1
        assert body["summary"]["byStatus"]["due"] == 0
