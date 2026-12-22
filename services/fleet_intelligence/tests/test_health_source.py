"""
Red-phase tests for services/fleet_intelligence/health_source — fault view
routes (spec D4) and health-findings rollup (spec D7).

Task 1.6, item 1.  Spec: `.kiro/specs/2026-10-05-fi-fleet-health-stage-d/`

Written red (xfail strict) in Group 1; the markers were removed when
services/fleet_intelligence/health_source.py was implemented (Group 7, task 7.1).
Imports of the module under test happen inside each test body.

Module under test: services.fleet_intelligence.health_source

Expected public surface (Group 3 will define the final signatures; these tests
pin the behavioural contract only):

    classify_cache(cache_obj, now_utc) -> str
        Returns one of: "fresh" | "stale" | "not_computed" |
                        "read_failed" | "unexpected_shape"
        Staleness threshold: 26 hours (spec D4).

    build_unavailable_response(reason, last_computed_at=None) -> dict
        Returns {"data": None, "unavailableReason": <reason>,
                 "provenance": "generated"}.
        "data" is NEVER a list — not even an empty one.

    get_faults(claims, fleet_id, cache_obj, *, code=None, severity=None,
               model=None, model_year=None, status=None,
               page_token=None, limit=100) -> dict
        Fleet scope enforced.  Unavailable when cache not fresh.

    get_faults_summary(claims, fleet_id, fault_summary_cache_obj,
                       groundings_items=()) -> dict
        Fleet scope enforced.  Unavailable when cache not fresh.

    get_vehicle_faults(claims, fleet_id, vin, cache_obj) -> dict
        Fleet scope enforced.  404 when VIN absent from cache in scope.

    get_health_findings(claims, fleet_id, findings_cache_obj, *,
                        severity=None, kind=None,
                        page_token=None, limit=100) -> dict
        Fleet scope enforced.  Unavailable when findings_cache_obj is stale
        or absent.

Fleet scope rules (fleet-health-api.md § "Authentication and fleet scope"):
  - platform-admin, fleet-viewer:        cross-fleet reads allowed
  - fleet-operator, fleet-guest,
    dispatcher:                          scoped to custom:fleetIds; fleetId
                                         required (None ⇒ 403)
  - connected-services, product-engineer: 403 on every fleet route
  - anything else:                       403

Error shape on authorization failure:
    {"error": "Not authorized for the requested fleet scope"}
"""
from __future__ import annotations

import datetime

import pytest

# ---------------------------------------------------------------------------
# Constants and claim fixtures
# ---------------------------------------------------------------------------

_NOW = datetime.datetime(2026, 10, 5, 12, 0, 0, tzinfo=datetime.timezone.utc)

# A computed_at 2 hours before _NOW → fresh (well within 26 h threshold).
_COMPUTED_AT_FRESH = "2026-10-05T10:00:00+00:00"

# A computed_at 27 hours before _NOW → stale (exceeds 26 h threshold).
_COMPUTED_AT_STALE = "2026-10-04T09:00:00+00:00"

_FLEET_A = "flt-meridian-range-001"
_FLEET_B = "flt-meridian-range-002"
_VIN = "MRDNAZ2024000001"

_ADMIN_CLAIMS = {"cognito:groups": "platform-admin"}

_VIEWER_CLAIMS = {"cognito:groups": "fleet-viewer"}

_OPERATOR_A_CLAIMS = {
    "sub": "cognito-sub-operator-a",
    "cognito:groups": "fleet-operator",
    "custom:fleetIds": _FLEET_A,
}

_OPERATOR_B_CLAIMS = {
    "sub": "cognito-sub-operator-b",
    "cognito:groups": "fleet-operator",
    "custom:fleetIds": _FLEET_B,
}

# Groups that must never reach fleet FI data (fleet-health-api.md §Auth table).
_CONNECTED_SERVICES_CLAIMS = {"cognito:groups": "connected-services"}
_PRODUCT_ENGINEER_CLAIMS = {"cognito:groups": "product-engineer"}
_NO_GROUP_CLAIMS: dict = {}

# A minimal fresh fault-cache object with one item.
_FAULT_CACHE_FRESH = {
    "computed_at": _COMPUTED_AT_FRESH,
    "provenance": "generated",
    "items": [
        {
            "vin": _VIN,
            "code": "P0AA6",
            "fleetId": _FLEET_A,
            "firstSeen": "2026-09-01",
            "lastSeen": "2026-10-04",
            "occurrences": 3,
            "severityBand": "p0",
            "system": "hv_battery",
            "componentId": "hv_battery_module",
            "status": "open",
            "repairRef": None,
            "repairedOn": None,
            "catalogVersion": "1.0.0",
            "dataAsOf": "2026-10-05",
        }
    ],
}

_FAULT_SUMMARY_CACHE_FRESH = {
    "computed_at": _COMPUTED_AT_FRESH,
    "provenance": "generated",
    "items": [
        {
            "fleetId": _FLEET_A,
            "code": "P0AA6",
            "severityBand": "p0",
            "vehiclesOpen": 7,
            "vehiclesCleared": 2,
            "firstSeenFleet": "2026-08-01",
            "lastSeenFleet": "2026-10-04",
            "dataAsOf": "2026-10-05",
        }
    ],
}

_FINDINGS_CACHE_FRESH = {
    "computed_at": _COMPUTED_AT_FRESH,
    "provenance": "generated",
    "items": [
        {
            "findingId": "fi-abc123",
            "vin": _VIN,
            "fleetId": _FLEET_A,
            "kind": "brakes",
            "severity": "attention",
            "agentId": "agent-2-vehicle-health",
            "computedAt": _COMPUTED_AT_FRESH,
            "evidence": [{"key": "brakes.outcome", "value": "follow_up_required"}],
        }
    ],
}


# ---------------------------------------------------------------------------
# § classify_cache
# ---------------------------------------------------------------------------


class TestClassifyCache:
    """Staleness threshold is 26 hours (spec D4)."""

    def test_fresh_cache_is_fresh(self):
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        result = health_source.classify_cache(_FAULT_CACHE_FRESH, now_utc=_NOW)
        assert result == "fresh"

    def test_stale_cache_is_stale(self):
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        stale_obj = {**_FAULT_CACHE_FRESH, "computed_at": _COMPUTED_AT_STALE}
        result = health_source.classify_cache(stale_obj, now_utc=_NOW)
        assert result == "stale"

    def test_none_cache_is_not_computed(self):
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        result = health_source.classify_cache(None, now_utc=_NOW)
        assert result == "not_computed"

    def test_missing_items_key_is_unexpected_shape(self):
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        bad_obj = {"computed_at": _COMPUTED_AT_FRESH}  # no "items" key
        result = health_source.classify_cache(bad_obj, now_utc=_NOW)
        assert result == "unexpected_shape"

    def test_exactly_26h_boundary_is_stale(self):
        """Cache computed exactly 26 hours ago is stale (threshold is exclusive)."""
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        boundary = _NOW - datetime.timedelta(hours=26)
        cache = {**_FAULT_CACHE_FRESH, "computed_at": boundary.isoformat()}
        result = health_source.classify_cache(cache, now_utc=_NOW)
        assert result == "stale"

    def test_25h59m_cache_is_fresh(self):
        """One minute before the 26-hour limit is still fresh."""
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        just_under = _NOW - datetime.timedelta(hours=25, minutes=59)
        cache = {**_FAULT_CACHE_FRESH, "computed_at": just_under.isoformat()}
        result = health_source.classify_cache(cache, now_utc=_NOW)
        assert result == "fresh"


# ---------------------------------------------------------------------------
# § build_unavailable_response — data is NEVER a list
# ---------------------------------------------------------------------------


class TestBuildUnavailableResponse:
    """spec D4 mandate: the response is never an empty list in the unavailable
    case — it is always an explicit `unavailableReason`.
    (fleet-health-api.md § 1.1 "Response 200 — unavailable")
    """

    def test_data_is_null_not_empty_list_for_stale(self):
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        resp = health_source.build_unavailable_response(
            "stale", last_computed_at=_COMPUTED_AT_STALE
        )
        assert resp["data"] is None, (
            "unavailable response must carry data=null, never data=[]"
        )

    def test_data_is_null_not_empty_list_for_not_computed(self):
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        resp = health_source.build_unavailable_response("not_computed")
        assert resp["data"] is None

    def test_unavailable_reason_is_set(self):
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        for reason in ("stale", "not_computed", "read_failed", "unexpected_shape"):
            resp = health_source.build_unavailable_response(reason)
            assert resp.get("unavailableReason") == reason, (
                f"expected unavailableReason={reason!r}, got {resp!r}"
            )

    def test_provenance_is_generated(self):
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        resp = health_source.build_unavailable_response("stale")
        assert resp.get("provenance") == "generated"

    def test_data_is_not_a_list_for_any_reason(self):
        """Regression guard: no path through build_unavailable_response should
        return a list — not even an empty one."""
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        for reason in ("stale", "not_computed", "read_failed", "unexpected_shape"):
            resp = health_source.build_unavailable_response(reason)
            assert not isinstance(resp.get("data"), list), (
                f"reason={reason!r}: data must not be a list, got {resp['data']!r}"
            )


# ---------------------------------------------------------------------------
# § get_faults — fleet scope enforcement
# ---------------------------------------------------------------------------


class TestGetFaultsFleetScope:
    """Fleet-scope rules from fleet-health-api.md § "Authentication and fleet
    scope".  These are the **removal tests**: if the scope-check block is
    deleted from the implementation, these tests catch it by expecting an
    error/forbidden signal from an unauthorized caller."""

    def _expect_forbidden(self, claims, fleet_id, cache_obj):
        """Call get_faults and assert the result is 403-level, not data."""
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        result = health_source.get_faults(
            claims, fleet_id, cache_obj, now_utc=_NOW
        )
        # The contract allows raising an exception or returning a dict with
        # status_code/error.  Either satisfies the scope-check.
        status = result.get("statusCode") or result.get("status_code")
        assert status == 403, (
            f"expected 403 for claims={claims!r}, fleet_id={fleet_id!r}; "
            f"got {result!r}"
        )
        body = result.get("body") or result
        if isinstance(body, str):
            import json  # noqa: PLC0415
            body = json.loads(body)
        assert "error" in body

    def test_connected_services_gets_403(self):
        """connected-services must not access fleet fault data."""
        self._expect_forbidden(
            _CONNECTED_SERVICES_CLAIMS, _FLEET_A, _FAULT_CACHE_FRESH
        )

    def test_product_engineer_gets_403(self):
        """product-engineer must not access fleet fault data (fleet route)."""
        self._expect_forbidden(
            _PRODUCT_ENGINEER_CLAIMS, _FLEET_A, _FAULT_CACHE_FRESH
        )

    def test_no_group_gets_403(self):
        """A caller with no Cognito groups gets 403."""
        self._expect_forbidden(
            _NO_GROUP_CLAIMS, _FLEET_A, _FAULT_CACHE_FRESH
        )

    def test_fleet_operator_gets_403_for_fleet_they_do_not_hold(self):
        """fleet-operator scoped to fleet A cannot read fleet B."""
        self._expect_forbidden(
            _OPERATOR_A_CLAIMS, _FLEET_B, _FAULT_CACHE_FRESH
        )

    def test_scoped_caller_without_fleet_id_gets_403(self):
        """Portal-wide (fleetId=None) from a scoped caller is forbidden."""
        self._expect_forbidden(
            _OPERATOR_A_CLAIMS, None, _FAULT_CACHE_FRESH
        )

    def test_fleet_operator_can_read_their_own_fleet(self):
        """Positive control: operator A reads fleet A — must succeed."""
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        result = health_source.get_faults(
            _OPERATOR_A_CLAIMS, _FLEET_A, _FAULT_CACHE_FRESH, now_utc=_NOW
        )
        status = result.get("statusCode") or result.get("status_code", 200)
        assert status == 200, f"expected 200 for own fleet; got {result!r}"

    def test_platform_admin_can_read_any_fleet(self):
        """Cross-fleet group reads any fleet without fleetIds claim."""
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        result = health_source.get_faults(
            _ADMIN_CLAIMS, _FLEET_A, _FAULT_CACHE_FRESH, now_utc=_NOW
        )
        status = result.get("statusCode") or result.get("status_code", 200)
        assert status == 200

    def test_fleet_viewer_can_read_any_fleet(self):
        """fleet-viewer is cross-fleet, no custom:fleetIds required."""
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        result = health_source.get_faults(
            _VIEWER_CLAIMS, _FLEET_B, _FAULT_CACHE_FRESH, now_utc=_NOW
        )
        status = result.get("statusCode") or result.get("status_code", 200)
        assert status == 200


# ---------------------------------------------------------------------------
# § get_faults — cache unavailability: never returns empty data list
# ---------------------------------------------------------------------------


class TestGetFaultsCacheUnavailable:
    """Spec D4 mandate: when the cache is unavailable the response carries
    an explicit unavailableReason, never data=[]."""

    def _response_body(self, result):
        import json  # noqa: PLC0415

        body = result.get("body", result)
        if isinstance(body, str):
            body = json.loads(body)
        return body

    def test_stale_cache_returns_unavailable_not_empty_list(self):
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        stale_cache = {**_FAULT_CACHE_FRESH, "computed_at": _COMPUTED_AT_STALE}
        result = health_source.get_faults(
            _ADMIN_CLAIMS, _FLEET_A, stale_cache, now_utc=_NOW
        )
        body = self._response_body(result)
        assert body.get("data") is None, (
            "stale cache must yield data=null, not data=[]"
        )
        assert body.get("unavailableReason") == "stale"

    def test_absent_cache_returns_not_computed(self):
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        result = health_source.get_faults(
            _ADMIN_CLAIMS, _FLEET_A, None, now_utc=_NOW
        )
        body = self._response_body(result)
        assert body.get("data") is None
        assert body.get("unavailableReason") == "not_computed"

    def test_bad_shape_cache_returns_unexpected_shape(self):
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        bad_cache = {"computed_at": _COMPUTED_AT_FRESH}  # missing "items"
        result = health_source.get_faults(
            _ADMIN_CLAIMS, _FLEET_A, bad_cache, now_utc=_NOW
        )
        body = self._response_body(result)
        assert body.get("data") is None
        assert body.get("unavailableReason") in (
            "unexpected_shape", "read_failed"
        ), f"expected shape/read error reason, got {body!r}"

    def test_fresh_cache_returns_data_not_unavailable(self):
        """Positive control: fresh cache yields data, not unavailableReason."""
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        result = health_source.get_faults(
            _ADMIN_CLAIMS, _FLEET_A, _FAULT_CACHE_FRESH, now_utc=_NOW
        )
        body = self._response_body(result)
        assert "unavailableReason" not in body
        assert isinstance(body.get("data"), list)


# ---------------------------------------------------------------------------
# § get_faults — response shape when fresh
# ---------------------------------------------------------------------------


class TestGetFaultsFreshShape:
    """Contract fields from fleet-health-api.md § 1.1 "Response 200"."""

    def test_response_includes_computed_at_and_provenance(self):
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        import json  # noqa: PLC0415

        result = health_source.get_faults(
            _ADMIN_CLAIMS, _FLEET_A, _FAULT_CACHE_FRESH, now_utc=_NOW
        )
        body = result.get("body", result)
        if isinstance(body, str):
            body = json.loads(body)
        assert "computedAt" in body
        assert body.get("provenance") == "generated"

    def test_items_contain_required_fault_fields(self):
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        import json  # noqa: PLC0415

        result = health_source.get_faults(
            _ADMIN_CLAIMS, _FLEET_A, _FAULT_CACHE_FRESH, now_utc=_NOW
        )
        body = result.get("body", result)
        if isinstance(body, str):
            body = json.loads(body)
        assert len(body["data"]) >= 1
        item = body["data"][0]
        for field in (
            "vin", "code", "fleetId", "firstSeen", "lastSeen",
            "occurrences", "severityBand", "status",
        ):
            assert field in item, f"fault item missing required field {field!r}"

    def test_fleet_operator_only_sees_their_fleet_items(self):
        """Items from fleet B must be filtered out when operator A reads fleet A."""
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        import json  # noqa: PLC0415

        mixed_cache = {
            "computed_at": _COMPUTED_AT_FRESH,
            "provenance": "generated",
            "items": [
                {**_FAULT_CACHE_FRESH["items"][0], "fleetId": _FLEET_A},
                {**_FAULT_CACHE_FRESH["items"][0], "vin": "MRDNAZ2024000099",
                 "fleetId": _FLEET_B},
            ],
        }
        result = health_source.get_faults(
            _OPERATOR_A_CLAIMS, _FLEET_A, mixed_cache, now_utc=_NOW
        )
        body = result.get("body", result)
        if isinstance(body, str):
            body = json.loads(body)
        for item in body.get("data", []):
            assert item["fleetId"] == _FLEET_A, (
                f"operator A must not see fleet B items; got {item!r}"
            )


# ---------------------------------------------------------------------------
# § get_faults_summary — fleet scope + unavailability
# ---------------------------------------------------------------------------


class TestGetFaultsSummary:
    """fleet-health-api.md § 1.2.  vehiclesGrounded comes from the CMS
    groundings table (groundings_items), not from ADP."""

    def test_unauthorized_caller_gets_403(self):
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        result = health_source.get_faults_summary(
            _CONNECTED_SERVICES_CLAIMS, _FLEET_A, _FAULT_SUMMARY_CACHE_FRESH
        )
        status = result.get("statusCode") or result.get("status_code")
        assert status == 403

    def test_stale_summary_cache_returns_unavailable(self):
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        import json  # noqa: PLC0415

        stale = {**_FAULT_SUMMARY_CACHE_FRESH, "computed_at": _COMPUTED_AT_STALE}
        result = health_source.get_faults_summary(
            _ADMIN_CLAIMS, _FLEET_A, stale, now_utc=_NOW
        )
        body = result.get("body", result)
        if isinstance(body, str):
            body = json.loads(body)
        assert body.get("data") is None
        assert body.get("unavailableReason") is not None

    def test_vehicles_grounded_from_groundings_items(self):
        """vehiclesGrounded is computed from the caller-supplied groundings_items
        (CMS groundings table), not from the ADP cache row."""
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        import json  # noqa: PLC0415

        groundings = [
            {
                "vehicleId": "MRDN0000000000001",
                "fleetId": _FLEET_A,
                "reason": "fault",
                "faultCodes": ["P0AA6"],
                "status": "open",
            }
        ]
        result = health_source.get_faults_summary(
            _ADMIN_CLAIMS,
            _FLEET_A,
            _FAULT_SUMMARY_CACHE_FRESH,
            groundings_items=groundings,
            now_utc=_NOW,
        )
        body = result.get("body", result)
        if isinstance(body, str):
            body = json.loads(body)
        # The code P0AA6 row for fleet A should reflect 1 grounded vehicle.
        p0aa6_rows = [
            r for r in body.get("data", [])
            if r.get("code") == "P0AA6" and r.get("fleetId") == _FLEET_A
        ]
        assert len(p0aa6_rows) == 1
        assert p0aa6_rows[0]["vehiclesGrounded"] == 1


# ---------------------------------------------------------------------------
# § get_vehicle_faults — per-VIN route
# ---------------------------------------------------------------------------


class TestGetVehicleFaults:
    """fleet-health-api.md § 1.3.  Scoped caller must own the VIN's fleet."""

    def test_vin_not_in_cache_returns_404(self):
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        result = health_source.get_vehicle_faults(
            _ADMIN_CLAIMS, _FLEET_A, "UNKNOWNVIN000001", _FAULT_CACHE_FRESH,
            now_utc=_NOW
        )
        status = result.get("statusCode") or result.get("status_code")
        assert status == 404

    def test_scoped_caller_cannot_access_vin_in_other_fleet(self):
        """A scoped caller supplying fleet A cannot access a VIN enrolled in B."""
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        # Cache has the VIN in fleet B.
        cross_cache = {
            "computed_at": _COMPUTED_AT_FRESH,
            "provenance": "generated",
            "items": [
                {**_FAULT_CACHE_FRESH["items"][0], "fleetId": _FLEET_B},
            ],
        }
        result = health_source.get_vehicle_faults(
            _OPERATOR_A_CLAIMS, _FLEET_A, _VIN, cross_cache, now_utc=_NOW
        )
        status = result.get("statusCode") or result.get("status_code")
        assert status in (403, 404), (
            "operator A must not see VIN owned by fleet B; "
            f"got status={status}"
        )

    def test_authorized_call_returns_vin_faults(self):
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        import json  # noqa: PLC0415

        result = health_source.get_vehicle_faults(
            _ADMIN_CLAIMS, _FLEET_A, _VIN, _FAULT_CACHE_FRESH, now_utc=_NOW
        )
        body = result.get("body", result)
        if isinstance(body, str):
            body = json.loads(body)
        assert body.get("vin") == _VIN
        assert isinstance(body.get("data"), list)

    def test_stale_cache_returns_unavailable_not_empty_list(self):
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        import json  # noqa: PLC0415

        stale_cache = {**_FAULT_CACHE_FRESH, "computed_at": _COMPUTED_AT_STALE}
        result = health_source.get_vehicle_faults(
            _ADMIN_CLAIMS, _FLEET_A, _VIN, stale_cache, now_utc=_NOW
        )
        body = result.get("body", result)
        if isinstance(body, str):
            body = json.loads(body)
        assert body.get("data") is None, (
            "stale cache must yield data=null, never data=[]"
        )
        assert body.get("unavailableReason") == "stale"


# ---------------------------------------------------------------------------
# § get_health_findings — spec D7
# ---------------------------------------------------------------------------


class TestGetHealthFindings:
    """fleet-health-api.md § 3.1.  Served from the per-fleet findings cache
    (AVX findings DDB `by_fleet` index, written hourly)."""

    def test_unauthorized_caller_gets_403(self):
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        result = health_source.get_health_findings(
            _CONNECTED_SERVICES_CLAIMS, _FLEET_A, _FINDINGS_CACHE_FRESH,
            now_utc=_NOW
        )
        status = result.get("statusCode") or result.get("status_code")
        assert status == 403

    def test_stale_findings_cache_returns_unavailable(self):
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        import json  # noqa: PLC0415

        stale = {**_FINDINGS_CACHE_FRESH, "computed_at": _COMPUTED_AT_STALE}
        result = health_source.get_health_findings(
            _ADMIN_CLAIMS, _FLEET_A, stale, now_utc=_NOW
        )
        body = result.get("body", result)
        if isinstance(body, str):
            body = json.loads(body)
        assert body.get("data") is None
        assert body.get("unavailableReason") is not None

    def test_fresh_findings_include_summary_counts(self):
        """Response carries a summary with counts by severity band."""
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        import json  # noqa: PLC0415

        result = health_source.get_health_findings(
            _ADMIN_CLAIMS, _FLEET_A, _FINDINGS_CACHE_FRESH, now_utc=_NOW
        )
        body = result.get("body", result)
        if isinstance(body, str):
            body = json.loads(body)
        assert "summary" in body, "health-findings response must carry a summary dict"
        summary = body["summary"]
        for band in ("p0", "attention", "soon", "routine"):
            assert band in summary, f"summary missing band {band!r}"

    def test_fresh_findings_items_have_required_fields(self):
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        import json  # noqa: PLC0415

        result = health_source.get_health_findings(
            _ADMIN_CLAIMS, _FLEET_A, _FINDINGS_CACHE_FRESH, now_utc=_NOW
        )
        body = result.get("body", result)
        if isinstance(body, str):
            body = json.loads(body)
        assert len(body["data"]) >= 1
        item = body["data"][0]
        for field in ("findingId", "vin", "kind", "severity", "agentId"):
            assert field in item, f"finding item missing required field {field!r}"

    def test_absent_findings_cache_returns_not_computed(self):
        from services.fleet_intelligence import health_source  # noqa: PLC0415

        import json  # noqa: PLC0415

        result = health_source.get_health_findings(
            _ADMIN_CLAIMS, _FLEET_A, None, now_utc=_NOW
        )
        body = result.get("body", result)
        if isinstance(body, str):
            body = json.loads(body)
        assert body.get("data") is None
        assert body.get("unavailableReason") == "not_computed"
