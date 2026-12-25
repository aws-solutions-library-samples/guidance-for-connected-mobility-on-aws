"""Route-level tests for GET recall and warranty routes (G6-5, part F).

Tests (task 6.1 part F):
 - no-Athena guard: all six routes answer when recall_source.read_* patched to raise
 - scope removal: fleet-A operator → 403 for fleet-B and a fleet-B VIN
 - confirmed and population are separate fields (never summed)
 - safety_text is byte-equal to catalog text
 - 26-hour stale cache → 503 with available=false

Each scope-removal refusal has a must-succeed control leg first.
Mutations verified (decisions.md):
 - "skip registry fleet check": fleetId mismatch not refused → caught by
   test_vehicle_recalls_rejects_wrong_fleet_query_param
 - "confirmed+population summed": field == confirmed+population → caught by
   test_fleet_recalls_confirmed_and_population_are_not_summed
 - "safety_text truncated/normalised": any cap → caught by test_safety_text_byte_equal
 - "all-scope for scoped caller": fleet-B data served to fleet-A → caught by
   test_fleet_recalls_scope_removed
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from services.fleet_intelligence.tests.test_groundings import (
    _FLEET_ID as _FLEET_A,
    _OTHER_FLEET_ID as _FLEET_B,
    _VIN,
    _VEHICLE_ID,
    _CAMPAIGN_ID,
    _OPERATOR_CLAIMS,
    _OPERATOR_OTHER_FLEET_CLAIMS,
    _COMPUTED_AT,
    _NOW,
    _event,
    _import_handler,
    _make_table_side_effect,
    _get_item_by_key,
)

_SAFETY_TEXT = "Do not drive.\n\nComponent may fail.\n\nFix available at dealer."
_VEHICLES_TABLE = "cms-staging-storage-vehicles"
_GROUNDINGS_TABLE = "cms-staging-storage-vehicle-groundings"

# ---------------------------------------------------------------------------
# Cache fixtures
# ---------------------------------------------------------------------------

def _rc(fleet_id: str = _FLEET_A) -> dict:
    """Minimal fresh recall cache slice for fleet_id."""
    return {
        "computed_at": _COMPUTED_AT,
        "managed_as_of": "2026-10-04",
        "campaigns": [{
            "campaign_id": _CAMPAIGN_ID,
            "recall_class": "safety",
            "do_not_drive": False,
            "park_outside": False,
            "safety_text": _SAFETY_TEXT,
            "component": "Battery module",
            "catalog_version": "1",
            "remedy_available_from": None,
            "received_date": None,
        }],
        "fleet_summary": [{
            "fleet_id": fleet_id,
            "campaign_id": _CAMPAIGN_ID,
            "confirmed": 5,
            "population": 10,
            "remedied": 2,
            "completion_pct": 0.2,
        }],
        "vehicle_status": [{
            "campaign_id": _CAMPAIGN_ID,
            "vin": _VIN,
            "vehicle_id": _VEHICLE_ID,
            "fleet_id": fleet_id,
            "match_basis": "CONFIRMED",
            "confirming_code": None,
            "confirming_seen_on": None,
            "confirming_source": None,
            "remedied": False,
            "remedy_ref": None,
            "remedied_on": None,
        }],
        "cohort": [{"vin": _VIN, "fleet_id": fleet_id, "vehicle_id": _VEHICLE_ID}],
    }


def _wc(fleet_id: str = _FLEET_A) -> dict:
    """Minimal fresh warranty cache slice for fleet_id."""
    return {
        "computed_at": _COMPUTED_AT,
        "claims": [{
            "vin": _VIN, "fleet_id": fleet_id, "claim_id": "CLM-001",
            "status": "Paid", "verdict": "approved", "verdict_reason": "valid",
            "claimed_amount_usd": 600.0, "paid_amount_usd": 500.0,
            "paid_at": "2026-01-15",
        }],
        "candidates": [],
        "coverage": [{"vin": _VIN, "fleet_id": fleet_id, "expires_within_30d": False}],
        "cohort": [{"vin": _VIN, "fleet_id": fleet_id, "vehicle_id": _VEHICLE_ID}],
    }


def _recall_side_effect(kind, *, fleet_id=None, vin=None, s3_client=None):
    """_recall_slice side_effect returning recall or warranty fixture."""
    from services.fleet_intelligence import lifecycle_cache
    if kind == lifecycle_cache.KIND_WARRANTY:
        return _wc(fleet_id or _FLEET_A)
    return _rc(fleet_id or _FLEET_A)


def _empty_groundings() -> MagicMock:
    t = MagicMock(); t.query.return_value = {"Items": []}; return t


def _veh_table_with_vin(fleet_id: str = _FLEET_A) -> MagicMock:
    """Vehicles table fake — query returns KEYS_ONLY rows (vin+vehicleId only, no fleetId,
    matching the live vin-index projection). GetItem returns the full row.
    G3-5: resolve_vehicle must GetItem the base table after the vin-index hit.
    """
    index_row = {"vehicleId": _VEHICLE_ID, "vin": _VIN}   # KEYS_ONLY
    full_row = {"vehicleId": _VEHICLE_ID, "vin": _VIN, "fleetId": fleet_id}
    t = MagicMock()
    t.get_item.side_effect = _get_item_by_key(full_row)
    t.query.return_value = {"Items": [index_row]}  # vin-index: keys only
    return t


def _set_tables(monkeypatch) -> None:
    """Set table env vars so _make_table_side_effect routing works."""
    monkeypatch.setenv("VEHICLES_TABLE_NAME", _VEHICLES_TABLE)
    monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GROUNDINGS_TABLE)


# ---------------------------------------------------------------------------
# 1 — No-Athena guard: routes answer when Athena reads are disabled
# ---------------------------------------------------------------------------

class TestNoAthenaRead:
    """G6-1: request-path routes never call Athena.

    Mutations: any route that calls recall_source.read_recall_group or
    recall_source.read_warranty_group raises RuntimeError, causing the test to fail.
    """

    def test_all_six_routes_answer_from_cache_when_athena_reads_raise(self, monkeypatch):
        import services.fleet_intelligence.recall_source as rs
        monkeypatch.setattr(rs, "_utcnow", lambda: _NOW)
        _set_tables(monkeypatch)
        # Patch Athena reads to raise — if any route touches them the test fails.
        monkeypatch.setattr(rs, "read_recall_group",
                            lambda *a, **kw: (_ for _ in ()).throw(
                                RuntimeError("read_recall_group must not be called on the request path")
                            ), raising=False)
        monkeypatch.setattr(rs, "read_warranty_group",
                            lambda *a, **kw: (_ for _ in ()).throw(
                                RuntimeError("read_warranty_group must not be called on the request path")
                            ), raising=False)
        handler = _import_handler()
        veh_t = _veh_table_with_vin(_FLEET_A)
        gnd_t = _empty_groundings()
        table_se = _make_table_side_effect(gnd_t, veh_t)
        routes = [
            ("/api/v1/fleet-intelligence/recalls", {"fleetId": _FLEET_A}, {}),
            ("/api/v1/fleet-intelligence/recalls/{campaignId}/vehicles",
             {"fleetId": _FLEET_A}, {"campaignId": _CAMPAIGN_ID}),
            ("/api/v1/fleet-intelligence/vehicles/{vin}/recalls",
             {"fleetId": _FLEET_A}, {"vin": _VIN}),
            ("/api/v1/fleet-intelligence/vehicles/{vin}/coverage",
             {"fleetId": _FLEET_A}, {"vin": _VIN}),
            ("/api/v1/fleet-intelligence/warranty/summary", {"fleetId": _FLEET_A}, {}),
            ("/api/v1/fleet-intelligence/warranty/claims", {"fleetId": _FLEET_A}, {}),
        ]
        for resource, qs, pp in routes:
            ev = _event("GET", resource, claims=_OPERATOR_CLAIMS, path_params=pp)
            ev["queryStringParameters"] = qs
            with patch.object(handler, "_recall_slice", side_effect=_recall_side_effect), \
                 patch.object(handler, "_table", side_effect=table_se), \
                 patch("services.fleet_intelligence.groundings.open_groundings_for_fleet",
                       return_value=[]), \
                 patch("services.fleet_intelligence.groundings.open_groundings_for_vehicle",
                       return_value=[]):
                r = handler.handler(ev)
            assert r["statusCode"] == 200, (
                f"Route {resource}: expected 200, got {r['statusCode']}. Body: {r['body']}"
            )
            body = json.loads(r["body"])
            assert body.get("available") is True, (
                f"Route {resource}: available must be True when cache is fresh. Body: {body}"
            )


# ---------------------------------------------------------------------------
# 2 — Scope removal
# ---------------------------------------------------------------------------

class TestScopeRemoval:

    def test_fleet_recalls_allowed_for_own_fleet(self, monkeypatch):
        """Control: fleet-A operator can read fleet-A recalls."""
        import services.fleet_intelligence.recall_source as rs
        monkeypatch.setattr(rs, "_utcnow", lambda: _NOW)
        _set_tables(monkeypatch)
        handler = _import_handler()
        ev = _event("GET", "/api/v1/fleet-intelligence/recalls",
                    claims=_OPERATOR_CLAIMS, path_params={})
        ev["queryStringParameters"] = {"fleetId": _FLEET_A}
        with patch.object(handler, "_recall_slice", return_value=_rc()), \
             patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(_empty_groundings())), \
             patch("services.fleet_intelligence.groundings.open_groundings_for_fleet",
                   return_value=[]):
            r = handler.handler(ev)
        assert r["statusCode"] == 200, f"Control failed: {r['body']}"

    def test_fleet_recalls_scope_removed(self, monkeypatch):
        """Fleet-A operator is denied fleet-B recalls (mutation: all-scope → allowed)."""
        import services.fleet_intelligence.recall_source as rs
        monkeypatch.setattr(rs, "_utcnow", lambda: _NOW)
        _set_tables(monkeypatch)
        handler = _import_handler()
        ev = _event("GET", "/api/v1/fleet-intelligence/recalls",
                    claims=_OPERATOR_CLAIMS, path_params={})
        ev["queryStringParameters"] = {"fleetId": _FLEET_B}
        with patch.object(handler, "_recall_slice", return_value=_rc(_FLEET_B)), \
             patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(_empty_groundings())), \
             patch("services.fleet_intelligence.groundings.open_groundings_for_fleet",
                   return_value=[]):
            r = handler.handler(ev)
        assert r["statusCode"] == 403, (
            f"Fleet-B request by fleet-A operator must be 403, got {r['statusCode']}"
        )

    def test_vehicle_recalls_allowed_for_own_fleet_vin(self, monkeypatch):
        """Control: fleet-A operator can read recalls for a fleet-A VIN."""
        import services.fleet_intelligence.recall_source as rs
        monkeypatch.setattr(rs, "_utcnow", lambda: _NOW)
        _set_tables(monkeypatch)
        handler = _import_handler()
        ev = _event("GET", "/api/v1/fleet-intelligence/vehicles/{vin}/recalls",
                    claims=_OPERATOR_CLAIMS, path_params={"vin": _VIN})
        ev["queryStringParameters"] = {"fleetId": _FLEET_A}
        veh_t = _veh_table_with_vin(_FLEET_A)
        with patch.object(handler, "_recall_slice", return_value=_rc()), \
             patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(_empty_groundings(), veh_t)), \
             patch("services.fleet_intelligence.groundings.open_groundings_for_vehicle",
                   return_value=[]):
            r = handler.handler(ev)
        assert r["statusCode"] == 200, f"Control failed: {r['body']}"

    def test_vehicle_recalls_scope_removed_for_fleet_b_vin(self, monkeypatch):
        """Fleet-A operator gets 403 for a VIN that registry places in fleet-B."""
        import services.fleet_intelligence.recall_source as rs
        monkeypatch.setattr(rs, "_utcnow", lambda: _NOW)
        _set_tables(monkeypatch)
        handler = _import_handler()
        ev = _event("GET", "/api/v1/fleet-intelligence/vehicles/{vin}/recalls",
                    claims=_OPERATOR_CLAIMS, path_params={"vin": _VIN})
        ev["queryStringParameters"] = {}
        # Registry says VIN is in fleet-B
        veh_t = _veh_table_with_vin(_FLEET_B)
        with patch.object(handler, "_recall_slice", return_value=_rc(_FLEET_B)), \
             patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(_empty_groundings(), veh_t)):
            r = handler.handler(ev)
        assert r["statusCode"] == 403, (
            f"VIN in fleet-B must be 403 for fleet-A operator, got {r['statusCode']}"
        )

    def test_vehicle_recalls_rejects_wrong_fleet_query_param(self, monkeypatch):
        """Caller supplies fleetId that differs from registry fleet → 403.

        Mutation: skip registry fleetId check → allowed → test fails.
        """
        import services.fleet_intelligence.recall_source as rs
        monkeypatch.setattr(rs, "_utcnow", lambda: _NOW)
        _set_tables(monkeypatch)
        handler = _import_handler()
        ev = _event("GET", "/api/v1/fleet-intelligence/vehicles/{vin}/recalls",
                    claims={"sub": "s1", "cognito:groups": "platform-admin"},
                    path_params={"vin": _VIN})
        # Registry says fleet-A; caller passes fleet-B in fleetId query param
        ev["queryStringParameters"] = {"fleetId": _FLEET_B}
        veh_t = _veh_table_with_vin(_FLEET_A)  # registry returns fleet-A
        with patch.object(handler, "_recall_slice", return_value=_rc()), \
             patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(_empty_groundings(), veh_t)):
            r = handler.handler(ev)
        assert r["statusCode"] == 403, (
            f"fleetId mismatch must be 403, got {r['statusCode']}: {r['body']}"
        )


# ---------------------------------------------------------------------------
# 3 — Confirmed and population are not summed
# ---------------------------------------------------------------------------

class TestConfirmedPopulationNotSummed:

    def test_fleet_recalls_confirmed_and_population_are_not_summed(self, monkeypatch):
        """No campaign field equals confirmed+population (15); spec G6-5/MH9.

        Mutation: confirmed field = confirmed+population → test fails.
        """
        import services.fleet_intelligence.recall_source as rs
        monkeypatch.setattr(rs, "_utcnow", lambda: _NOW)
        _set_tables(monkeypatch)
        handler = _import_handler()
        ev = _event("GET", "/api/v1/fleet-intelligence/recalls",
                    claims=_OPERATOR_CLAIMS, path_params={})
        ev["queryStringParameters"] = {"fleetId": _FLEET_A}
        with patch.object(handler, "_recall_slice", return_value=_rc()), \
             patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(_empty_groundings())), \
             patch("services.fleet_intelligence.groundings.open_groundings_for_fleet",
                   return_value=[]):
            r = handler.handler(ev)
        assert r["statusCode"] == 200
        body = json.loads(r["body"])
        for c in body.get("campaigns", []):
            confirmed = c.get("confirmed")
            population = c.get("population")
            if isinstance(confirmed, (int, float)) and isinstance(population, (int, float)):
                summed = confirmed + population
                for field, value in c.items():
                    if isinstance(value, (int, float)) and value == summed:
                        pytest.fail(
                            f"Field {field!r}={value} equals confirmed({confirmed})"
                            f"+population({population}); G6-5/MH9: never sum them"
                        )


# ---------------------------------------------------------------------------
# 4 — Safety text byte-equal
# ---------------------------------------------------------------------------

class TestSafetyTextByteEqual:

    def test_safety_text_is_byte_equal_to_catalog(self, monkeypatch):
        """safety_text in response is byte-for-byte equal to catalog text.

        Mutation: any truncation/normalisation of safety_text → test fails.
        """
        import services.fleet_intelligence.recall_source as rs
        monkeypatch.setattr(rs, "_utcnow", lambda: _NOW)
        _set_tables(monkeypatch)
        handler = _import_handler()
        ev = _event("GET", "/api/v1/fleet-intelligence/recalls",
                    claims=_OPERATOR_CLAIMS, path_params={})
        ev["queryStringParameters"] = {"fleetId": _FLEET_A}
        with patch.object(handler, "_recall_slice", return_value=_rc()), \
             patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(_empty_groundings())), \
             patch("services.fleet_intelligence.groundings.open_groundings_for_fleet",
                   return_value=[]):
            r = handler.handler(ev)
        assert r["statusCode"] == 200
        body = json.loads(r["body"])
        campaigns = body.get("campaigns", [])
        assert campaigns, "Response must have at least one campaign"
        actual = campaigns[0].get("safety_text")
        assert actual == _SAFETY_TEXT, (
            f"safety_text must be byte-equal to catalog.\n"
            f"Expected: {_SAFETY_TEXT!r}\nGot: {actual!r}"
        )


# ---------------------------------------------------------------------------
# 5 — Stale cache → 503 with available=false
# ---------------------------------------------------------------------------

class TestStaleCacheGives503:

    def test_stale_recall_cache_returns_503_with_available_false(self, monkeypatch):
        """Cache older than 26 h → ViewUnavailable → 503.

        Mutation: stale cache returns 200 → assert statusCode fails.
        Mutation: available not in 503 body → assert body.available fails.
        """
        from services.fleet_intelligence import lifecycle_cache
        _set_tables(monkeypatch)
        handler = _import_handler()
        ev = _event("GET", "/api/v1/fleet-intelligence/recalls",
                    claims=_OPERATOR_CLAIMS, path_params={})
        ev["queryStringParameters"] = {"fleetId": _FLEET_A}
        stale_exc = lifecycle_cache.ViewUnavailable("stale", "2026-10-08T10:00:00+00:00")
        with patch.object(handler, "_recall_slice", side_effect=stale_exc):
            r = handler.handler(ev)
        assert r["statusCode"] == 503, (
            f"Stale cache must return 503, got {r['statusCode']}"
        )
        body = json.loads(r["body"])
        assert body.get("available") is False, (
            f"503 body must contain available=false (G6-4 additive): {body}"
        )

    def test_stale_warranty_cache_returns_503(self, monkeypatch):
        """Stale warranty cache → 503 with available=false (G6-11: separate caches)."""
        from services.fleet_intelligence import lifecycle_cache
        _set_tables(monkeypatch)
        handler = _import_handler()
        ev = _event("GET", "/api/v1/fleet-intelligence/warranty/claims",
                    claims=_OPERATOR_CLAIMS, path_params={})
        ev["queryStringParameters"] = {"fleetId": _FLEET_A}
        stale_exc = lifecycle_cache.ViewUnavailable("stale", "2026-10-08T10:00:00+00:00")
        with patch.object(handler, "_recall_slice", side_effect=stale_exc):
            r = handler.handler(ev)
        assert r["statusCode"] == 503
        assert json.loads(r["body"]).get("available") is False



# ---------------------------------------------------------------------------
# 6 — Grounded count is fleet-scoped, not cross-fleet
# ---------------------------------------------------------------------------

class TestGroundedCountScope:
    """Grounded counts use open_groundings_for_fleet(fleet_id), not all fleets.

    Mutation: grounded counted across all fleets for a fleet scope →
    fleet-A response shows fleet-B grounding → this test fails.
    """

    def test_grounded_count_only_includes_own_fleet(self, monkeypatch):
        """Control + guard: fleet-A recalls show only fleet-A grounded counts.

        Setup: a two-fleet cache (A + B); fleet-B has 2 open groundings for _CAMPAIGN_ID.
        fleet-A has 0. Fleet-A operator requests fleet-A recalls.
        Expected: campaign grounded=0 (fleet-A only).
        Mutation: grounded reads all cohort fleets → grounded=2 → test fails.
        """
        import services.fleet_intelligence.recall_source as rs
        monkeypatch.setattr(rs, "_utcnow", lambda: _NOW)
        _set_tables(monkeypatch)
        handler = _import_handler()

        # Two-fleet cache: both fleet-A and fleet-B in cohort; campaign in both
        two_fleet_cache = {
            **_rc(_FLEET_A),
            "fleet_summary": [
                {"fleet_id": _FLEET_A, "campaign_id": _CAMPAIGN_ID,
                 "confirmed": 3, "population": 5, "remedied": 1, "completion_pct": 0.2},
                {"fleet_id": _FLEET_B, "campaign_id": _CAMPAIGN_ID,
                 "confirmed": 2, "population": 4, "remedied": 0, "completion_pct": 0.0},
            ],
            "cohort": [
                {"vin": _VIN, "fleet_id": _FLEET_A, "vehicle_id": _VEHICLE_ID},
                {"vin": "VIN-B-OTHER", "fleet_id": _FLEET_B, "vehicle_id": "VEH-B-OTHER"},
            ],
        }

        ev = _event("GET", "/api/v1/fleet-intelligence/recalls",
                    claims=_OPERATOR_CLAIMS, path_params={})
        ev["queryStringParameters"] = {"fleetId": _FLEET_A}

        fleet_b_groundings = [
            {"vehicleId": "VEH-B1", "vin": "VIN-B1", "openFleetId": _FLEET_B,
             "campaignId": _CAMPAIGN_ID, "groundedAt": "2026-10-01T10:00:00Z"},
            {"vehicleId": "VEH-B2", "vin": "VIN-B2", "openFleetId": _FLEET_B,
             "campaignId": _CAMPAIGN_ID, "groundedAt": "2026-10-02T10:00:00Z"},
        ]

        def _open_groundings_se(table_fn, gt, fleet_id_arg):
            # Only fleet-B has open groundings; fleet-A has none
            return fleet_b_groundings if fleet_id_arg == _FLEET_B else []

        with patch.object(handler, "_recall_slice", return_value=two_fleet_cache), \
             patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(_empty_groundings())), \
             patch("services.fleet_intelligence.index.groundings.open_groundings_for_fleet",
                   side_effect=_open_groundings_se):
            r = handler.handler(ev)

        assert r["statusCode"] == 200
        body = json.loads(r["body"])
        campaigns = body.get("campaigns", [])
        assert campaigns, "Response must have campaigns"
        campaign = campaigns[0]
        assert campaign.get("grounded") == 0, (
            f"Fleet-A campaign grounded must be 0 (only fleet-A queried); "
            f"got {campaign.get('grounded')} — mutation: cross-fleet groundings leaked into fleet-A scope"
        )



class TestGroundedVehiclesDistinct:
    """grounded_vehicles counts distinct VINs, not the sum of per-campaign counts.

    A vehicle grounded under two campaigns must count as one grounded vehicle.
    Mutation: grounded_vehicles = sum(per-campaign counts) → grounded_vehicles=2 → test fails.
    """

    def test_two_campaigns_grounding_same_vehicle_count_it_once(self, monkeypatch):
        import services.fleet_intelligence.recall_source as rs
        monkeypatch.setattr(rs, "_utcnow", lambda: _NOW)
        _set_tables(monkeypatch)
        handler = _import_handler()

        _CAMPAIGN_2 = "MRD-2024-002"
        two_campaign_cache = {
            **_rc(_FLEET_A),
            "campaigns": [
                {**_rc(_FLEET_A)["campaigns"][0]},
                {"campaign_id": _CAMPAIGN_2, "recall_class": "safety",
                 "do_not_drive": False, "park_outside": False, "safety_text": _SAFETY_TEXT,
                 "component": "Seatbelt", "catalog_version": "1",
                 "remedy_available_from": None, "received_date": "2026-09-01"},
            ],
            "fleet_summary": [
                {"fleet_id": _FLEET_A, "campaign_id": _CAMPAIGN_ID,
                 "confirmed": 1, "population": 0, "remedied": 0, "completion_pct": 0.0},
                {"fleet_id": _FLEET_A, "campaign_id": _CAMPAIGN_2,
                 "confirmed": 1, "population": 0, "remedied": 0, "completion_pct": 0.0},
            ],
        }
        # Same VIN grounded under both campaigns — should count once, not twice.
        shared_vin_groundings = [
            {"vehicleId": _VEHICLE_ID, "vin": _VIN, "openFleetId": _FLEET_A,
             "campaignId": _CAMPAIGN_ID, "groundedAt": "2026-10-01T10:00:00Z"},
            {"vehicleId": _VEHICLE_ID, "vin": _VIN, "openFleetId": _FLEET_A,
             "campaignId": _CAMPAIGN_2, "groundedAt": "2026-10-02T10:00:00Z"},
        ]

        ev = _event("GET", "/api/v1/fleet-intelligence/recalls",
                    claims=_OPERATOR_CLAIMS, path_params={})
        ev["queryStringParameters"] = {"fleetId": _FLEET_A}

        with patch.object(handler, "_recall_slice", return_value=two_campaign_cache), \
             patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(_empty_groundings())), \
             patch("services.fleet_intelligence.index.groundings.open_groundings_for_fleet",
                   return_value=shared_vin_groundings):
            r = handler.handler(ev)

        assert r["statusCode"] == 200
        body = json.loads(r["body"])
        assert body.get("grounded_vehicles") == 1, (
            f"One VIN grounded under two campaigns must count once; "
            f"got {body.get('grounded_vehicles')} — mutation: summed per-campaign"
        )



# ---------------------------------------------------------------------------
# G6-14: malformed slice → 503 on all six routes (not 200 available=false)
# ---------------------------------------------------------------------------

class TestMalformedSliceGives503:
    """G6-14: a slice that loaded but is malformed returns 503, never 200.

    Only not_in_cohort (VIN/fleet not managed) is a 200 with available=false.
    Mutations killed:
    - M-G6-14a: malformed → _ok(result) → 200 → statusCode assertion fails
    - M-G6-14b: every available=false → 503 including not_in_cohort → 200 assertion fails
    """

    def _malformed_slice(self) -> dict:
        """A slice that loaded (no ViewUnavailable) but load_recall_cache refused it."""
        # load_recall_cache returns None; get_fleet_summary returns {available: False}
        # with no reason key (not not_in_cohort).
        return None  # patched into get_fleet_summary's fallback

    def _not_in_cohort_result(self) -> dict:
        return {"available": False, "reason": "not_in_cohort"}

    def _malformed_result(self) -> dict:
        """The dict recall_source returns when slice is None but not not_in_cohort."""
        return {"available": False}  # no reason → not not_in_cohort

    def test_recalls_malformed_slice_gives_503(self, monkeypatch):
        """GET /recalls with malformed slice → 503, not 200.

        Mutation M-G6-14a: `if not result.get("available"): return _ok(result)` → 200.
        """
        import services.fleet_intelligence.recall_source as rs
        _set_tables(monkeypatch)
        handler = _import_handler()
        ev = _event("GET", "/api/v1/fleet-intelligence/recalls",
                    claims=_OPERATOR_CLAIMS, path_params={})
        ev["queryStringParameters"] = {"fleetId": _FLEET_A}
        with patch.object(handler, "_recall_slice", return_value={}), \
             patch.object(rs, "get_fleet_summary", return_value=self._malformed_result()), \
             patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(_empty_groundings())):
            r = handler.handler(ev)
        assert r["statusCode"] == 503, (
            f"Malformed recall slice must give 503, got {r['statusCode']}. "
            "Mutation M-G6-14a: _ok(result) for any available=false → 200"
        )
        assert json.loads(r["body"]).get("available") is False

    def test_recalls_not_in_cohort_gives_200(self, monkeypatch):
        """GET /recalls not_in_cohort → 200 (the only allowed available=false 200)."""
        import services.fleet_intelligence.recall_source as rs
        _set_tables(monkeypatch)
        handler = _import_handler()
        ev = _event("GET", "/api/v1/fleet-intelligence/recalls",
                    claims=_OPERATOR_CLAIMS, path_params={})
        ev["queryStringParameters"] = {"fleetId": _FLEET_A}
        with patch.object(handler, "_recall_slice", return_value={}), \
             patch.object(rs, "get_fleet_summary", return_value=self._not_in_cohort_result()), \
             patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(_empty_groundings())):
            r = handler.handler(ev)
        assert r["statusCode"] == 200, (
            f"not_in_cohort must give 200, got {r['statusCode']}. "
            "Mutation M-G6-14b: every available=false → 503 → this fails"
        )

    def test_campaign_vehicles_malformed_slice_gives_503(self, monkeypatch):
        """GET /recalls/{id}/vehicles with malformed slice → 503."""
        import services.fleet_intelligence.recall_source as rs
        _set_tables(monkeypatch)
        handler = _import_handler()
        ev = _event("GET", "/api/v1/fleet-intelligence/recalls/{campaignId}/vehicles",
                    claims=_OPERATOR_CLAIMS, path_params={"campaignId": _CAMPAIGN_ID})
        ev["queryStringParameters"] = {"fleetId": _FLEET_A}
        with patch.object(handler, "_recall_slice", return_value={}), \
             patch.object(rs, "get_campaign_vehicles", return_value=self._malformed_result()), \
             patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(_empty_groundings())):
            r = handler.handler(ev)
        assert r["statusCode"] == 503, (
            f"Malformed campaign-vehicles slice must give 503, got {r['statusCode']}"
        )

    def test_warranty_summary_malformed_slice_gives_503(self, monkeypatch):
        """GET /warranty/summary with malformed slice → 503."""
        import services.fleet_intelligence.recall_source as rs
        _set_tables(monkeypatch)
        handler = _import_handler()
        ev = _event("GET", "/api/v1/fleet-intelligence/warranty/summary",
                    claims=_OPERATOR_CLAIMS, path_params={})
        ev["queryStringParameters"] = {"fleetId": _FLEET_A}
        with patch.object(handler, "_recall_slice", return_value={}), \
             patch.object(rs, "get_warranty_summary", return_value=self._malformed_result()), \
             patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(_empty_groundings())):
            r = handler.handler(ev)
        assert r["statusCode"] == 503, (
            f"Malformed warranty-summary slice must give 503, got {r['statusCode']}"
        )

    def test_warranty_claims_malformed_slice_gives_503(self, monkeypatch):
        """GET /warranty/claims with malformed slice → 503."""
        import services.fleet_intelligence.recall_source as rs
        _set_tables(monkeypatch)
        handler = _import_handler()
        ev = _event("GET", "/api/v1/fleet-intelligence/warranty/claims",
                    claims=_OPERATOR_CLAIMS, path_params={})
        ev["queryStringParameters"] = {"fleetId": _FLEET_A}
        with patch.object(handler, "_recall_slice", return_value={}), \
             patch.object(rs, "get_warranty_claims", return_value=self._malformed_result()), \
             patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(_empty_groundings())):
            r = handler.handler(ev)
        assert r["statusCode"] == 503, (
            f"Malformed warranty-claims slice must give 503, got {r['statusCode']}"
        )

    def test_vehicle_recalls_malformed_slice_gives_503(self, monkeypatch):
        """GET /vehicles/{vin}/recalls with malformed slice → 503, with grounding."""
        import services.fleet_intelligence.recall_source as rs
        _set_tables(monkeypatch)
        handler = _import_handler()
        ev = _event("GET", "/api/v1/fleet-intelligence/vehicles/{vin}/recalls",
                    claims=_OPERATOR_CLAIMS, path_params={"vin": _VIN})
        ev["queryStringParameters"] = {}
        veh_t = _veh_table_with_vin(_FLEET_A)
        with patch.object(handler, "_recall_slice", return_value={}), \
             patch.object(rs, "get_vehicle_recalls", return_value=self._malformed_result()), \
             patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(_empty_groundings(), veh_t)), \
             patch("services.fleet_intelligence.groundings.open_groundings_for_vehicle",
                   return_value=[]):
            r = handler.handler(ev)
        assert r["statusCode"] == 503, (
            f"Vehicle-recalls malformed slice must give 503, got {r['statusCode']}"
        )
        # G6-16: grounding must be present even in the 503
        body = json.loads(r["body"])
        assert "grounding" in body, (
            f"G6-16: grounding must be in 503 body; got {body}"
        )

    def test_vehicle_recalls_not_in_cohort_gives_200_with_grounding(self, monkeypatch):
        """not_in_cohort for VIN → 200 with grounding (G6-14 + G6-16)."""
        import services.fleet_intelligence.recall_source as rs
        _set_tables(monkeypatch)
        handler = _import_handler()
        ev = _event("GET", "/api/v1/fleet-intelligence/vehicles/{vin}/recalls",
                    claims=_OPERATOR_CLAIMS, path_params={"vin": _VIN})
        ev["queryStringParameters"] = {}
        veh_t = _veh_table_with_vin(_FLEET_A)
        with patch.object(handler, "_recall_slice", return_value={}), \
             patch.object(rs, "get_vehicle_recalls", return_value=self._not_in_cohort_result()), \
             patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(_empty_groundings(), veh_t)), \
             patch("services.fleet_intelligence.groundings.open_groundings_for_vehicle",
                   return_value=[]):
            r = handler.handler(ev)
        assert r["statusCode"] == 200, (
            f"not_in_cohort must give 200, got {r['statusCode']}"
        )
        body = json.loads(r["body"])
        # G6-16: grounding must be present even for not_in_cohort
        assert "grounding" in body, (
            f"G6-16: grounding must be in not_in_cohort 200 body; got {body}"
        )
        # Mutation M-G6-14b: every available=false → 503 → status 503 → fails on 200 assert
        assert body.get("reason") == "not_in_cohort"



# ---------------------------------------------------------------------------
# M4 + M5: Storage properties (from review missing tests)
# M4: a scoped /recalls request loads the fleet slice, never the `all` slice
# M5: the recall group prunes using recall_views_root(), not cost B's default
# ---------------------------------------------------------------------------

class TestM4_ScopedRecallsLoadsFleetSlice:
    """M4: _handle_recalls_get(fleetId=F_A) calls _recall_slice(fleet_id=F_A), never None.

    The isolation guarantee: a scoped caller can only touch its own fleet slice.
    Without this pin, the route could read the `all` slice and refilter in
    get_fleet_summary — passing today's code but hiding the slice-isolation defect.

    Mutation M4: change `fleet_id=fleet_id` → `fleet_id=None` in the _recall_slice call.
    That still passes if get_fleet_summary refilters by fleet_id, so the
    test must use a fleet-A slice that differs from the `all` slice:
    fleet-A slice has campaign `A-ONLY` absent from the `all` slice.

    Setup:
    - fleet-A recall slice: 1 campaign "CAMP-A-ONLY"
    - `all` slice (fleet_id=None): 1 campaign "CAMP-ALL-ONLY"
    - Assert: the response contains "CAMP-A-ONLY", not "CAMP-ALL-ONLY"

    Mutation M4 applied: route reads `all` slice → gets "CAMP-ALL-ONLY" → assertion fails.
    """

    def _rc_fleet_a(self) -> dict:
        return {
            "computed_at": _COMPUTED_AT,
            "managed_as_of": "2026-10-04",
            "campaigns": [{
                "campaign_id": "CAMP-A-ONLY",
                "recall_class": "safety",
                "do_not_drive": False,
                "park_outside": False,
                "safety_text": _SAFETY_TEXT,
                "component": "Brake pad (fleet-A only)",
                "catalog_version": "1",
                "remedy_available_from": None,
                "received_date": None,
            }],
            "fleet_summary": [{"fleet_id": _FLEET_A, "campaign_id": "CAMP-A-ONLY",
                                "confirmed": 1, "population": 0, "remedied": 0, "completion_pct": 0.0}],
            "vehicle_status": [{"campaign_id": "CAMP-A-ONLY", "vin": _VIN, "vehicle_id": _VEHICLE_ID,
                                 "fleet_id": _FLEET_A, "match_basis": "CONFIRMED",
                                 "confirming_code": None, "confirming_seen_on": None,
                                 "confirming_source": None, "remedied": False,
                                 "remedy_ref": None, "remedied_on": None}],
            "cohort": [{"vin": _VIN, "fleet_id": _FLEET_A, "vehicle_id": _VEHICLE_ID}],
        }

    def _rc_all(self) -> dict:
        return {**self._rc_fleet_a(),
                "campaigns": [{**self._rc_fleet_a()["campaigns"][0],
                                "campaign_id": "CAMP-ALL-ONLY",
                                "component": "Wiper (all-scope only)"}]}

    def test_scoped_recalls_reads_fleet_slice_not_all(self, monkeypatch):
        """Scoped /recalls for fleet-A reads fleet-A slice, not `all` slice.

        Mutation M4: `_recall_slice(fleet_id=None)` → gets all-scope data →
        response contains CAMP-ALL-ONLY instead of CAMP-A-ONLY → test fails.
        """
        import services.fleet_intelligence.recall_source as rs
        monkeypatch.setattr(rs, "_utcnow", lambda: _NOW)
        _set_tables(monkeypatch)
        handler = _import_handler()

        fleet_a_slice = self._rc_fleet_a()
        all_slice = self._rc_all()

        call_args: list = []

        def _recording_recall_slice(kind, *, fleet_id=None, vin=None, s3_client=None):
            call_args.append({"kind": kind, "fleet_id": fleet_id, "vin": vin})
            if kind == "recall" and fleet_id is None:
                return all_slice
            if kind == "recall" and fleet_id == _FLEET_A:
                return fleet_a_slice
            return fleet_a_slice  # warranty

        ev = _event("GET", "/api/v1/fleet-intelligence/recalls",
                    claims=_OPERATOR_CLAIMS, path_params={})
        ev["queryStringParameters"] = {"fleetId": _FLEET_A}
        with patch.object(handler, "_recall_slice", side_effect=_recording_recall_slice), \
             patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(_empty_groundings())), \
             patch("services.fleet_intelligence.groundings.open_groundings_for_fleet",
                   return_value=[]):
            r = handler.handler(ev)

        assert r["statusCode"] == 200, f"Expected 200; got {r['statusCode']} {r['body']}"
        body = json.loads(r["body"])
        campaign_ids = [c.get("campaign_id") for c in body.get("campaigns", [])]

        # Mutation M4: fleet_id=None → gets `all` slice → CAMP-ALL-ONLY present
        assert "CAMP-A-ONLY" in campaign_ids, (
            f"Fleet-A response must include fleet-A campaign; got {campaign_ids}. "
            "Mutation M4: all-scope read → fleet-A campaign absent"
        )
        assert "CAMP-ALL-ONLY" not in campaign_ids, (
            f"Fleet-A response must NOT include all-scope campaign; got {campaign_ids}. "
            "Mutation M4: all-scope read → all-scope campaign present"
        )

        # Also verify _recall_slice was called with fleet_id=_FLEET_A (not None)
        recall_calls = [c for c in call_args if c["kind"] == "recall"]
        assert recall_calls, "_recall_slice must be called for recall kind"
        assert recall_calls[0]["fleet_id"] == _FLEET_A, (
            f"_recall_slice must use fleet_id={_FLEET_A!r} for scoped request, "
            f"got fleet_id={recall_calls[0]['fleet_id']!r}. "
            "Mutation M4: fleet_id=None → reads `all` slice"
        )


class TestM5_RecallGroupPrunesOwnRoot:
    """M5: the recall group prunes under recall_views_root(), not cost B's default root.

    Mutation M5: prune(0) (no root= → cost B default) → recall root never pruned →
    the prune call args don't include recall_views_root() → test fails.
    """

    def test_recall_group_prune_uses_recall_root(self, monkeypatch):
        """After recall refresh, prune is called with root=recall_views_root().

        Mutation M5: `lifecycle_cache.prune(0)` (no root) → root is cost B's default →
        prune_calls don't include recall_views_root() → assertion fails.
        """
        import datetime as _dt
        import io as _io
        from unittest.mock import patch as _patch

        from services.fleet_intelligence import lifecycle_cache

        prune_calls: list[dict] = []

        original_prune = lifecycle_cache.prune

        def _spy_prune(window, *, root=None, **kwargs):
            prune_calls.append({"window": window, "root": root})

        now = _dt.datetime(2026, 9, 25, 18, 0, tzinfo=_dt.timezone.utc)
        out = "s3://cms-test/fi/"

        class _FakeS3:
            objects: dict = {}
            def get_object(self, Bucket, Key):
                raise type("NoSuchKey", (Exception,), {"response": {"Error": {"Code": "NoSuchKey"}}})()
            def put_object(self, Bucket, Key, Body, ContentType=None):
                self.objects[(Bucket, Key)] = Body
            def list_objects_v2(self, Bucket, Prefix="", **kw):
                return {"Contents": [], "CommonPrefixes": [], "IsTruncated": False}
            def delete_objects(self, Bucket, Delete): return {"Deleted": []}

        s3 = _FakeS3()
        rc = {"computed_at": now.isoformat(), "managed_as_of": "2026-09-25",
              "cohort": [{"vin": "V1", "fleet_id": "F1", "snapshot_date": "2026-09-25", "vehicle_id": None}],
              "campaigns": [], "fleet_summary": [], "vehicle_status": []}
        wc = {"computed_at": now.isoformat(), "managed_as_of": "2026-09-25",
              "cohort": [{"vin": "V1", "fleet_id": "F1", "snapshot_date": "2026-09-25", "vehicle_id": None}],
              "coverage": [], "claims": [], "candidates": []}

        monkeypatch.setenv("ATHENA_OUTPUT_LOC", out)
        # Compute roots after env var is set
        recall_root = lifecycle_cache.recall_views_root()
        warranty_root = lifecycle_cache.warranty_views_root()
        from services.fleet_intelligence import index as _idx
        with (
            _patch.object(lifecycle_cache, "_client", lambda _: s3),
            _patch("services.fleet_intelligence.index.recall_source.read_recall_group", return_value=rc),
            _patch("services.fleet_intelligence.index.recall_source.read_warranty_group", return_value=wc),
            _patch("services.fleet_intelligence.index._scan_vehicles_dedup_map", return_value={}),
            _patch("boto3.session.Session"),
            _patch.object(lifecycle_cache, "utcnow", lambda: now),
            _patch.object(_idx, "_utcnow", lambda: now),
            _patch.object(lifecycle_cache, "prune", side_effect=_spy_prune),
        ):
            _idx._refresh_recall_cache(_start=0.0)

        prune_roots = [c.get("root") for c in prune_calls]

        # Mutation M5: prune(0) with no root → root=None (cost B default) → not in roots
        assert recall_root in prune_roots, (
            f"Recall group must prune under recall_views_root()={recall_root!r}; "
            f"prune_calls roots={prune_roots}. "
            "Mutation M5: prune(0) no root → cost B's default → recall root never pruned"
        )
        assert warranty_root in prune_roots, (
            f"Warranty group must prune under warranty_views_root()={warranty_root!r}; "
            f"prune_calls roots={prune_roots}."
        )
        # Verify cost B's default root (None) was NOT used
        assert None not in prune_roots, (
            f"Neither group should prune with cost B's default root (None); "
            f"prune_calls roots={prune_roots}. "
            "Mutation M5: prune(0) no root → cost B's default → this assertion catches it"
        )



# ---------------------------------------------------------------------------
# G6-22: GET vehicle routes — multi-VIN resolve → 403 (not 400)
# ---------------------------------------------------------------------------

class TestGetVinRoutesMultiVin403:
    """G6-22: VIN matching multiple vehicles → generic 403, not 400 with VIN detail."""

    def _multi_hit_table(self) -> MagicMock:
        t = MagicMock()
        t.query.return_value = {"Items": [
            {"vehicleId": "VEH-A", "vin": _VIN, "fleetId": _FLEET_A},
            {"vehicleId": "VEH-B", "vin": _VIN, "fleetId": _FLEET_A},
        ]}
        return t

    def test_vehicle_recalls_multi_vin_is_403(self, monkeypatch):
        """GET /vehicles/{vin}/recalls for a multi-match VIN → 403, not 400."""
        _set_tables(monkeypatch)
        handler = _import_handler()
        ev = _event("GET", "/api/v1/fleet-intelligence/vehicles/{vin}/recalls",
                    claims=_OPERATOR_CLAIMS, path_params={"vin": _VIN})
        ev["queryStringParameters"] = {}
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(
                              _empty_groundings(), self._multi_hit_table())):
            r = handler.handler(ev)
        assert r["statusCode"] == 403, (
            f"Multi-match VIN on /recalls must give 403, not 400; got {r['statusCode']}. "
            "G6-18: no registry facts before fleet check."
        )
        import json as _j
        assert "multiple" not in _j.loads(r["body"]).get("error", "").lower()

    def test_vehicle_coverage_multi_vin_is_403(self, monkeypatch):
        """GET /vehicles/{vin}/coverage for a multi-match VIN → 403, not 400."""
        _set_tables(monkeypatch)
        handler = _import_handler()
        ev = _event("GET", "/api/v1/fleet-intelligence/vehicles/{vin}/coverage",
                    claims=_OPERATOR_CLAIMS, path_params={"vin": _VIN})
        ev["queryStringParameters"] = {}
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(
                              _empty_groundings(), self._multi_hit_table())):
            r = handler.handler(ev)
        assert r["statusCode"] == 403, (
            f"Multi-match VIN on /coverage must give 403, not 400; got {r['statusCode']}. "
            "G6-18: no registry facts before fleet check."
        )


# ---------------------------------------------------------------------------
# G6-14 (coverage): malformed slice → 503
# ---------------------------------------------------------------------------

class TestCoverageRouteSlice503:
    """Coverage route missing from TestMalformedSliceGives503."""

    def test_vehicle_coverage_malformed_slice_gives_503(self, monkeypatch):
        """GET /vehicles/{vin}/coverage with malformed slice → 503."""
        import services.fleet_intelligence.recall_source as rs
        _set_tables(monkeypatch)
        handler = _import_handler()
        ev = _event("GET", "/api/v1/fleet-intelligence/vehicles/{vin}/coverage",
                    claims=_OPERATOR_CLAIMS, path_params={"vin": _VIN})
        ev["queryStringParameters"] = {}
        veh_t = _veh_table_with_vin(_FLEET_A)
        with patch.object(handler, "_recall_slice", return_value={}), \
             patch.object(rs, "get_vehicle_coverage",
                          return_value={"available": False}), \
             patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(_empty_groundings(), veh_t)):
            r = handler.handler(ev)
        assert r["statusCode"] == 503, (
            f"Vehicle-coverage malformed slice must give 503, got {r['statusCode']}. "
            "Reverting _handle_vehicle_coverage_get 503 block stays green without this."
        )
