"""Route tests for vehicle_record.py handle_record + handle_list (task 8.1).

RED until: vehicle_record.handle_record/handle_list exist, maker._READ_ROUTES
has the two new routes, and index.py imports vehicle_record.

Contract: .kiro/specs/2026-10-22-vehicle-data-consistency/g8/design.md §§ D1, D2,
D10 "Module interface", "The record contract".
"""
from __future__ import annotations

import contextlib
import datetime
import io
import json
import os
import re
from decimal import Decimal
from unittest.mock import MagicMock, call, patch

import pytest

# CS portal ID token (prompt 302); equals conftest.CS_TOKEN, whose fixture sets env CS_PORTAL_CLIENT_ID.
_CS_TOKEN = {"aud": "cs-portal-test-client", "token_use": "id"}

_TEST_OUTPUT_LOC = "s3://cms-test-athena-111/fi/"
_CS_CLAIMS  = {"cognito:groups": "connected-services"}
_PE_CLAIMS  = {"cognito:groups": "product-engineer"}
_FO_CLAIMS  = {"cognito:groups": "fleet-operator", "custom:fleetIds": "flt-a"}
_VIN  = "MRDTEST0000000001"
_VID  = "VEH-TEST-001"
_FID  = "flt-meridian-001"
_NOW_MS = 1_700_000_000_000


def _event(method, resource, *, claims, qs=None, path_params=None):
    return {
        "httpMethod": method, "resource": resource,
        "pathParameters": path_params or {},
        "queryStringParameters": qs or {},
        "requestContext": {"authorizer": {"claims": {**({} if ("aud" in claims or "token_use" in claims) else _CS_TOKEN), **claims}}},
        "headers": {"Authorization": "Bearer tok"},
    }


def _vehicle_row(**kw):
    return {
        "vehicleId": _VID, "vin": _VIN, "fleetId": _FID,
        "dataSource": "vehicle-telemetry",
        "make": "Meridian", "model": "Azimuth", "year": 2024,
        **kw,
    }


def _default_seam_patches():
    """Return a dict of {attr: return_value} for every vehicle_record seam."""
    return {
        "resolve_vehicle": (_vehicle_row(), _FID),
        "read_fleet_type": "rental",
        "read_snapshot": (None, "none"),
        "read_fault_rows": ([], None),
        "read_finding_rows": [],
        "read_recalls": {"available": False},
        "read_campaigns": [],
        "read_live_tier": {"onRoster": False, "mode": None},
        "read_latest_message": {"timestamp": None, "source": None},
        "scan_vehicles": [_vehicle_row()],
    }


def _invoke(event, *, seams=None):
    """Invoke index.handler with all AWS clients and vehicle_record seams stubbed."""
    from services.fleet_intelligence import index as _ix
    from services.fleet_intelligence import lifecycle_cache as _lc
    from services.fleet_intelligence import adp_rollup as _ar
    from services.fleet_intelligence import maker as _mk
    from services.fleet_intelligence import adp_source as _as
    import services.fleet_intelligence.vehicle_record as _vr

    fake_table = MagicMock()
    fake_table.scan.return_value = {"Items": []}
    fake_table.get_item.return_value = {}
    fake_table.query.return_value = {"Items": []}
    fake_table.put_item.return_value = {}

    fake_s3 = MagicMock()
    fake_s3.get_object.side_effect = KeyError("NoSuchKey")

    _now = datetime.datetime.now(datetime.timezone.utc)
    _s = {**_default_seam_patches(), **(seams or {})}
    patches = [
        patch.object(_ix, "_table", return_value=fake_table),
        patch.object(_ix, "_scan_cost_rows", return_value=[]),
        patch.object(_mk, "_thread_table", return_value=fake_table),
        patch.object(_mk, "_investigations_table", return_value=fake_table),
        patch.object(_mk, "_findings_table", return_value=fake_table),
        patch.object(_lc, "_client", lambda _c: fake_s3),
        patch.object(_ar, "utcnow", lambda: _now),
        patch.object(_as, "run_query", side_effect=AssertionError("adp_source must not be called")),
        patch.dict(os.environ, {"ATHENA_OUTPUT_LOC": _TEST_OUTPUT_LOC,
                                "AVX_API_ENDPOINT": "https://avx.test.invalid/",
                                "VEHICLES_TABLE_NAME": "veh-t", "FLEETS_TABLE_NAME": "flt-t",
                                "LIVE_PLAN_TABLE_NAME": "lp-t", "TELEMETRY_TABLE_NAME": "tel-t",
                                "VEHICLE_SNAPSHOT_TABLE_NAME": "snap-t",
                                "CAMPAIGNS_TABLE_NAME": "cam-t"}),
    ]
    for attr, retval in _s.items():
        # A MagicMock passed in is installed as the seam itself (a spy the test can inspect).
        if isinstance(retval, MagicMock):
            patches.append(patch.object(_vr, attr, new=retval))
        else:
            patches.append(patch.object(_vr, attr, return_value=retval))

    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        return _ix.handler(event, None)


def _body(resp):
    return json.loads(resp["body"])


# ── Authorization ────────────────────────────────────────────────────────────

class TestAuthorization:
    def test_record_fleet_operator_gets_403(self):
        ev = _event("GET", "/api/v1/fleet-intelligence/population/vehicles/{vin}",
                    claims=_FO_CLAIMS, path_params={"vin": _VIN})
        r = _invoke(ev, seams={"resolve_vehicle": AssertionError("seam must not be called")})
        # if seam were called it would raise; 403 means the auth gate fired first
        assert r["statusCode"] == 403

    def test_list_fleet_operator_gets_403(self):
        ev = _event("GET", "/api/v1/fleet-intelligence/population/vehicles",
                    claims=_FO_CLAIMS)
        r = _invoke(ev, seams={"scan_vehicles": AssertionError("seam must not be called")})
        assert r["statusCode"] == 403


# ── Input validation (400 before any read) ────────────────────────────────────

class TestValidation:
    def test_record_bad_vin_400(self):
        """A VIN failing FI's _POST_VIN_RE (the rule every FI VIN route uses) → 400, no read."""
        for bad in ("BAD-VIN!", "A" * 33, "MRD 0000000000001"):
            ev = _event("GET", "/api/v1/fleet-intelligence/population/vehicles/{vin}",
                        claims=_CS_CLAIMS, path_params={"vin": bad})
            sentinel = MagicMock(return_value=(_vehicle_row(), _FID))
            r = _invoke(ev, seams={"resolve_vehicle": sentinel})
            assert r["statusCode"] == 400, bad
            sentinel.assert_not_called()

    def test_record_blank_vin_400(self):
        ev = _event("GET", "/api/v1/fleet-intelligence/population/vehicles/{vin}",
                    claims=_CS_CLAIMS, path_params={"vin": ""})
        r = _invoke(ev)
        assert r["statusCode"] in (400, 404)

    def test_list_bad_limit_400(self):
        ev = _event("GET", "/api/v1/fleet-intelligence/population/vehicles",
                    claims=_CS_CLAIMS, qs={"limit": "notanumber"})
        r = _invoke(ev)
        assert r["statusCode"] == 400

    def test_list_limit_over_max_400(self):
        ev = _event("GET", "/api/v1/fleet-intelligence/population/vehicles",
                    claims=_CS_CLAIMS, qs={"limit": "201"})
        r = _invoke(ev)
        assert r["statusCode"] == 400

    def test_list_bad_vin_prefix_400(self):
        ev = _event("GET", "/api/v1/fleet-intelligence/population/vehicles",
                    claims=_CS_CLAIMS, qs={"vin": "!bad!"})
        r = _invoke(ev)
        assert r["statusCode"] == 400


# ── 404 when vehicle not found ────────────────────────────────────────────────

class TestNotFound:
    def test_record_returns_404_when_vehicle_not_found(self):
        ev = _event("GET", "/api/v1/fleet-intelligence/population/vehicles/{vin}",
                    claims=_CS_CLAIMS, path_params={"vin": _VIN})
        r = _invoke(ev, seams={"resolve_vehicle": None})
        assert r["statusCode"] == 404
        assert "No vehicle record" in _body(r).get("error", "")


# ── Happy path (record) ───────────────────────────────────────────────────────

_RECORD_TOP_KEYS = {
    "vin", "identity", "values", "snapshot", "snapshotStatus",
    "faultCodes", "findings", "recalls", "dataCollection", "sourceLine",
}


class TestRecordHappyPath:
    def _go(self, **seams):
        ev = _event("GET", "/api/v1/fleet-intelligence/population/vehicles/{vin}",
                    claims=_CS_CLAIMS, path_params={"vin": _VIN})
        return _invoke(ev, seams=seams or None)

    def test_status_200(self):
        assert self._go()["statusCode"] == 200

    def test_top_level_keys(self):
        assert set(_body(self._go())) == _RECORD_TOP_KEYS

    def test_vin_matches(self):
        assert _body(self._go())["vin"] == _VIN

    def test_fleet_type_in_identity(self):
        r = self._go(read_fleet_type="delivery")
        assert _body(r)["identity"]["fleetType"] == "delivery"

    def test_fault_rows_none_gives_unavailable(self):
        r = self._go(read_fault_rows=(None, None))
        assert _body(r)["faultCodes"]["status"] == "unavailable"

    def test_finding_rows_none_gives_unavailable(self):
        r = self._go(read_finding_rows=None)
        assert _body(r)["findings"]["status"] == "unavailable"

    def test_campaigns_none_gives_null_data_collection(self):
        r = self._go(read_campaigns=None)
        b = _body(r)["dataCollection"]
        assert b["covered"] is None
        assert b["campaigns"] is None

    def test_live_tier_none_gives_unknown_source_line(self):
        r = self._go(read_live_tier=None)
        assert _body(r)["sourceLine"]["kind"] == "unknown"

    def test_latest_message_none_gives_unknown_source_line(self):
        r = self._go(read_latest_message=None)
        assert _body(r)["sourceLine"]["kind"] == "unknown"


# ── Happy path (list) ─────────────────────────────────────────────────────────

_LIST_ROW_KEYS = {"vin", "make", "model", "modelYear", "fleetType", "connectionType", "connection"}
_LIST_TOP_KEYS = {"data", "total", "nextPageToken"}


class TestListHappyPath:
    def _go(self, qs=None, **seams):
        ev = _event("GET", "/api/v1/fleet-intelligence/population/vehicles",
                    claims=_CS_CLAIMS, qs=qs or {})
        return _invoke(ev, seams=seams or None)

    def test_status_200(self):
        assert self._go()["statusCode"] == 200

    def test_top_level_keys(self):
        assert set(_body(self._go())) == _LIST_TOP_KEYS

    def test_row_keys(self):
        rows = _body(self._go())["data"]
        if rows:
            assert set(rows[0]) == _LIST_ROW_KEYS

    def test_vin_prefix_filter(self):
        rows = [
            _vehicle_row(vin="MRDTEST0000000001"),
            _vehicle_row(vin="ZZZTEST0000000001"),
        ]
        r = self._go(qs={"vin": "MRDTEST"}, scan_vehicles=rows,
                     read_fleet_type="rental")
        data = _body(r)["data"]
        assert all(d["vin"].startswith("MRDTEST") for d in data)
        assert all(d["vin"] != "ZZZTEST0000000001" for d in data)

    def test_limit_respected(self):
        rows = [_vehicle_row(vin=f"MRDT{i:013d}") for i in range(5)]
        r = self._go(qs={"limit": "2"}, scan_vehicles=rows,
                     read_fleet_type="rental")
        b = _body(r)
        assert len(b["data"]) == 2
        assert b["nextPageToken"] is not None


# ── Seam arg verification (key-aware fakes) ───────────────────────────────────

class TestSeamArgs:
    """Verify seam implementations call DDB with exact args."""

    def _table_fake(self):
        """A fake DDB table that records get_item / query calls."""
        t = MagicMock()
        t.get_item.return_value = {"Item": None}
        t.query.return_value = {"Items": []}
        return t

    def test_read_live_tier_uses_roster_key(self):
        """read_live_tier(vehicle_id) must GetItem Key={'planDate':'roster','sk':vid}."""
        from services.fleet_intelligence import vehicle_record as vr
        t = self._table_fake()
        with patch.dict(os.environ, {"LIVE_PLAN_TABLE_NAME": "lp-t"}):
            from services.fleet_intelligence import index as ix
            with patch.object(ix, "_table", return_value=t):
                vr.read_live_tier(_VID)
        t.get_item.assert_called_once()
        kw = t.get_item.call_args.kwargs if t.get_item.call_args.kwargs else t.get_item.call_args[1]
        assert kw["Key"] == {"planDate": "roster", "sk": _VID}

    def test_read_latest_message_projects_timestamp_and_source(self):
        """read_latest_message must Query with ExpressionAttributeNames for reserved words."""
        from services.fleet_intelligence import vehicle_record as vr
        t = self._table_fake()
        with patch.dict(os.environ, {"TELEMETRY_TABLE_NAME": "tel-t"}):
            from services.fleet_intelligence import index as ix
            with patch.object(ix, "_table", return_value=t):
                vr.read_latest_message(_VID)
        t.query.assert_called_once()
        kw = t.query.call_args.kwargs if t.query.call_args.kwargs else t.query.call_args[1]
        # Must project only timestamp + source (reserved words → ExpressionAttributeNames)
        attr_names = kw.get("ExpressionAttributeNames", {})
        values = set(attr_names.values())
        assert "timestamp" in values, "timestamp must be projected via ExpressionAttributeNames"
        assert "source" in values, "source must be projected via ExpressionAttributeNames"
        assert kw.get("ScanIndexForward") is False, "must sort newest first"
        assert kw.get("Limit") == 1
        # Exactly timestamp and source are projected (the IAM Attributes condition), and
        # Select is explicit (the IAM Select condition is StringEquals).
        projected = {attr_names[t.strip()] for t in kw["ProjectionExpression"].split(",")}
        assert projected == {"timestamp", "source"}
        assert kw.get("Select") == "SPECIFIC_ATTRIBUTES"

    def test_read_snapshot_uses_vehicle_id_key(self):
        from services.fleet_intelligence import vehicle_record as vr
        t = self._table_fake()
        with patch.dict(os.environ, {"VEHICLE_SNAPSHOT_TABLE_NAME": "snap-t"}):
            from services.fleet_intelligence import index as ix
            with patch.object(ix, "_table", return_value=t):
                vr.read_snapshot(_VID)
        t.get_item.assert_called_once()
        kw = t.get_item.call_args.kwargs if t.get_item.call_args.kwargs else t.get_item.call_args[1]
        assert kw["Key"] == {"vehicleId": _VID}

    def test_read_fleet_type_gets_fleet_id(self):
        from services.fleet_intelligence import vehicle_record as vr
        t = self._table_fake()
        t.get_item.return_value = {"Item": {"fleetId": _FID, "fleetType": "city"}}
        with patch.dict(os.environ, {"FLEETS_TABLE_NAME": "flt-t"}):
            from services.fleet_intelligence import index as ix
            with patch.object(ix, "_table", return_value=t):
                result = vr.read_fleet_type(_FID)
        assert result == "city"
        kw = t.get_item.call_args.kwargs if t.get_item.call_args.kwargs else t.get_item.call_args[1]
        assert kw["Key"] == {"fleetId": _FID}


# ── Seam failure paths ────────────────────────────────────────────────────────

class TestSeamFailurePaths:
    """Each seam must return its failure value, never raise."""

    def _call_seam(self, seam_name, *args, table_return=None, query_return=None):
        from services.fleet_intelligence import vehicle_record as vr
        t = MagicMock()
        t.get_item.return_value = table_return or {}
        t.query.return_value = query_return or {"Items": []}
        t.scan.return_value = {"Items": []}
        env = {"LIVE_PLAN_TABLE_NAME": "lp-t", "TELEMETRY_TABLE_NAME": "tel-t",
               "VEHICLE_SNAPSHOT_TABLE_NAME": "snap-t", "FLEETS_TABLE_NAME": "flt-t",
               "VEHICLES_TABLE_NAME": "veh-t", "CAMPAIGNS_TABLE_NAME": "cam-t"}
        from services.fleet_intelligence import index as ix
        from services.fleet_intelligence import lifecycle_cache as lc
        from services.fleet_intelligence import health_source as hs
        t_raise = MagicMock()
        t_raise.get_item.side_effect = Exception("DDB error")
        t_raise.query.side_effect = Exception("DDB error")
        t_raise.scan.side_effect = Exception("DDB error")
        with patch.dict(os.environ, env):
            with patch.object(ix, "_table", return_value=t_raise):
                with patch.object(lc, "load_manifest", side_effect=lc.ViewUnavailable("test", None)):
                    with patch.object(hs, "classify_cache", return_value="not_computed"):
                        return getattr(vr, seam_name)(*args)

    def test_read_live_tier_failure_returns_none(self):
        result = self._call_seam("read_live_tier", _VID)
        assert result is None

    def test_read_latest_message_failure_returns_none(self):
        result = self._call_seam("read_latest_message", _VID)
        assert result is None

    def test_read_snapshot_failure_returns_error_status(self):
        item, status = self._call_seam("read_snapshot", _VID)
        assert item is None
        assert status == "error"

    def test_read_recalls_failure_returns_unavailable(self):
        result = self._call_seam("read_recalls", _VIN)
        assert result["available"] is False

    def test_read_fault_rows_failure_returns_none_rows(self):
        rows, _as_of = self._call_seam("read_fault_rows", _VIN, _FID)
        assert rows is None

    def test_read_finding_rows_failure_returns_none(self):
        result = self._call_seam("read_finding_rows", _VIN, _FID)
        assert result is None

    def test_read_campaigns_failure_returns_none_not_empty_list(self):
        """DDB exception → None (never []).  Catches R1: except: return []."""
        result = self._call_seam("read_campaigns", _VIN, _FID)
        assert result is None, f"expected None on DDB failure, got {result!r}"

    def test_resolve_vehicle_failure_returns_registry_down(self):
        """DDB exception in resolve_vehicle → _REGISTRY_DOWN.
        Catches R2: except: return None (which would give 404 instead of 503)."""
        from services.fleet_intelligence import vehicle_record as vr
        result = self._call_seam("resolve_vehicle", _VIN)
        assert result is vr._REGISTRY_DOWN, f"expected _REGISTRY_DOWN, got {result!r}"

    def test_read_fleet_type_failure_returns_none(self):
        """DDB exception in read_fleet_type → None."""
        result = self._call_seam("read_fleet_type", _FID)
        assert result is None

    def test_scan_vehicles_failure_returns_none(self):
        """DDB exception in scan_vehicles → None (triggers 503 in handle_list)."""
        result = self._call_seam("scan_vehicles")
        assert result is None


# ── G8 defect fixes ──────────────────────────────────────────────────────────

class TestG8Fixes:
    """Tests for G8 defect fixes — must fail on unpatched code."""

    # D1: registry DDB exception → 503, not 404
    def test_503_registry_down(self):
        from services.fleet_intelligence import vehicle_record as vr
        ev = _event("GET", "/api/v1/fleet-intelligence/population/vehicles/{vin}",
                    claims=_CS_CLAIMS, path_params={"vin": _VIN})
        # Before fix: _REGISTRY_DOWN doesn't exist → getattr returns None → 404
        sentinel = getattr(vr, "_REGISTRY_DOWN", None)
        r = _invoke(ev, seams={"resolve_vehicle": sentinel})
        assert r["statusCode"] == 503
        assert _body(r).get("error") == "Vehicle registry unavailable"

    # D2: scan None → 503
    def test_list_503_when_scan_none(self):
        ev = _event("GET", "/api/v1/fleet-intelligence/population/vehicles", claims=_CS_CLAIMS)
        assert _invoke(ev, seams={"scan_vehicles": None})["statusCode"] == 503

    # D2: ProjectionExpression + pagination follows LastEvaluatedKey
    def test_scan_projection_and_pagination(self):
        from services.fleet_intelligence import vehicle_record as vr
        from services.fleet_intelligence import index as ix
        r1 = _vehicle_row(vin="MRDPAG0000000001")
        r2 = _vehicle_row(vin="MRDPAG0000000002")
        t = MagicMock()
        t.scan.side_effect = [
            {"Items": [r1], "LastEvaluatedKey": {"vin": r1["vin"]}},
            {"Items": [r2]},
        ]
        with patch.dict(os.environ, {"VEHICLES_TABLE_NAME": "vt"}):
            with patch.object(ix, "_table", return_value=t):
                result = vr.scan_vehicles()
        assert result == [r1, r2]
        kw0 = t.scan.call_args_list[0][1]
        kw1 = t.scan.call_args_list[1][1]
        assert "ProjectionExpression" in kw0          # fails before fix
        assert kw1.get("ExclusiveStartKey") == {"vin": r1["vin"]}

    # D3: read_fault_rows uses health_source._in_scope then VIN filter
    def test_fault_rows_calls_in_scope(self):
        from services.fleet_intelligence import vehicle_record as vr
        from services.fleet_intelligence import index as ix
        from services.fleet_intelligence import health_source as hs, health_refresh as hr
        view = {"computed_at": "2099-01-01T00:00:00+00:00",
                "items": [{"vin": _VIN, "fleetId": _FID}]}
        spy = MagicMock(return_value=[{"vin": _VIN, "fleetId": _FID}])
        with patch.object(ix, "_health_views", return_value=(view, None)), \
             patch.object(hs, "classify_cache", return_value=hs.FRESH), \
             patch.object(hs, "_in_scope", spy), \
             patch.object(hr, "vin_shard", return_value=0):
            vr.read_fault_rows(_VIN, _FID)
        spy.assert_called_once()  # fails before fix (current code doesn't call _in_scope)

    def test_fault_rows_excludes_other_fleet_and_vin(self):
        from services.fleet_intelligence import vehicle_record as vr
        from services.fleet_intelligence import index as ix
        from services.fleet_intelligence import health_source as hs, health_refresh as hr
        items = [
            {"vin": _VIN, "fleetId": _FID},
            {"vin": _VIN, "fleetId": "other-fleet"},       # wrong fleet
            {"vin": "ZZZZZZZZZZZZZZZZZ", "fleetId": _FID}, # wrong VIN
        ]
        view = {"computed_at": "2099-01-01T00:00:00+00:00", "items": items}
        with patch.object(ix, "_health_views", return_value=(view, None)), \
             patch.object(hs, "classify_cache", return_value=hs.FRESH), \
             patch.object(hr, "vin_shard", return_value=0):
            rows, _ = vr.read_fault_rows(_VIN, _FID)
        assert rows == [{"vin": _VIN, "fleetId": _FID}]

    # D4: timestamp coercion in read_latest_message
    def _ts(self, val):
        from services.fleet_intelligence import vehicle_record as vr
        from services.fleet_intelligence import index as ix
        t = MagicMock()
        t.query.return_value = {"Items": [{"timestamp": val, "source": "x"}]}
        with patch.dict(os.environ, {"TELEMETRY_TABLE_NAME": "t"}):
            with patch.object(ix, "_table", return_value=t):
                return vr.read_latest_message(_VID)["timestamp"]

    def test_ts_decimal(self): assert self._ts(Decimal("1700000000000")) == 1700000000000
    def test_ts_int(self):     assert self._ts(1700000000000) == 1700000000000
    def test_ts_num_str(self): assert self._ts("1700000000000") == 1700000000000  # fails before fix
    def test_ts_iso8601(self): assert self._ts("2023-11-14T22:13:20Z") == 1700000000000  # fails
    def test_ts_junk(self):    assert self._ts("not-a-ts") is None  # fails before fix

    # D5: 403 / 400 call no seam; cloud car skips read_campaigns; findings VIN filter
    def test_403_and_400_no_seam_called(self):
        """If a seam fires before the auth/validation gate the route returns 500.
        So 403/400 proves no seam ran — any seam call would unpack a MagicMock → 500."""
        cases = [
            # 403: fleet-operator on record route
            _event("GET", "/api/v1/fleet-intelligence/population/vehicles/{vin}",
                   claims=_FO_CLAIMS, path_params={"vin": _VIN}),
            # 400: bad vin prefix on list route (Q fails _VIN_LIST_RE)
            _event("GET", "/api/v1/fleet-intelligence/population/vehicles",
                   claims=_CS_CLAIMS, qs={"vin": "QINVALID"}),
        ]
        for ev in cases:
            spies = {n: MagicMock(return_value=v) for n, v in _default_seam_patches().items()}
            r = _invoke(ev, seams=spies)
            assert r["statusCode"] in (400, 403)
            for name, spy in spies.items():
                spy.assert_not_called(), name

    def test_spies_do_record_calls_on_an_admitted_request(self):
        """Positive control for the no-seam test: the same spies see calls on a 200."""
        spies = {n: MagicMock(return_value=v) for n, v in _default_seam_patches().items()}
        ev = _event("GET", "/api/v1/fleet-intelligence/population/vehicles/{vin}",
                    claims=_CS_CLAIMS, path_params={"vin": _VIN})
        assert _invoke(ev, seams=spies)["statusCode"] == 200
        assert spies["resolve_vehicle"].called and spies["read_snapshot"].called

    def test_cloud_car_campaigns_empty(self):
        row = _vehicle_row(dataSource="cloud-telemetry")
        ev = _event("GET", "/api/v1/fleet-intelligence/population/vehicles/{vin}",
                    claims=_CS_CLAIMS, path_params={"vin": _VIN})
        campaigns_spy = MagicMock(return_value=[{"campaignId": "c", "status": "RUNNING",
                                                 "targetArn": "all", "signalsToCollect": ["s"]}])
        r = _invoke(ev, seams={"resolve_vehicle": (row, _FID), "read_campaigns": campaigns_spy})
        assert r["statusCode"] == 200
        assert _body(r)["dataCollection"]["campaigns"] == []
        campaigns_spy.assert_not_called()

    def test_finding_rows_other_vin_excluded(self):
        from services.fleet_intelligence import vehicle_record as vr
        from services.fleet_intelligence import index as ix, health_source as hs
        items = [
            {"vin": _VIN, "fleetId": _FID},
            {"vin": "OTHER0000000000A", "fleetId": _FID},  # different VIN, same fleet
        ]
        view = {"computed_at": "2099-01-01T00:00:00+00:00", "items": items}
        with patch.object(ix, "_health_views", return_value=(view, None)), \
             patch.object(hs, "classify_cache", return_value=hs.FRESH):
            result = vr.read_finding_rows(_VIN, _FID)
        assert len(result) == 1 and result[0]["vin"] == _VIN

    def test_handle_record_scrubs_unrecognized_fleet_id_from_output(self):
        """fleet_id shapes not caught by _FLEET_ID_RE (e.g. ENT-RENTAL) must still
        be nulled from every string value in the response (recursive scrub in
        handle_record).  Catches the defense-in-depth suggestion in review C1."""
        ENT_ID = "ENT-RENTAL"
        row = _vehicle_row(fleetId=ENT_ID)
        fault_row = {
            "code": "P0001", "firstSeen": "2024-01-01", "lastSeen": "2024-01-02",
            "occurrences": 1, "severityBand": "p1", "system": "engine",
            "componentId": f"{ENT_ID}-battery",  # contains fleet id → must be nulled
            "status": "open", "repairedOn": None,
        }
        ev = _event("GET", "/api/v1/fleet-intelligence/population/vehicles/{vin}",
                    claims=_CS_CLAIMS, path_params={"vin": _VIN})
        r = _invoke(ev, seams={
            "resolve_vehicle": (row, ENT_ID),
            "read_fleet_type": "rental",
            "read_fault_rows": ([fault_row], "2024-01-02"),
        })
        assert r["statusCode"] == 200
        fault_codes = _body(r)["faultCodes"]["data"]
        assert fault_codes[0]["componentId"] is None, (
            f"ENT-RENTAL in componentId must be nulled by handle_record scrub, "
            f"got {fault_codes[0]['componentId']!r}"
        )
