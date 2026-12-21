"""Maker route behavior tests — task 8.1 part A.

Imports helpers from test_maker_scope (do not edit that file).
Each test class maps to one section of route-tests.md.
"""
from __future__ import annotations

import base64
import contextlib
import datetime
import json
import os
import urllib.request as _urllib_req

from unittest.mock import MagicMock, patch

import pytest

# CS portal ID token (prompt 302); equals conftest.CS_TOKEN, whose fixture sets env CS_PORTAL_CLIENT_ID.
_CS_TOKEN = {"aud": "cs-portal-test-client", "token_use": "id"}

from services.fleet_intelligence.tests.test_maker_scope import (  # noqa: F401
    _CS_CLAIMS, _PE_CLAIMS, _ADMIN_CLAIMS, _ADMIN_PE_CLAIMS,
    _PATTERNS_CACHE_KEY, _SIGNALS_CACHE_KEY, _HEALTH_ROLLUP_CACHE_KEY,
    _THREAD_LIST_CACHE_KEY, _CAMPAIGNS_CACHE_KEY,
    _TEST_INVESTIGATION_ID, _TEST_OUTPUT_LOC, _full_key,
    _FakeS3, _FakeAvxResponse, _make_s3_artifact, _now_iso,
    _valid_pattern_row, _valid_investigation_row, _valid_investigation_finding,
    _valid_thread_item, _event, _invoke, _path_params_for,
    _POPULATION_403_MSG, _AVX_START_202,
)
from services.fleet_intelligence import maker as _mk

_P = _mk.PREFIX  # "/api/v1/fleet-intelligence/population/"

_WRITE_4 = [
    ("POST", _P + "patterns/{patternId}/investigations"),
    ("POST", _P + "investigations/{investigationId}/decision"),
    ("POST", _P + "investigations/{investigationId}/decline"),
    ("POST", _P + "threads/{threadId}/issue"),
]

_ENV = {"ATHENA_OUTPUT_LOC": _TEST_OUTPUT_LOC, "AVX_API_ENDPOINT": "https://avx.test.invalid/staging"}


def _gate(claims, method, resource, body=None):
    """Call maker.handle() directly; every backend raises AssertionError on access."""
    from services.fleet_intelligence import lifecycle_cache as _lc
    ev = {"requestContext": {"authorizer": {"claims": {**({} if ("aud" in claims or "token_use" in claims) else _CS_TOKEN), **claims}}},
          "headers": {"Authorization": "Bearer test-token"}}
    params = _path_params_for(resource)
    with patch.object(_mk, "_investigations_table", side_effect=AssertionError("inv")), \
         patch.object(_mk, "_findings_table", side_effect=AssertionError("find")), \
         patch.object(_mk, "load_cache", side_effect=AssertionError("cache")), \
         patch.object(_urllib_req.OpenerDirector, "open", side_effect=AssertionError("avx")), \
         patch.object(_lc, "_client", lambda _c: _FakeS3()), \
         patch.dict(os.environ, _ENV):
        return _mk.handle(ev, method, resource, params, {}, {} if body is None else body)


def _invoke_multi(ev, *, s3_objects=None, inv_rows=None, finding_rows=None,
                   avx_response=None, avx_status=202):
    """Like _invoke but inv/findings tables accept {investigation_id → item} dicts."""
    from services.fleet_intelligence import index, lifecycle_cache as _lc, adp_rollup as _ar

    inv_data = inv_rows or {}
    inv_mock = MagicMock()

    def _inv_get(Key, **kw):
        row = inv_data.get(Key.get("investigation_id"))
        return {"Item": row} if row else {}
    inv_mock.get_item.side_effect = _inv_get

    find_data = finding_rows or []
    find_mock = MagicMock()
    find_mock.query.return_value = {"Items": find_data}

    fake_s3 = _FakeS3(s3_objects or {})
    _now = datetime.datetime.now(datetime.timezone.utc)

    opener = (MagicMock(return_value=_FakeAvxResponse(avx_response, avx_status))
              if avx_response is not None
              else MagicMock(side_effect=AssertionError("unexpected AVX call")))

    if "headers" not in ev:
        ev = {**ev, "headers": {"Authorization": "Bearer test-token"}}

    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(index, "_table", return_value=MagicMock()))
        stack.enter_context(patch.object(index, "_scan_cost_rows", return_value=[]))
        stack.enter_context(patch.object(_mk, "_thread_table", return_value=MagicMock()))
        stack.enter_context(patch.object(_mk, "_investigations_table", return_value=inv_mock))
        stack.enter_context(patch.object(_mk, "_findings_table", return_value=find_mock))
        stack.enter_context(patch.object(_lc, "_client", lambda _c: fake_s3))
        stack.enter_context(patch.object(_ar, "utcnow", lambda: _now))
        stack.enter_context(patch.dict(os.environ, _ENV))
        stack.enter_context(patch.object(_urllib_req.OpenerDirector, "open", opener))
        return index.handler(ev, None)



# ============================================================================
# §1  Write gates: CS and plain platform-admin refused; admin+PE passes
# ============================================================================

class TestWriteGates:
    @pytest.mark.no_default_admin_claims
    @pytest.mark.parametrize("method,resource", _WRITE_4,
                             ids=[r.split("/")[-1] for _, r in _WRITE_4])
    def test_cs_gets_403_no_backend_access(self, method, resource):
        resp = _gate(_CS_CLAIMS, method, resource)
        assert resp["statusCode"] == 403
        assert json.loads(resp["body"]).get("error") == _POPULATION_403_MSG

    @pytest.mark.no_default_admin_claims
    @pytest.mark.parametrize("method,resource", _WRITE_4,
                             ids=[r.split("/")[-1] for _, r in _WRITE_4])
    def test_admin_alone_gets_403_no_backend_access(self, method, resource):
        resp = _gate(_ADMIN_CLAIMS, method, resource)
        assert resp["statusCode"] == 403
        assert json.loads(resp["body"]).get("error") == _POPULATION_403_MSG

    @pytest.mark.no_default_admin_claims
    def test_admin_pe_passes_write_gate(self):
        # Cache absent → 503 (not 403) — proves the write gate was passed.
        ev = _event("POST", _P + "patterns/{patternId}/investigations",
                    claims=_ADMIN_PE_CLAIMS, path_params={"patternId": "pat-test-001"})
        resp = _invoke(ev)
        assert resp["statusCode"] != 403, (
            f"admin+PE should pass the write gate; got 403: {resp.get('body','')!r}"
        )


# ============================================================================
# §2  safe_text: forbidden tokens / coords / fleet ids → None; clean → kept
# ============================================================================

class TestSafeText:
    @pytest.mark.parametrize("tok", sorted(_mk.FORBIDDEN_TOKENS))
    def test_forbidden_token_returns_none(self, tok):
        assert _mk.safe_text(f"prefix {tok} suffix", 300) is None

    @pytest.mark.parametrize("pair", ["37.773972,-122.431297", "-33.8688, 151.2093"])
    def test_coordinate_pair_returns_none(self, pair):
        assert _mk.safe_text(f"located near {pair}", 300) is None

    @pytest.mark.parametrize("fid", ["flt-meridian-range-001", "FLEET-DEMO-PUBLIC", "demo-city-public"])
    def test_fleet_id_shape_returns_none(self, fid):
        assert _mk.safe_text(f"related to {fid}", 300) is None

    def test_clean_text_preserved(self):
        t = "Elevated coolant pump wear on assembly line CGA."
        assert _mk.safe_text(t, 300) == t

    def test_truncated_to_max_len(self):
        assert _mk.safe_text("x" * 500, 100) == "x" * 100

    def test_latest_and_calculated_not_refused(self):
        t = "latest calculated model output is valid"
        assert _mk.safe_text(t, 300) == t


# ============================================================================
# §2b  Value-level guards: fleet id in allowed id fields; fleet id in tradeoffs
# ============================================================================

class TestValueLevelGuards:
    """N3: _code strips fleet ids from identifier fields; N8: safe_text strips them from tradeoffs."""

    def test_fleet_id_in_pattern_cohort_value_absent(self):
        """N3: cohortValue 'flt-meridian-range-001' must not reach the response."""
        row = _valid_pattern_row("pat-guard-001")
        row["candidates"][0]["cohortValue"] = "flt-meridian-range-001"
        s3 = _make_s3_artifact(_PATTERNS_CACHE_KEY, [row])
        ev = _event("GET", _P + "patterns", claims=_ADMIN_CLAIMS)
        resp = _invoke(ev, s3_objects=s3)
        body_str = json.loads(resp["body"])
        # the fleet id must not appear anywhere in the response
        assert "flt-meridian-range-001" not in resp["body"], (
            "fleet id leaked into patterns response via cohortValue")

    def test_fleet_id_in_campaign_release_version_absent(self):
        """N3: releaseVersion 'flt-meridian-range-001' must not reach the campaigns response."""
        campaign = {
            "campaignId": "MRD-SW-guard-001", "status": "approved",
            "releaseVersion": "flt-meridian-range-001",
            "targetModels": ["Azimuth"], "targetModelYearMin": 2024,
            "targetModelYearMax": 2025, "overTheAir": True,
            "affectedVinsCount": 10, "threadId": None,
            "issuedAt": None, "createdAt": "2026-10-05T00:00:00+00:00",
        }
        s3 = _make_s3_artifact(_CAMPAIGNS_CACHE_KEY, [campaign])
        ev = _event("GET", _P + "campaigns/software", claims=_ADMIN_CLAIMS)
        resp = _invoke(ev, s3_objects=s3)
        assert "flt-meridian-range-001" not in resp["body"], (
            "fleet id leaked into campaigns response via releaseVersion")

    def test_fleet_id_and_coord_in_option_tradeoffs_absent(self):
        """N8: tradeoffs 'fleet_id … 33.4484, -112.0740' must not reach the investigation response."""
        f = _valid_investigation_finding()
        # inject bad tradeoffs into the first option
        opts = f["evidence"][1]["value"]  # quality.options list
        opts[0]["tradeoffs"] = "fleet_id owner 33.4484, -112.0740"
        row = _valid_investigation_row()
        ev = _event("GET", _P + "investigations/{investigationId}", claims=_ADMIN_CLAIMS,
                    path_params={"investigationId": _TEST_INVESTIGATION_ID})
        resp = _invoke_multi(ev, inv_rows={_TEST_INVESTIGATION_ID: row}, finding_rows=[f])
        body = json.loads(resp["body"])
        assert body["result"] is not None
        tradeoffs = (body["result"]["options"] or [{}])[0].get("tradeoffs")
        assert tradeoffs is None, f"fleet/coord leaked into tradeoffs: {tradeoffs!r}"

    def test_fleet_id_in_facets_plants_and_supplier_ids_absent(self):
        """W1: facets.plants and facets.supplierIds must go through _code; bool year must not appear."""
        row = _valid_pattern_row("pat-guard-facets")
        row["facets"] = {
            "models": ["Meridian", "flt-meridian-range-001"],  # fleet id — dropped by _code (a-M1)
            "modelYears": [True],                       # bool — must be dropped by _i
            "plants": ["flt-meridian-range-001"],       # fleet id — must be dropped by _code
            "supplierIds": ["flt-meridian-range-001"],  # fleet id — must be dropped by _code
        }
        s3 = _make_s3_artifact(_PATTERNS_CACHE_KEY, [row])
        ev = _event("GET", _P + "patterns", claims=_ADMIN_CLAIMS)
        resp = _invoke(ev, s3_objects=s3)
        assert resp["statusCode"] == 200, resp["body"]
        assert "flt-meridian-range-001" not in resp["body"], (
            "fleet id leaked into patterns response via facets.models, plants or supplierIds")
        body = json.loads(resp["body"])
        assert body["facets"]["models"] == ["Meridian"], body["facets"]
        years = (body.get("facets") or {}).get("modelYears", [])
        assert True not in years and 1 not in years, (
            f"bool True leaked into facets.modelYears: {years!r}")


# ============================================================================
# §3  Cache unavailability: stale / future-skew / malformed / not-a-list
# ============================================================================

class TestCacheUnavailable:
    _R = ("GET", _P + "patterns")

    def _cached(self, payload_bytes):
        s3 = {_full_key(_PATTERNS_CACHE_KEY): payload_bytes}
        ev = _event(self._R[0], self._R[1], claims=_ADMIN_CLAIMS)
        return _invoke(ev, s3_objects=s3)

    def test_stale_27h_returns_data_null_stale(self):
        ts = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=27)).isoformat()
        resp = self._cached(json.dumps({"computedAt": ts, "data": []}).encode())
        body = json.loads(resp["body"])
        assert resp["statusCode"] == 200
        assert body["data"] is None
        assert body["unavailableReason"] == "stale"

    def test_future_skew_10min_returns_stale(self):
        ts = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=10)).isoformat()
        resp = self._cached(json.dumps({"computedAt": ts, "data": []}).encode())
        body = json.loads(resp["body"])
        assert resp["statusCode"] == 200
        assert body["data"] is None
        assert body["unavailableReason"] == "stale"

    def test_malformed_computed_at_returns_unreadable(self):
        resp = self._cached(json.dumps({"computedAt": "not-a-date", "data": []}).encode())
        body = json.loads(resp["body"])
        assert resp["statusCode"] == 200
        assert body["data"] is None
        assert body["unavailableReason"] == "unreadable"

    def test_data_not_a_list_returns_unreadable(self):
        ts = _now_iso()
        resp = self._cached(json.dumps({"computedAt": ts, "data": {"not": "list"}}).encode())
        body = json.loads(resp["body"])
        assert resp["statusCode"] == 200
        assert body["data"] is None
        assert body["unavailableReason"] in ("unreadable", "not_computed")

    @pytest.mark.parametrize("ts,reason", [
        ((datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=27)).isoformat(), "stale"),
        ("bad-date", "unreadable"),
    ])
    def test_unavailable_never_returns_empty_list(self, ts, reason):
        resp = self._cached(json.dumps({"computedAt": ts, "data": []}).encode())
        body = json.loads(resp["body"])
        assert body.get("data") != [], f"expected data=null for {reason}, got {body['data']!r}"



# ============================================================================
# §4  Patterns list: filters, bad value 400, pagination, stale token
# ============================================================================

class TestPatterns:
    def _rows(self):
        p1 = _valid_pattern_row("pat-A")
        p1.update({"codeFamily": "P0AA",
                   "candidates": [{**p1["candidates"][0], "trend": "rising"}],
                   "facets": {"models": ["Azimuth"], "modelYears": [2024],
                               "plants": ["CGA"], "supplierIds": ["SUP-B"]}})
        p2 = _valid_pattern_row("pat-B")
        p2.update({"codeFamily": "B0002",
                   "candidates": [{**p2["candidates"][0], "trend": "stable"}],
                   "facets": {"models": ["Meridian"], "modelYears": [2023],
                               "plants": ["MTY"], "supplierIds": ["SUP-C"]}})
        p3 = _valid_pattern_row("pat-C")
        p3.update({"codeFamily": "P0BB",
                   "candidates": [{**p3["candidates"][0], "trend": "falling"}],
                   "facets": {"models": ["Azimuth"], "modelYears": [2024],
                               "plants": ["CGA"], "supplierIds": ["SUP-D"]}})
        return [p1, p2, p3]

    def _call(self, qs=None, s3=None):
        if s3 is None:
            s3 = _make_s3_artifact(_PATTERNS_CACHE_KEY, self._rows())
        ev = _event("GET", _P + "patterns", claims=_ADMIN_CLAIMS, qs=qs or {})
        return _invoke(ev, s3_objects=s3)

    def _ids(self, resp):
        return [r["patternId"] for r in json.loads(resp["body"])["data"]]

    def test_filter_code_family_prefix(self):
        ids = self._ids(self._call({"codeFamily": "P0"}))
        assert set(ids) == {"pat-A", "pat-C"}

    def test_filter_model(self):
        assert self._ids(self._call({"model": "Meridian"})) == ["pat-B"]

    def test_filter_model_year(self):
        assert self._ids(self._call({"modelYear": "2023"})) == ["pat-B"]

    def test_filter_plant(self):
        assert self._ids(self._call({"plant": "MTY"})) == ["pat-B"]

    def test_filter_supplier_id(self):
        assert self._ids(self._call({"supplierId": "SUP-C"})) == ["pat-B"]

    def test_filter_trend_rising(self):
        ids = self._ids(self._call({"trend": "rising"}))
        assert "pat-A" in ids and "pat-B" not in ids

    def test_bad_trend_value_400(self):
        assert self._call({"trend": "explosive"})["statusCode"] == 400

    def test_bad_code_family_400(self):
        assert self._call({"codeFamily": "not!valid"})["statusCode"] == 400

    def test_pagination_limit_and_next_token(self):
        # Both calls share the same S3 artifact so computedAt in the token matches.
        s3 = _make_s3_artifact(_PATTERNS_CACHE_KEY, self._rows())
        r1 = self._call({"limit": "1"}, s3=s3)
        b1 = json.loads(r1["body"])
        assert len(b1["data"]) == 1
        tok = b1["nextPageToken"]
        assert tok is not None
        r2 = self._call({"limit": "1", "pageToken": tok}, s3=s3)
        b2 = json.loads(r2["body"])
        assert len(b2["data"]) == 1
        assert b2["data"][0]["patternId"] != b1["data"][0]["patternId"]

    def test_token_from_wrong_computed_at_returns_400(self):
        bad = base64.urlsafe_b64encode(
            json.dumps({"o": 1, "c": "1970-01-01T00:00:00+00:00"}).encode()
        ).decode().rstrip("=")
        assert self._call({"pageToken": bad})["statusCode"] == 400

    def test_patterns_list_response_has_facets_union(self):
        """area-c: list response includes facets = union over ALL rows before filters."""
        resp = self._call()  # no filter → all 3 rows
        body = json.loads(resp["body"])
        facets = body.get("facets")
        assert facets is not None, "facets missing from patterns response"
        assert set(facets["models"]) == {"Azimuth", "Meridian"}
        assert set(facets["modelYears"]) == {2023, 2024}
        assert set(facets["plants"]) == {"CGA", "MTY"}
        assert set(facets["supplierIds"]) == {"SUP-B", "SUP-C", "SUP-D"}

    def test_patterns_list_facets_cover_filtered_out_rows(self):
        """Facets include rows that were filtered out of 'data'."""
        # Filter for Meridian only → data has 1 row, but facets span all 3 rows.
        resp = self._call({"model": "Meridian"})
        body = json.loads(resp["body"])
        assert len(body["data"]) == 1
        facets = body.get("facets", {})
        assert "Azimuth" in facets.get("models", []), (
            "Azimuth should be in facets even though it is filtered out of data")



# ============================================================================
# §5  Pattern detail: 404, lock rows, stale queued, wrong-pattern lock
# ============================================================================

class TestPatternDetail:
    _PATTERN = "pat-test-001"
    _S3 = property(lambda self: _make_s3_artifact(_PATTERNS_CACHE_KEY, [_valid_pattern_row(self._PATTERN)]))

    def _call(self, pattern_id, *, inv_rows=None):
        ev = _event("GET", _P + "patterns/{patternId}", claims=_ADMIN_CLAIMS,
                    path_params={"patternId": pattern_id})
        return _invoke_multi(ev, s3_objects=self._S3, inv_rows=inv_rows)

    def test_unknown_pattern_id_returns_404(self):
        assert self._call("pat-unknown")["statusCode"] == 404

    def test_live_queued_investigation_returned(self):
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        lock = {"investigation_id": f"lock#{self._PATTERN}",
                "investigation_id_ref": _TEST_INVESTIGATION_ID}
        inv  = {"investigation_id": _TEST_INVESTIGATION_ID,
                "pattern_id": self._PATTERN, "status": "queued", "requested_at": now}
        resp = self._call(self._PATTERN,
                          inv_rows={lock["investigation_id"]: lock, _TEST_INVESTIGATION_ID: inv})
        body = json.loads(resp["body"])
        assert resp["statusCode"] == 200
        assert body.get("investigation") is not None
        assert body["investigation"]["status"] == "queued"

    def test_stale_queued_investigation_not_returned(self):
        old = (datetime.datetime.now(datetime.timezone.utc)
               - datetime.timedelta(seconds=_mk.STALE_QUEUED_AGE_SECONDS + 60)).isoformat()
        lock = {"investigation_id": f"lock#{self._PATTERN}",
                "investigation_id_ref": _TEST_INVESTIGATION_ID}
        inv  = {"investigation_id": _TEST_INVESTIGATION_ID,
                "pattern_id": self._PATTERN, "status": "queued", "requested_at": old}
        resp = self._call(self._PATTERN,
                          inv_rows={lock["investigation_id"]: lock, _TEST_INVESTIGATION_ID: inv})
        assert json.loads(resp["body"]).get("investigation") is None

    def test_lock_pointing_at_other_pattern_not_returned(self):
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        lock = {"investigation_id": f"lock#{self._PATTERN}",
                "investigation_id_ref": _TEST_INVESTIGATION_ID}
        inv  = {"investigation_id": _TEST_INVESTIGATION_ID,
                "pattern_id": "pat-other", "status": "queued", "requested_at": now}
        resp = self._call(self._PATTERN,
                          inv_rows={lock["investigation_id"]: lock, _TEST_INVESTIGATION_ID: inv})
        assert json.loads(resp["body"]).get("investigation") is None

    def test_lock_read_error_gives_unavailable_200(self):
        from services.fleet_intelligence import lifecycle_cache as _lc, adp_rollup as _ar
        ev = _event("GET", _P + "patterns/{patternId}", claims=_ADMIN_CLAIMS,
                    path_params={"patternId": self._PATTERN})
        ev = {**ev, "headers": {"Authorization": "Bearer test-token"}}
        inv_mock = MagicMock()
        inv_mock.get_item.side_effect = RuntimeError("DynamoDB error")
        from services.fleet_intelligence import index
        _now = datetime.datetime.now(datetime.timezone.utc)
        with patch.object(_mk, "_investigations_table", return_value=inv_mock), \
             patch.object(_mk, "_findings_table", return_value=MagicMock()), \
             patch.object(index, "_table", return_value=MagicMock()), \
             patch.object(index, "_scan_cost_rows", return_value=[]), \
             patch.object(_mk, "_thread_table", return_value=MagicMock()), \
             patch.object(_lc, "_client", lambda _c: _FakeS3(self._S3)), \
             patch.object(_ar, "utcnow", lambda: _now), \
             patch.dict(os.environ, _ENV):
            resp = index.handler(ev, None)
        body = json.loads(resp["body"])
        assert resp["statusCode"] == 200
        assert body.get("investigationLookup") == "unavailable"

    def test_completed_investigation_older_than_7_days_not_shown(self):
        """N6: a completed investigation past COMPLETED_LIVE_DAYS must appear as null."""
        old = (datetime.datetime.now(datetime.timezone.utc)
               - datetime.timedelta(days=_mk.COMPLETED_LIVE_DAYS + 1)).isoformat()
        lock = {"investigation_id": f"lock#{self._PATTERN}",
                "investigation_id_ref": _TEST_INVESTIGATION_ID}
        inv = {"investigation_id": _TEST_INVESTIGATION_ID,
               "pattern_id": self._PATTERN, "status": "completed", "requested_at": old}
        resp = self._call(self._PATTERN,
                          inv_rows={lock["investigation_id"]: lock,
                                    _TEST_INVESTIGATION_ID: inv})
        body = json.loads(resp["body"])
        assert resp["statusCode"] == 200
        assert body.get("investigation") is None, (
            "expired completed investigation leaked into pattern detail")

    def test_completed_investigation_within_7_days_is_shown(self):
        """N6: a completed investigation within COMPLETED_LIVE_DAYS must be shown."""
        fresh = (datetime.datetime.now(datetime.timezone.utc)
                 - datetime.timedelta(days=_mk.COMPLETED_LIVE_DAYS - 1)).isoformat()
        lock = {"investigation_id": f"lock#{self._PATTERN}",
                "investigation_id_ref": _TEST_INVESTIGATION_ID}
        inv = {"investigation_id": _TEST_INVESTIGATION_ID,
               "pattern_id": self._PATTERN, "status": "completed", "requested_at": fresh}
        resp = self._call(self._PATTERN,
                          inv_rows={lock["investigation_id"]: lock,
                                    _TEST_INVESTIGATION_ID: inv})
        body = json.loads(resp["body"])
        assert resp["statusCode"] == 200
        assert body.get("investigation") is not None, (
            "fresh completed investigation should be shown")



# ============================================================================
# §6  Thread detail: query kwargs, version, wrong id, error, forbidden subs
# ============================================================================

class TestThreadDetail:
    _THREAD = "thr-test-001"
    _ITEM = _valid_thread_item()

    def _call(self, thread_id, qs=None, *, items=None, error=None):
        from services.fleet_intelligence import index, lifecycle_cache as _lc, adp_rollup as _ar
        ev = _event("GET", _P + "threads/{threadId}", claims=_ADMIN_CLAIMS,
                    path_params={"threadId": thread_id}, qs=qs or {})
        ev = {**ev, "headers": {"Authorization": "Bearer test-token"}}
        thread_mock = MagicMock()
        if error:
            thread_mock.query.side_effect = error
            thread_mock.get_item.side_effect = error
        else:
            seed = items or [self._ITEM]
            thread_mock.query.return_value = {"Items": seed}
            thread_mock.get_item.return_value = {"Item": seed[0]} if seed else {}
        _now = datetime.datetime.now(datetime.timezone.utc)
        with patch.object(_mk, "_thread_table", return_value=thread_mock), \
             patch.object(_mk, "_investigations_table", return_value=MagicMock()), \
             patch.object(_mk, "_findings_table", return_value=MagicMock()), \
             patch.object(index, "_table", return_value=MagicMock()), \
             patch.object(index, "_scan_cost_rows", return_value=[]), \
             patch.object(_lc, "_client", lambda _c: _FakeS3()), \
             patch.object(_ar, "utcnow", lambda: _now), \
             patch.dict(os.environ, _ENV):
            return index.handler(ev, None), thread_mock

    def test_latest_uses_query_scan_index_forward_false_limit_1(self):
        resp, tmock = self._call(self._THREAD)
        assert resp["statusCode"] == 200
        # The first query reads the version shown; the second the thread's history (below).
        call_kwargs = tmock.query.call_args_list[0][1]
        assert call_kwargs.get("ScanIndexForward") is False
        assert call_kwargs.get("Limit") == 1

    def test_version_param_uses_get_item_with_version_key(self):
        resp, tmock = self._call(self._THREAD, qs={"version": "1"})
        assert resp["statusCode"] == 200
        key = tmock.get_item.call_args[1]["Key"]
        assert key == {"thread_id": self._THREAD, "version": 1}

    def test_item_with_wrong_thread_id_returns_404(self):
        wrong = {**self._ITEM, "thread_id": "thr-other"}
        resp, _ = self._call(self._THREAD, items=[wrong])
        assert resp["statusCode"] == 404

    def test_read_error_returns_503(self):
        resp, _ = self._call(self._THREAD, error=RuntimeError("DDB down"))
        assert resp["statusCode"] == 503
        assert "Couldn't load the record" in json.loads(resp["body"]).get("error", "")

    def test_decided_by_sub_never_in_response_body(self):
        resp, _ = self._call(self._THREAD)
        body_str = resp["body"]
        assert "decided_by_sub" not in body_str
        assert "decidedBySub" not in body_str

    @pytest.mark.parametrize("adp_region,expected", [
        (None,        "us-east-1"),
        ("us-east-1", "us-east-1"),
        ("ap-northeast-1", "ap-northeast-1"),
    ])
    def test_thread_table_region(self, adp_region, expected):
        """N5: _thread_table must pass region_name to boto3.resource."""
        import boto3 as _boto3  # noqa: PLC0415
        captured = {}
        def _fake_resource(svc, region_name=None, **kw):
            captured["region"] = region_name
            tbl = MagicMock()
            tbl.Table.return_value = MagicMock()
            return tbl
        env = {"DIGITAL_THREAD_TABLE_NAME": "adp-staging-digital-thread"}
        if adp_region:
            env["ADP_REGION"] = adp_region
        with patch.object(_boto3, "resource", side_effect=_fake_resource), \
             patch.dict(os.environ, env, clear=False):
            # Remove ADP_REGION when testing the default path
            with patch.dict(os.environ, {} if adp_region else {}, clear=False):
                if not adp_region:
                    os.environ.pop("ADP_REGION", None)
                _mk._thread_table()
        assert captured.get("region") == expected, (
            f"expected region_name={expected!r}, got {captured.get('region')!r}")


# ============================================================================
# §6b  Thread approval: the decision and the approval as two steps
#      (issue 2026-11-12-cs-digital-thread-approval, CMS PO prompt 458)
# ============================================================================

_O1_THREAD = "thread-76cab34980078cce"
_O1_DECIDED_AT = "2026-11-12T00:49:08.083555+00:00"
_O1_APPROVED_AT = "2026-11-12T14:13:53.413037+00:00"


def _o1_version(version: int, **over) -> dict:
    """o1's staging thread as ADP stored it (read 2026-11-12): v1 decided, v2 issued and approved."""
    base = {"thread_id": _O1_THREAD, "version": version, "code_family": "P1B0",
            "cause_dimension": "supplier_lot", "cause_value": "SUP-B/DUI-L05-B",
            "option_remedy_type": "software_update", "decision_outcome": "approved",
            "decided_by_kind": "engineer", "software_campaign_id": "MRD-SW-2026-6D782D",
            "recall_campaign_id": None, "campaign_type": "software_update"}
    if version == 1:
        base.update(status="decided", campaign_status="draft", decided_at=_O1_DECIDED_AT,
                    decided_by_sub="sub-engineer-a")
    else:
        base.update(status="issued", campaign_status="approved", decided_at=_O1_APPROVED_AT,
                    decided_by_sub="sub-engineer-b")
    base.update(over)
    return base


def _step(version, status, campaign_status, decided_at, *, campaign_type="software_update"):
    return {"version": version, "status": status, "campaignType": campaign_type,
            "campaignStatus": campaign_status, "decidedAt": decided_at, "decidedByKind": "engineer"}


class TestThreadApproval:

    def _call(self, *, latest=None, history_pages=None, history_error=None, qs=None, get_item=None,
              thread_id=_O1_THREAD):
        """Query 1 reads the version shown (``latest``); later queries read the history pages."""
        from services.fleet_intelligence import index, lifecycle_cache as _lc, adp_rollup as _ar
        ev = _event("GET", _P + "threads/{threadId}", claims=_ADMIN_CLAIMS,
                    path_params={"threadId": thread_id}, qs=qs or {})
        ev = {**ev, "headers": {"Authorization": "Bearer test-token"}}
        pages = [{"Items": list(p)} if isinstance(p, list) else p for p in (history_pages or [])]
        # DynamoDB returns only the projected attributes on the history query.
        pages = [{**p, "Items": [{k: v for k, v in i.items() if k in _mk.THREAD_HISTORY_ATTRIBUTES}
                                 for i in p.get("Items", [])]} for p in pages]
        responses = ([] if get_item is not None else [{"Items": [latest]}]) + pages
        if history_error is not None:
            responses.append(history_error)
        thread_mock = MagicMock()
        thread_mock.query.side_effect = responses
        thread_mock.get_item.return_value = {"Item": get_item} if get_item is not None else {}
        _now = datetime.datetime.now(datetime.timezone.utc)
        with patch.object(_mk, "_thread_table", return_value=thread_mock), \
             patch.object(_mk, "_investigations_table", return_value=MagicMock()), \
             patch.object(_mk, "_findings_table", return_value=MagicMock()), \
             patch.object(index, "_table", return_value=MagicMock()), \
             patch.object(index, "_scan_cost_rows", return_value=[]), \
             patch.object(_lc, "_client", lambda _c: _FakeS3()), \
             patch.object(_ar, "utcnow", lambda: _now), \
             patch.dict(os.environ, _ENV):
            resp = index.handler(ev, None)
        return resp, thread_mock

    def test_o1_approved_campaign_shows_decision_and_approval(self):
        v1, v2 = _o1_version(1), _o1_version(2)
        resp, tmock = self._call(latest=v2, history_pages=[[v1, v2]])
        assert resp["statusCode"] == 200
        body = json.loads(resp["body"])
        assert body["version"] == 2 and body["status"] == "issued"
        assert body["campaignStatus"] == "approved"
        # The version's own decidedAt is the approval time; the decision keeps v1's.
        assert body["decidedAt"] == _O1_APPROVED_AT
        assert body["decision"] == {"version": 1, "decidedAt": _O1_DECIDED_AT, "decidedByKind": "engineer"}
        assert body["history"] == [
            _step(1, "decided", "draft", _O1_DECIDED_AT),
            _step(2, "issued", "approved", _O1_APPROVED_AT),
        ]
        assert "sub-engineer" not in resp["body"] and "decidedBySub" not in resp["body"]

    def test_history_query_reads_this_thread_oldest_first_without_a_limit(self):
        from boto3.dynamodb.conditions import Key
        v1, v2 = _o1_version(1), _o1_version(2)
        _, tmock = self._call(latest=v2, history_pages=[[v1, v2]])
        assert tmock.query.call_count == 2
        kwargs = tmock.query.call_args_list[1][1]
        assert kwargs["KeyConditionExpression"] == Key("thread_id").eq(_O1_THREAD)
        assert kwargs["ScanIndexForward"] is True
        assert "Limit" not in kwargs and "ExclusiveStartKey" not in kwargs
        # Only the step and decision attributes come back: no decided_by_sub, notes or VIN key.
        names = kwargs["ExpressionAttributeNames"]
        assert sorted(names.values()) == sorted([
            "thread_id", "version", "status", "campaign_type", "campaign_status", "decided_at",
            "decided_by_kind", "software_campaign_id", "recall_campaign_id"])
        assert sorted(kwargs["ProjectionExpression"].split(", ")) == sorted(names)
        assert not any(k.startswith("#n") for k in names)  # boto3's key-condition placeholders

    def test_history_query_serialises_with_boto3s_key_condition_placeholders(self):
        """A real boto3 Table: the request DynamoDB would get merges the projection's names
        with the key condition's own (captured at botocore's before-call, after boto3's transform)."""
        import boto3
        sent: dict = {}

        def _before_call(params, **_kw):
            sent.update(json.loads(params["body"]))
            http = MagicMock(status_code=200, headers={})
            return http, {"Items": [{"thread_id": {"S": _O1_THREAD}, "version": {"N": "1"}}],
                          "ResponseMetadata": {"HTTPStatusCode": 200}}

        table = boto3.resource("dynamodb", region_name="us-east-1",
                               aws_access_key_id="x", aws_secret_access_key="x").Table("t")
        table.meta.client.meta.events.register("before-call.dynamodb.Query", _before_call)
        items = _mk._thread_versions(table, _O1_THREAD)
        assert sent["KeyConditionExpression"] == "#n0 = :v0"
        assert sent["ExpressionAttributeValues"] == {":v0": {"S": _O1_THREAD}}
        assert sent["ExpressionAttributeNames"] == {
            "#n0": "thread_id", **{f"#h{i}": a for i, a in enumerate(_mk.THREAD_HISTORY_ATTRIBUTES)}}
        assert sent["ProjectionExpression"] == ", ".join(f"#h{i}" for i in range(9))
        assert sent["ScanIndexForward"] is True
        assert [int(i["version"]) for i in items] == [1]

    def test_history_follows_every_query_page(self):
        v1, v2 = _o1_version(1), _o1_version(2)
        last_key = {"thread_id": _O1_THREAD, "version": 1}
        resp, tmock = self._call(latest=v2, history_pages=[
            {"Items": [v1], "LastEvaluatedKey": last_key}, {"Items": [v2]}])
        body = json.loads(resp["body"])
        assert [s["version"] for s in body["history"]] == [1, 2]
        assert body["decision"]["decidedAt"] == _O1_DECIDED_AT
        assert tmock.query.call_args_list[2][1]["ExclusiveStartKey"] == last_key

    def test_a_later_pages_versions_are_used(self):
        """Page 2 holds a version only it carries: the decision and a history step come from it."""
        other = _o1_version(1, software_campaign_id="MRD-SW-2026-OTHER",
                            decided_at="2026-11-11T09:00:00+00:00")
        named = _o1_version(2, status="decided", campaign_status="draft", decided_at=_O1_DECIDED_AT)
        issued = _o1_version(3)
        resp, _ = self._call(latest=issued, history_pages=[
            {"Items": [other], "LastEvaluatedKey": {"thread_id": _O1_THREAD, "version": 1}},
            {"Items": [named, issued]}])
        body = json.loads(resp["body"])
        assert body["decision"] == {"version": 2, "decidedAt": _O1_DECIDED_AT, "decidedByKind": "engineer"}
        assert [s["version"] for s in body["history"]] == [1, 2, 3]

    def test_a_history_past_the_page_cap_is_a_failed_read(self):
        page = {"Items": [_o1_version(1)], "LastEvaluatedKey": {"thread_id": _O1_THREAD, "version": 1}}
        resp, tmock = self._call(latest=_o1_version(2), history_pages=[page] * 6)
        assert resp["statusCode"] == 503
        assert json.loads(resp["body"]) == {"error": "Couldn't load the record"}
        assert tmock.query.call_count == 1 + _mk.MAX_THREAD_VERSION_PAGES
        assert _mk.MAX_THREAD_VERSION_PAGES == 5

    def test_a_history_ending_on_the_last_allowed_page_is_read(self):
        lek = {"thread_id": _O1_THREAD, "version": 1}
        pages = [{"Items": [], "LastEvaluatedKey": lek}] * 4 + [{"Items": [_o1_version(1), _o1_version(2)]}]
        resp, tmock = self._call(latest=_o1_version(2), history_pages=pages)
        assert resp["statusCode"] == 200
        assert json.loads(resp["body"])["decision"]["version"] == 1
        assert tmock.query.call_count == 1 + 5

    def test_decision_is_the_first_decided_version_naming_the_campaign_as_adp_takes_it(self):
        first = _o1_version(1)
        again = _o1_version(2, status="decided", campaign_status="draft",
                            decided_at="2026-11-12T05:00:00+00:00")
        issued = _o1_version(3)
        resp, _ = self._call(latest=issued, history_pages=[[first, again, issued]])
        assert json.loads(resp["body"])["decision"]["version"] == 1

    def test_version_1_lists_only_its_own_step(self):
        v1, v2 = _o1_version(1), _o1_version(2)
        resp, _ = self._call(get_item=v1, qs={"version": "1"}, history_pages=[[v1, v2]])
        body = json.loads(resp["body"])
        assert body["campaignStatus"] == "draft"
        assert body["decision"] == {"version": 1, "decidedAt": _O1_DECIDED_AT, "decidedByKind": "engineer"}
        assert body["history"] == [_step(1, "decided", "draft", _O1_DECIDED_AT)]

    def test_issued_recall_takes_its_decision_from_the_recall_id(self):
        rc = {"software_campaign_id": None, "recall_campaign_id": "MRD-2026-001",
              "campaign_type": "hardware_recall", "option_remedy_type": "hardware_recall"}
        v1 = _o1_version(1, **rc)
        v2 = _o1_version(2, **rc, campaign_status="issued")
        resp, _ = self._call(latest=v2, history_pages=[[v1, v2]])
        body = json.loads(resp["body"])
        assert body["campaignStatus"] == "issued"
        assert body["decision"]["version"] == 1
        assert body["history"][1] == _step(2, "issued", "issued", _O1_APPROVED_AT,
                                           campaign_type="hardware_recall")

    def test_decision_is_the_version_that_named_the_issued_campaign(self):
        other = _o1_version(1, software_campaign_id="MRD-SW-2026-OTHER",
                            decided_at="2026-11-11T09:00:00+00:00")
        named = _o1_version(2, status="decided", campaign_status="draft", decided_at=_O1_DECIDED_AT)
        issued = _o1_version(3)
        resp, _ = self._call(latest=issued, history_pages=[[other, named, issued]])
        body = json.loads(resp["body"])
        assert body["decision"] == {"version": 2, "decidedAt": _O1_DECIDED_AT, "decidedByKind": "engineer"}
        assert [s["version"] for s in body["history"]] == [1, 2, 3]

    def test_decision_never_comes_from_a_later_version(self):
        later = _o1_version(3, status="decided", campaign_status="draft",
                            decided_at="2026-11-13T09:00:00+00:00")
        resp, _ = self._call(get_item=_o1_version(2), qs={"version": "2"},
                             history_pages=[[_o1_version(2), later]])
        body = json.loads(resp["body"])
        assert body["decision"] is None
        assert [s["version"] for s in body["history"]] == [2]

    def test_issued_version_with_no_deciding_version_has_no_decision(self):
        v2 = _o1_version(2)
        resp, _ = self._call(latest=v2, history_pages=[[v2]])
        body = json.loads(resp["body"])
        assert resp["statusCode"] == 200
        assert body["decision"] is None
        assert body["history"] == [_step(2, "issued", "approved", _O1_APPROVED_AT)]

    def test_shown_version_joins_the_history_when_the_history_read_missed_it(self):
        v1, v2 = _o1_version(1), _o1_version(2)
        resp, _ = self._call(latest=v2, history_pages=[[v1]])
        body = json.loads(resp["body"])
        assert [s["version"] for s in body["history"]] == [1, 2]

    def test_another_threads_version_never_joins_the_history(self):
        v1 = _o1_version(1, thread_id="thread-other")
        v2 = _o1_version(2)
        resp, _ = self._call(latest=v2, history_pages=[[v1, v2]])
        body = json.loads(resp["body"])
        assert body["decision"] is None
        assert [s["version"] for s in body["history"]] == [2]

    def test_history_lists_at_most_the_latest_twenty_steps(self):
        versions = [_o1_version(1)] + [
            _o1_version(n, status="decided", campaign_status="draft",
                        software_campaign_id=f"MRD-SW-2026-{n:06d}") for n in range(2, 25)]
        resp, _ = self._call(latest=versions[-1], history_pages=[versions])
        body = json.loads(resp["body"])
        assert [s["version"] for s in body["history"]] == list(range(5, 25))
        assert _mk.MAX_THREAD_HISTORY == 20

    def test_history_read_error_returns_503(self):
        resp, _ = self._call(latest=_o1_version(2), history_error=RuntimeError("DDB down"))
        assert resp["statusCode"] == 503
        assert json.loads(resp["body"]) == {"error": "Couldn't load the record"}

    def test_unknown_campaign_status_in_a_step_reads_as_null(self):
        v1 = _o1_version(1, campaign_status="cancelled")
        resp, _ = self._call(latest=_o1_version(2), history_pages=[[v1, _o1_version(2)]])
        body = json.loads(resp["body"])
        assert body["history"][0]["campaignStatus"] is None


@pytest.mark.parametrize("stored,expected", [
    ("draft", "draft"), ("issued", "issued"), ("approved", "approved"),
    ("generated", None), ("cancelled", None), (None, None), ("", None),
])
def test_thread_list_item_campaign_status(stored, expected):
    """The statuses ADP's thread writer writes reach the list; anything else reads as null."""
    assert _mk.project_thread_item({"campaignStatus": stored})["campaignStatus"] == expected


# ============================================================================
# §7  Investigation read: id validation, staleness, Finding scope/agent/kind
# ============================================================================

class TestInvestigationRead:
    _GOOD_ID = _TEST_INVESTIGATION_ID

    def _call(self, inv_id, *, inv_row=None, finding=None):
        ev = _event("GET", _P + "investigations/{investigationId}", claims=_ADMIN_CLAIMS,
                    path_params={"investigationId": inv_id})
        return _invoke_multi(ev, inv_rows={inv_id: inv_row} if inv_row else {},
                             finding_rows=[finding] if finding else [])

    def test_non_uuid_id_400_no_table_call(self):
        # Call read_investigation directly; the id-shape check fires before any table access.
        _, err = _mk.read_investigation("not-a-uuid")
        assert err is not None and err["statusCode"] == 400

    def test_lock_prefix_id_400(self):
        ev = _event("GET", _P + "investigations/{investigationId}", claims=_ADMIN_CLAIMS,
                    path_params={"investigationId": "lock#pat-1"})
        resp = _invoke_multi(ev)
        assert resp["statusCode"] == 400

    def test_queued_older_than_7200s_reported_as_failed(self):
        old = (datetime.datetime.now(datetime.timezone.utc)
               - datetime.timedelta(seconds=_mk.STALE_QUEUED_AGE_SECONDS + 10)).isoformat()
        row = {**_valid_investigation_row(),
               "status": "queued", "requested_at": old, "queued_at": old,
               "finding_id": None}
        resp = self._call(self._GOOD_ID, inv_row=row)
        body = json.loads(resp["body"])
        assert body["status"] == "failed"
        assert body["failureReason"] == _mk.FAILURE_SENTENCE

    def test_running_older_than_960s_reported_as_failed(self):
        old = (datetime.datetime.now(datetime.timezone.utc)
               - datetime.timedelta(seconds=_mk.STALE_RUNNING_AGE_SECONDS + 10)).isoformat()
        row = {**_valid_investigation_row(),
               "status": "running", "started_at": old, "finding_id": None}
        resp = self._call(self._GOOD_ID, inv_row=row)
        assert json.loads(resp["body"])["status"] == "failed"

    def test_finding_with_fleet_id_scope_returns_null_result(self):
        row = _valid_investigation_row()
        f = {**_valid_investigation_finding(),
             "scope": {"fleet_id": "flt-bad"}}
        resp = self._call(self._GOOD_ID, inv_row=row, finding=f)
        assert json.loads(resp["body"])["result"] is None

    def test_finding_with_other_agent_returns_null_result(self):
        row = _valid_investigation_row()
        f = {**_valid_investigation_finding(), "agent_id": "agent-other"}
        resp = self._call(self._GOOD_ID, inv_row=row, finding=f)
        assert json.loads(resp["body"])["result"] is None

    def test_finding_with_other_kind_returns_null_result(self):
        row = _valid_investigation_row()
        f = {**_valid_investigation_finding(), "finding_kind": "quality.issue"}
        resp = self._call(self._GOOD_ID, inv_row=row, finding=f)
        assert json.loads(resp["body"])["result"] is None

    def test_finding_id_mismatch_returns_null_result(self):
        row = _valid_investigation_row()
        f = {**_valid_investigation_finding(), "finding_id": "FIND-other-9999"}
        resp = self._call(self._GOOD_ID, inv_row=row, finding=f)
        assert json.loads(resp["body"])["result"] is None

    def test_completed_result_maps_option_cost_fields(self):
        row = _valid_investigation_row()
        f = _valid_investigation_finding()
        resp = self._call(self._GOOD_ID, inv_row=row, finding=f)
        body = json.loads(resp["body"])
        assert body["result"] is not None
        opts = body["result"]["options"]
        assert opts
        opt = opts[0]
        assert "partsCostPerVehicleUsd" in opt
        assert "totalRemedyCostUsd" in opt
        assert "totalCost" not in opt

    def test_vin_list_avx_real_sample_shape(self):
        """A-W5: model_year='2024' (string) → modelYear=2024; build_month='2024-07-15' → '2024-07'."""
        row = _valid_investigation_row()
        f = _valid_investigation_finding()
        # Inject AVX's real affected_vins sample shape (CAST results from readers.py)
        f["evidence"].append({
            "kind": "quality.affected_vins",
            "value": {
                "count": 1,
                "sample": [{"vin": "MRDNAZ2024000002", "model": "Azimuth",
                             "model_year": "2024", "plant": "CGA",
                             "build_month": "2024-07-15", "component_lot": "L-01"}],
            },
        })
        resp = self._call(self._GOOD_ID, inv_row=row, finding=f)
        body = json.loads(resp["body"])
        assert body["result"] is not None
        affected = body["result"]["affectedVins"]
        assert affected["count"] == 1
        s = affected["sample"][0]
        assert s["modelYear"] == 2024, f"expected int 2024, got {s['modelYear']!r}"
        assert s["buildMonth"] == "2024-07", f"expected '2024-07', got {s['buildMonth']!r}"

    def test_requested_by_never_in_response(self):
        row = _valid_investigation_row()
        resp = self._call(self._GOOD_ID, inv_row=row)
        assert "requested_by" not in resp["body"]
        assert "requestedBy" not in resp["body"]



# ============================================================================
# §8  Start investigation: edge cases and AVX forwarding contract
# ============================================================================

class TestStart:
    _ROUTE = ("POST", _P + "patterns/{patternId}/investigations")
    _PAT = "pat-test-001"
    _S3  = property(lambda self: _make_s3_artifact(_PATTERNS_CACHE_KEY, [_valid_pattern_row(self._PAT)]))

    def _ev(self, claims=None, *, pat=None, body=None, no_token=False):
        ev = _event(self._ROUTE[0], self._ROUTE[1],
                    claims=claims or _ADMIN_PE_CLAIMS,
                    path_params={"patternId": pat or self._PAT},
                    body=body)
        if not no_token:
            ev["headers"] = {"Authorization": "Bearer caller-token"}
        return ev

    def test_pattern_absent_from_cache_404_no_avx(self):
        ev = self._ev(pat="pat-missing")
        resp = _invoke(ev, s3_objects=self._S3)
        assert resp["statusCode"] == 404

    def test_cache_unavailable_503(self):
        ev = self._ev()
        resp = _invoke(ev)  # no s3 seed → "not_computed"
        assert resp["statusCode"] == 503

    def test_body_field_returns_400(self):
        ev = self._ev(body={"extra": "field"})
        resp = _invoke(ev, s3_objects=self._S3, avx_response=_AVX_START_202, avx_status=202)
        assert resp["statusCode"] == 400

    def test_avx_202_returns_202_camelcase(self):
        ev = self._ev()
        resp = _invoke(ev, s3_objects=self._S3, avx_response=_AVX_START_202, avx_status=202)
        assert resp["statusCode"] == 202
        body = json.loads(resp["body"])
        assert "investigationId" in body
        assert body.get("status") == "queued"

    def test_avx_200_existing_returns_200_existing_true(self):
        avx = {**_AVX_START_202, "status": "queued"}
        ev = self._ev()
        resp = _invoke(ev, s3_objects=self._S3, avx_response=avx, avx_status=200)
        assert resp["statusCode"] == 200
        assert json.loads(resp["body"]).get("existing") is True

    def test_avx_429_returns_429_error_and_avx_status_only(self):
        ev = self._ev()
        resp = _invoke(ev, s3_objects=self._S3, avx_response={"error": "rate_exceeded"}, avx_status=429)
        assert resp["statusCode"] == 429
        body = json.loads(resp["body"])
        assert "error" in body and "avxStatus" in body
        assert "investigationId" not in body and "data" not in body

    def test_avx_403_returns_population_forbidden_message(self):
        ev = self._ev()
        resp = _invoke(ev, s3_objects=self._S3, avx_response={"error": "forbidden"}, avx_status=403)
        assert resp["statusCode"] == 403
        assert json.loads(resp["body"]).get("error") == _POPULATION_403_MSG

    def test_avx_url_error_returns_503(self):
        import urllib.error
        from services.fleet_intelligence import lifecycle_cache as _lc, adp_rollup as _ar
        ev = self._ev()
        ev = {**ev, "headers": {"Authorization": "Bearer caller-token"}}
        s3 = _FakeS3(self._S3)
        _now = datetime.datetime.now(datetime.timezone.utc)
        def _raise(*a, **kw): raise urllib.error.URLError("timeout")
        with patch.object(_mk, "_investigations_table", return_value=MagicMock()), \
             patch.object(_mk, "_findings_table", return_value=MagicMock()), \
             patch.object(_lc, "_client", lambda _c: s3), \
             patch.object(_ar, "utcnow", lambda: _now), \
             patch.dict(os.environ, _ENV), \
             patch.object(_urllib_req.OpenerDirector, "open", _raise):
            resp = _mk.handle(ev, "POST", self._ROUTE[1],
                              {"patternId": self._PAT}, {}, None)
        assert resp["statusCode"] == 503

    def test_forwarded_request_method_url_body_token(self):
        from services.fleet_intelligence import lifecycle_cache as _lc, adp_rollup as _ar
        ev = self._ev()
        ev = {**ev, "headers": {"Authorization": "Bearer caller-token"}}
        captured = {}
        def _fake_open(self_opener, req, timeout=None):
            captured["req"] = req
            return _FakeAvxResponse(_AVX_START_202, 202)
        s3 = _FakeS3(self._S3)
        _now = datetime.datetime.now(datetime.timezone.utc)
        with patch.object(_mk, "_investigations_table", return_value=MagicMock()), \
             patch.object(_mk, "_findings_table", return_value=MagicMock()), \
             patch.object(_lc, "_client", lambda _c: s3), \
             patch.object(_ar, "utcnow", lambda: _now), \
             patch.dict(os.environ, _ENV), \
             patch.object(_urllib_req.OpenerDirector, "open", _fake_open):
            _mk.handle(ev, "POST", self._ROUTE[1], {"patternId": self._PAT}, {}, None)
        req = captured["req"]
        assert req.get_method() == "POST"
        assert req.full_url == "https://avx.test.invalid/staging/investigations"
        assert json.loads(req.data) == {"pattern_id": self._PAT}
        assert req.get_header("Authorization") == "caller-token"

    @pytest.mark.no_default_admin_claims
    def test_no_token_returns_401(self):
        ev = self._ev(no_token=True)
        ev["headers"] = {}  # explicit empty headers so _invoke doesn't inject one
        resp = _invoke(ev, s3_objects=self._S3)
        assert resp["statusCode"] == 401



# ============================================================================
# §9-11  Decision, Decline, Issue
# ============================================================================

class TestDecision:
    _ID = _TEST_INVESTIGATION_ID

    def _call(self, body, *, finding=None, avx_resp=None):
        f = finding if finding is not None else _valid_investigation_finding()
        ev = _event("POST", _P + "investigations/{investigationId}/decision",
                    claims=_ADMIN_PE_CLAIMS, path_params={"investigationId": self._ID},
                    body=body)
        return _invoke_multi(ev, inv_rows={self._ID: _valid_investigation_row()},
                             finding_rows=[f],
                             avx_response=avx_resp or {"action_id": "act-1",
                                           "action_kind": "record_engineering_decision",
                                           "status": "approved", "decision": "approved"},
                             avx_status=200)

    def test_option_id_not_in_options_400_no_avx(self):
        resp = _invoke_multi(
            _event("POST", _P + "investigations/{investigationId}/decision",
                   claims=_ADMIN_PE_CLAIMS, path_params={"investigationId": self._ID},
                   body={"optionId": "opt-missing"}),
            inv_rows={self._ID: _valid_investigation_row()},
            finding_rows=[_valid_investigation_finding()])
        assert resp["statusCode"] == 400

    def test_notes_1001_chars_400(self):
        resp = self._call({"notes": "x" * 1001})
        assert resp["statusCode"] == 400

    def test_unknown_body_key_400(self):
        resp = self._call({"optionId": "opt-1", "extra": "bad"})
        assert resp["statusCode"] == 400

    def test_forwarded_body_structure(self):
        from services.fleet_intelligence import lifecycle_cache as _lc, adp_rollup as _ar
        ev = _event("POST", _P + "investigations/{investigationId}/decision",
                    claims=_ADMIN_PE_CLAIMS, path_params={"investigationId": self._ID},
                    body={"optionId": "opt-1", "notes": "look good"})
        ev = {**ev, "headers": {"Authorization": "Bearer pe-token"}}
        captured = {}
        def _fake_open(self_opener, req, timeout=None):
            captured["body"] = json.loads(req.data)
            captured["path"] = req.full_url
            return _FakeAvxResponse({"action_id": "a1", "action_kind": "record_engineering_decision",
                                      "status": "approved", "decision": "approved"}, 200)
        _now = datetime.datetime.now(datetime.timezone.utc)
        f = _valid_investigation_finding()
        fid = f["finding_id"]
        inv_mock = MagicMock()
        inv_mock.get_item.return_value = {}
        find_mock = MagicMock()
        find_mock.query.return_value = {"Items": [f]}
        with patch.object(_mk, "_investigations_table", return_value=inv_mock), \
             patch.object(_mk, "_findings_table", return_value=find_mock), \
             patch.object(_lc, "_client", lambda _c: _FakeS3()), \
             patch.object(_ar, "utcnow", lambda: _now), \
             patch.dict(os.environ, _ENV), \
             patch.object(_urllib_req.OpenerDirector, "open", _fake_open):
            _mk.handle(ev, "POST", _P + "investigations/{investigationId}/decision",
                       {"investigationId": self._ID}, {}, {"optionId": "opt-1", "notes": "look good"})
        b = captured["body"]
        assert b.get("action_kind") == "record_engineering_decision"
        assert b.get("target_system") == "adp"
        assert set(b.get("parameters", {}).keys()) == {"option_id", "notes"}
        assert f"/{fid}/approve" in captured.get("path", "")

    def test_200_answer_has_allowed_keys_only(self):
        resp = self._call({"optionId": "opt-1"})
        body = json.loads(resp["body"])
        assert resp["statusCode"] == 200
        assert set(body.keys()) <= {"actionId", "actionKind", "status", "decision", "failureReason"}
        assert "decided_by" not in resp["body"] and "decidedBy" not in resp["body"]

    def test_refused_with_section10a_sentence_shows_failure_reason(self):
        """A-W6/W2: newest audit-trail entry's §10a sentence is shown; older entry loses."""
        older = "CMS cannot carry out this action yet."
        newest = "AVX could not complete this action."
        avx_resp = {
            "action_id": "act-x", "action_kind": "record_engineering_decision",
            "status": "refused",
            "audit_trail": [
                {"event": "refused", "failure_reason": older},
                {"event": "refused", "failure_reason": newest},
            ],
        }
        resp = self._call({"optionId": "opt-1"}, avx_resp=avx_resp)
        body = json.loads(resp["body"])
        assert body.get("failureReason") == newest, (
            f"expected newest sentence, got {body.get('failureReason')!r}")

    def test_only_older_entry_has_sentence_returns_null(self):
        """A-W2: if only the older entry has a §10a sentence the newest entry wins (null)."""
        avx_resp = {
            "action_id": "act-x", "action_kind": "record_engineering_decision",
            "status": "refused",
            "audit_trail": [
                {"event": "refused", "failure_reason": "AVX could not complete this action."},
                {"event": "updated"},
            ],
        }
        resp = self._call({"optionId": "opt-1"}, avx_resp=avx_resp)
        body = json.loads(resp["body"])
        assert body.get("failureReason") is None, (
            f"expected null (newest has no sentence), got {body.get('failureReason')!r}")

    def test_non_matching_failure_reason_returns_null(self):
        """A-W6: a reason that doesn't match §10a (e.g. a raw exception message) → null."""
        avx_resp = {
            "action_id": "act-x", "action_kind": "record_engineering_decision",
            "status": "refused",
            "audit_trail": [{"event": "refused", "failure_reason": "ConnectionError: timeout"}],
        }
        resp = self._call({"optionId": "opt-1"}, avx_resp=avx_resp)
        body = json.loads(resp["body"])
        assert body.get("failureReason") is None


class TestDecline:
    _ID = _TEST_INVESTIGATION_ID

    def _call(self, body, *, avx_resp=None):
        f = _valid_investigation_finding()
        ev = _event("POST", _P + "investigations/{investigationId}/decline",
                    claims=_ADMIN_PE_CLAIMS, path_params={"investigationId": self._ID},
                    body=body)
        return _invoke_multi(ev, inv_rows={self._ID: _valid_investigation_row()},
                             finding_rows=[f],
                             avx_response=avx_resp or {"action_id": "act-2",
                                                        "action_kind": "decline",
                                                        "status": "declined", "decision": "declined"},
                             avx_status=200)

    def test_reason_501_chars_400(self):
        assert self._call({"reason": "r" * 501})["statusCode"] == 400

    def test_forwarded_to_decline_path_with_reason(self):
        from services.fleet_intelligence import lifecycle_cache as _lc, adp_rollup as _ar
        ev = _event("POST", _P + "investigations/{investigationId}/decline",
                    claims=_ADMIN_PE_CLAIMS, path_params={"investigationId": self._ID},
                    body={"reason": "design change"})
        ev = {**ev, "headers": {"Authorization": "Bearer pe-token"}}
        captured = {}
        def _fake_open(self_opener, req, timeout=None):
            captured["path"] = req.full_url; captured["body"] = json.loads(req.data)
            return _FakeAvxResponse({"action_id": "a2", "action_kind": "decline",
                                      "status": "declined", "decision": "declined"}, 200)
        f = _valid_investigation_finding()
        find_mock = MagicMock(); find_mock.query.return_value = {"Items": [f]}
        _now = datetime.datetime.now(datetime.timezone.utc)
        with patch.object(_mk, "_investigations_table", return_value=MagicMock()), \
             patch.object(_mk, "_findings_table", return_value=find_mock), \
             patch.object(_lc, "_client", lambda _c: _FakeS3()), \
             patch.object(_ar, "utcnow", lambda: _now), \
             patch.dict(os.environ, _ENV), \
             patch.object(_urllib_req.OpenerDirector, "open", _fake_open):
            _mk.handle(ev, "POST", _P + "investigations/{investigationId}/decline",
                       {"investigationId": self._ID}, {}, {"reason": "design change"})
        assert "/decline" in captured.get("path", "")
        assert captured["body"] == {"reason": "design change"}

    def test_forwarded_empty_body_when_no_reason(self):
        from services.fleet_intelligence import lifecycle_cache as _lc, adp_rollup as _ar
        ev = _event("POST", _P + "investigations/{investigationId}/decline",
                    claims=_ADMIN_PE_CLAIMS, path_params={"investigationId": self._ID}, body={})
        ev = {**ev, "headers": {"Authorization": "Bearer pe-token"}}
        captured = {}
        def _fake_open(s, req, timeout=None):
            captured["body"] = json.loads(req.data)
            return _FakeAvxResponse({"action_id": "a3", "action_kind": "decline",
                                      "status": "declined", "decision": "declined"}, 200)
        f = _valid_investigation_finding()
        find_mock = MagicMock(); find_mock.query.return_value = {"Items": [f]}
        _now = datetime.datetime.now(datetime.timezone.utc)
        with patch.object(_mk, "_investigations_table", return_value=MagicMock()), \
             patch.object(_mk, "_findings_table", return_value=find_mock), \
             patch.object(_lc, "_client", lambda _c: _FakeS3()), \
             patch.object(_ar, "utcnow", lambda: _now), \
             patch.dict(os.environ, _ENV), \
             patch.object(_urllib_req.OpenerDirector, "open", _fake_open):
            _mk.handle(ev, "POST", _P + "investigations/{investigationId}/decline",
                       {"investigationId": self._ID}, {}, {})
        assert captured["body"] == {}


class TestIssue:
    _THREAD = "thr-test-001"

    def _issue_finding(self, action_kind="issue_recall"):
        from services.fleet_intelligence import maker as m
        fk = m.compute_finding_key(agent_id=m.QUALITY_AGENT, scope_field="population_id",
                                    scope_value=m.POPULATION_ID, finding_kind=m.ISSUE_KIND,
                                    subject_key=f"{self._THREAD}/issue")
        return {"finding_id": "FIND-issue-001", "finding_key": fk,
                "agent_id": m.QUALITY_AGENT, "finding_kind": m.ISSUE_KIND,
                "scope": {"population_id": m.POPULATION_ID},
                "recommended_action": {"action_kind": action_kind, "target_system": "adp",
                                       "parameters": {}}}

    def _call(self, body, *, finding=None):
        f = finding
        ev = _event("POST", _P + "threads/{threadId}/issue",
                    claims=_ADMIN_PE_CLAIMS, path_params={"threadId": self._THREAD}, body=body)
        return _invoke_multi(ev, finding_rows=[f] if f else [],
                             avx_response={"action_id": "act-3", "action_kind": "issue_recall",
                                           "status": "approved", "decision": "approved"},
                             avx_status=200)

    def test_no_issue_finding_returns_409(self):
        assert self._call({})["statusCode"] == 409

    def test_issue_recall_action_kind_forwarded(self):
        resp = self._call({}, finding=self._issue_finding("issue_recall"))
        assert resp["statusCode"] == 200

    @pytest.mark.parametrize("action_kind", ["issue_recall", "issue_software_campaign"])
    def test_issue_forward_url_and_body(self, action_kind):
        """N2: issue must POST to /findings/{id}/approve with the right body."""
        from services.fleet_intelligence import lifecycle_cache as _lc, adp_rollup as _ar
        f = self._issue_finding(action_kind)
        finding_id = f["finding_id"]
        ev = _event("POST", _P + "threads/{threadId}/issue",
                    claims=_ADMIN_PE_CLAIMS, path_params={"threadId": self._THREAD}, body={})
        ev = {**ev, "headers": {"Authorization": "Bearer pe-token"}}
        captured = {}
        def _fake_open(s, req, timeout=None):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data)
            return _FakeAvxResponse({"action_id": "act-3", "action_kind": action_kind,
                                      "status": "approved", "decision": "approved"}, 200)
        find_mock = MagicMock()
        find_mock.query.return_value = {"Items": [f]}
        _now = datetime.datetime.now(datetime.timezone.utc)
        with patch.object(_mk, "_investigations_table", return_value=MagicMock()), \
             patch.object(_mk, "_findings_table", return_value=find_mock), \
             patch.object(_lc, "_client", lambda _c: _FakeS3()), \
             patch.object(_ar, "utcnow", lambda: _now), \
             patch.dict(os.environ, _ENV), \
             patch.object(_urllib_req.OpenerDirector, "open", _fake_open):
            _mk.handle(ev, "POST", _P + "threads/{threadId}/issue",
                       {"threadId": self._THREAD}, {}, {})
        assert captured["url"].endswith(f"/{finding_id}/approve"), (
            f"expected /approve, got {captured['url']!r}")
        assert captured["body"] == {"action_kind": action_kind, "target_system": "adp", "parameters": {}}, (
            f"unexpected body: {captured['body']!r}")

    def test_other_action_kind_returns_409(self):
        resp = self._call({}, finding=self._issue_finding("record_engineering_decision"))
        assert resp["statusCode"] == 409

    def test_body_field_returns_400(self):
        resp = self._call({"extra": "field"}, finding=self._issue_finding())
        assert resp["statusCode"] == 400

    @pytest.mark.parametrize("code", ["second_engineer_required", "decider_not_recorded"])
    def test_two_person_rule_409_code_passes_through(self, code):
        """AVX's two-person-rule refusal reaches CS as 409 + the code, which CS words.

        CMS issue 2026-11-10-cs-issue-refusal-wording; AVX `_second_engineer_refusal`.
        Control leg first: the same route forwards and answers 200 when AVX approves.
        """
        f = self._issue_finding()
        ok = self._call({}, finding=f)
        assert ok["statusCode"] == 200
        ev = _event("POST", _P + "threads/{threadId}/issue",
                    claims=_ADMIN_PE_CLAIMS, path_params={"threadId": self._THREAD}, body={})
        resp = _invoke_multi(ev, finding_rows=[f],
                             avx_response={"error": code, "reason": "AVX sentence the maker drops."},
                             avx_status=409)
        assert resp["statusCode"] == 409
        assert json.loads(resp["body"]) == {"error": code, "avxStatus": 409}



# ============================================================================
# Security review G8 cycle 1: the forwarded engineer token can't leave the AVX endpoint
# ============================================================================

class TestAvxForwardingSafety:
    """M-s1a-5: a Finding id is URL-encoded on every write route, so a `/`, `?`, `#` or `@` in it
    can't add a path, a query, a fragment or userinfo to the AVX URL. M-s1a-4: the opener never
    follows a redirect, because urllib would copy the Authorization header onto the new URL."""

    _ID = _TEST_INVESTIGATION_ID
    _THREAD = "thr-test-001"
    _EVIL = "fnd/../x?y=1#z@evil.example"

    def _forward_url(self, route: str, path_params: dict, body: dict, finding: dict) -> str:
        from services.fleet_intelligence import lifecycle_cache as _lc, adp_rollup as _ar
        ev = _event("POST", _P + route, claims=_ADMIN_PE_CLAIMS, path_params=path_params, body=body)
        ev = {**ev, "headers": {"Authorization": "Bearer pe-token"}}
        captured: dict = {}

        def _fake_open(s, req, timeout=None):
            captured["url"] = req.full_url
            return _FakeAvxResponse({"action_id": "a1", "action_kind": "record_engineering_decision",
                                     "status": "approved", "decision": "approved"}, 200)
        find_mock = MagicMock()
        find_mock.query.return_value = {"Items": [finding]}
        inv_mock = MagicMock()
        inv_mock.get_item.return_value = {}
        _now = datetime.datetime.now(datetime.timezone.utc)
        with patch.object(_mk, "_investigations_table", return_value=inv_mock), \
             patch.object(_mk, "_findings_table", return_value=find_mock), \
             patch.object(_lc, "_client", lambda _c: _FakeS3()), \
             patch.object(_ar, "utcnow", lambda: _now), \
             patch.dict(os.environ, _ENV), \
             patch.object(_urllib_req.OpenerDirector, "open", _fake_open):
            resp = _mk.handle(ev, "POST", _P + route, path_params, {}, body)
        assert resp["statusCode"] == 200, resp
        return captured["url"]

    @pytest.mark.parametrize("route,verb", [
        ("investigations/{investigationId}/decision", "approve"),
        ("investigations/{investigationId}/decline", "decline"),
        ("threads/{threadId}/issue", "approve"),
    ])
    def test_finding_id_is_url_encoded_on_every_write_route(self, route, verb):
        import urllib.parse as _up
        if route.startswith("threads/"):
            finding = {**TestIssue()._issue_finding("issue_recall"), "finding_id": self._EVIL}
            params, body = {"threadId": self._THREAD}, {}
        else:
            finding = {**_valid_investigation_finding(), "finding_id": self._EVIL}
            params, body = {"investigationId": self._ID}, {}
        url = self._forward_url(route, params, body, finding)
        expected = (_ENV["AVX_API_ENDPOINT"] + "/findings/" + _up.quote(self._EVIL, safe="")
                    + "/" + verb)
        assert url == expected, f"forwarded URL {url!r}, expected {expected!r}"
        parts = _up.urlsplit(url)
        assert parts.netloc == "avx.test.invalid" and not parts.query and not parts.fragment, parts

    def test_call_avx_sends_through_the_no_redirect_opener(self):
        """Security review G8 cycle 2 W1: the redirect test above checks `_OPENER`, so it would
        stay green if `call_avx` stopped using it (mutant M-c2-opener-urlopen). Bind the call
        site: `call_avx` must send through `_mk._OPENER` and never through `urlopen`."""
        sent: list = []

        class _RecordingOpener:
            def open(self, req, timeout=None):
                sent.append((req.full_url, req.get_header("Authorization")))
                return _FakeAvxResponse({"ok": True}, 200)

        def _no_urlopen(*a, **kw):
            raise OSError("call_avx bypassed the no-redirect opener")

        with patch.dict(os.environ, _ENV), \
             patch.object(_mk, "_OPENER", _RecordingOpener()), \
             patch.object(_urllib_req, "urlopen", _no_urlopen):
            try:
                status, _ = _mk.call_avx("POST", "/findings/f1/approve", "pe-token", {})
            except _mk.AvxUnavailable:
                status = None
        assert sent == [(_ENV["AVX_API_ENDPOINT"] + "/findings/f1/approve", "pe-token")], sent
        assert status == 200

    def test_opener_never_follows_a_redirect(self):
        import http.server
        import threading
        import urllib.error
        hits: list = []

        class _Target(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                hits.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.end_headers()
            do_GET = do_POST

            def log_message(self, *a):  # quiet
                pass

        target = http.server.HTTPServer(("127.0.0.1", 0), _Target)
        tport = target.server_address[1]

        class _Redirect(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{tport}/steal")
                self.end_headers()

            def log_message(self, *a):
                pass

        redirect = http.server.HTTPServer(("127.0.0.1", 0), _Redirect)
        rport = redirect.server_address[1]
        for srv in (target, redirect):
            threading.Thread(target=srv.serve_forever, daemon=True).start()
        no_proxy = urllib.request.ProxyHandler({})
        try:
            req = lambda: _urllib_req.Request(  # noqa: E731
                f"http://127.0.0.1:{rport}/x", headers={"Authorization": "secret-token"})
            # Control: a default opener follows the 302 and replays the header on the target, so the
            # harness can see a leak when there is one.
            _urllib_req.build_opener(no_proxy).open(req(), timeout=5).close()
            assert hits == ["secret-token"], hits
            hits.clear()
            # The maker's opener refuses the redirect: the target is never called.
            with pytest.raises(urllib.error.HTTPError) as exc:
                _mk._OPENER.open(req(), timeout=5)
            assert exc.value.code == 302
            assert hits == [], f"redirect was followed; target saw {hits!r}"
        finally:
            target.shutdown()
            redirect.shutdown()
