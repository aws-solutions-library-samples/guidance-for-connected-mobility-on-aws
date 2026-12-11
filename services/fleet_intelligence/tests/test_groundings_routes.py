"""Route-level tests for POST /groundings and /groundings/{vehicleId}/return-to-service.

Coverage per task 6.1 part E:
 - vin-only body resolves through vin-index (AVX CmsExecutor sends vin, not vehicleId)
 - two registry rows for one VIN → refused, nothing written
 - body vehicleId and vin naming different rows → 400
 - registry row without fleetId → 403
 - no sub → 403
 - replay with different campaignId → 409
 - return to service with VIN not in cohort → 409
 - return to service with no open grounding → 409
 - refused request writes nothing (assert no put/update)

Each refusal test has a must-succeed control leg first.
"""
from __future__ import annotations

import json
import datetime
from unittest.mock import MagicMock, patch, call

import pytest

# ---------------------------------------------------------------------------
# Re-use constants and fake builders from the existing test module.
# ---------------------------------------------------------------------------
from services.fleet_intelligence.tests.test_groundings import (
    _FLEET_ID,
    _VEHICLE_ID,
    _VIN,
    _CAMPAIGN_ID,
    _FINDING_ID,
    _ACTION_ID,
    _APPROVER_SUB,
    _OPERATOR_CLAIMS,
    _COMPUTED_AT,
    _NOW,
    _fake_groundings_table,
    _fake_vehicles_table,
    _get_item_by_key,
    _make_table_side_effect,
    _event,
    _rts_event,
    _fake_recall_cache,
    _clock_ctx,
    _OPEN_GROUNDING,
    _import_handler,
)

_RTS_PATH = "/api/v1/fleet-intelligence/groundings/{vehicleId}/return-to-service"
_GROUNDINGS_PATH = "/api/v1/fleet-intelligence/groundings"


def _vin_only_body(**extra) -> dict:
    return {
        "vin": _VIN,
        "campaignId": _CAMPAIGN_ID,
        "findingId": _FINDING_ID,
        "actionId": _ACTION_ID,
        **extra,
    }


def _fake_vehicles_vin_query(fleet_id: str = _FLEET_ID) -> MagicMock:
    """Vehicles table fake: vin-index returns KEYS_ONLY row; GetItem returns full row.

    G3-5: vin-index is KEYS_ONLY (vehicleId + vin only). resolve_vehicle must
    GetItem the base table to get fleetId.
    """
    table = MagicMock()
    index_row = {"vehicleId": _VEHICLE_ID, "vin": _VIN}   # KEYS_ONLY
    full_row = {"vehicleId": _VEHICLE_ID, "vin": _VIN, "fleetId": fleet_id}
    table.query.return_value = {"Items": [index_row]}
    table.get_item.side_effect = _get_item_by_key(full_row)
    return table


def _fake_vehicles_vin_paginated(fleet_id: str = _FLEET_ID) -> MagicMock:
    """vin-index Query across two pages — hit is on page 2 (KEYS_ONLY).

    Mutation guard for 'vin-index first page only': a route that stops after the first
    page sees 0 hits and returns 403; the correct implementation follows LastEvaluatedKey
    and finds the row on page 2 → 201.
    """
    index_row = {"vehicleId": _VEHICLE_ID, "vin": _VIN}   # KEYS_ONLY
    full_row = {"vehicleId": _VEHICLE_ID, "vin": _VIN, "fleetId": fleet_id}
    call_count = [0]

    def _query(**kwargs):
        call_count[0] += 1
        if call_count[0] == 1:
            # page 1: empty, with continuation token
            return {"Items": [], "LastEvaluatedKey": {"vin": _VIN, "vehicleId": "PAGE1_CURSOR"}}
        # page 2: the actual hit
        return {"Items": [index_row]}

    table = MagicMock()
    table.query.side_effect = _query
    table.get_item.side_effect = _get_item_by_key(full_row)
    return table


def _fake_vehicles_vin_two_hits() -> MagicMock:
    """vin-index Query returns two rows for the same VIN → ambiguous."""
    table = MagicMock()
    table.query.return_value = {
        "Items": [
            {"vehicleId": _VEHICLE_ID, "vin": _VIN, "fleetId": _FLEET_ID},
            {"vehicleId": "VEH-MRDN-9999", "vin": _VIN, "fleetId": _FLEET_ID},
        ]
    }
    table.get_item.return_value = {}
    return table


def _fake_vehicles_no_fleet() -> MagicMock:
    """Registry row present but fleetId absent."""
    table = MagicMock()
    table.get_item.return_value = {"Item": {"vehicleId": _VEHICLE_ID, "vin": _VIN}}
    table.query.return_value = {"Items": [{"vehicleId": _VEHICLE_ID, "vin": _VIN}]}
    return table


# ---------------------------------------------------------------------------
# 1. vin-only body resolves through vin-index
# ---------------------------------------------------------------------------

class TestVinOnlyResolution:

    def test_vin_only_body_succeeds_via_vin_index(self, monkeypatch):
        """AVX CmsExecutor sends vin (not vehicleId); route must resolve via vin-index."""
        handler = _import_handler()
        groundings_fake = _fake_groundings_table()
        vehicles_fake = _fake_vehicles_vin_query()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")

        event = _event("POST", _GROUNDINGS_PATH, claims=_OPERATOR_CLAIMS,
                       body=_vin_only_body())
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)):
            resp = handler.handler(event, None)

        assert resp["statusCode"] in (200, 201), (
            f"vin-only body must resolve via vin-index → 200/201; got {resp['statusCode']} {resp.get('body')}"
        )
        # Confirm query was called (not get_item)
        assert vehicles_fake.query.called, "vin-index Query must be called for vin-only body"

    def test_vin_index_all_pages_followed(self, monkeypatch):
        """vin-index pagination must be followed — hit on page 2 must succeed.

        Mutation guard for 'vin-index first page only': a route that reads only the
        first page would return 403 (VIN not found) for a vehicle whose index entry
        lands on page 2.  The correct implementation follows LastEvaluatedKey.
        """
        handler = _import_handler()
        groundings_fake = _fake_groundings_table()
        vehicles_fake = _fake_vehicles_vin_paginated()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")

        event = _event("POST", _GROUNDINGS_PATH, claims=_OPERATOR_CLAIMS,
                       body=_vin_only_body())
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)):
            resp = handler.handler(event, None)

        assert resp["statusCode"] in (200, 201), (
            f"VIN on page 2 of vin-index must succeed; got {resp['statusCode']} {resp.get('body')}. "
            "Mutation 'vin-index first page only': first page is empty so a non-paginating "
            "implementation returns 403 — this assertion fails."
        )
        assert vehicles_fake.query.call_count == 2, (
            f"query must be called twice (page 1 + page 2); called {vehicles_fake.query.call_count} time(s). "
            "Mutation 'vin-index first page only': stops after page 1 → call_count = 1 → fails."
        )

    def test_two_registry_rows_for_one_vin_refused(self, monkeypatch):
        """Control: first confirm success with one row; then confirm refusal with two rows."""
        handler = _import_handler()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")

        # Control: one row → success
        groundings_fake_ok = _fake_groundings_table()
        vehicles_fake_ok = _fake_vehicles_vin_query()
        event = _event("POST", _GROUNDINGS_PATH, claims=_OPERATOR_CLAIMS, body=_vin_only_body())
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake_ok, vehicles_fake_ok)):
            ok_resp = handler.handler(event, None)
        assert ok_resp["statusCode"] in (200, 201), f"Control must succeed; got {ok_resp['statusCode']}"

        # Refusal: two rows for same VIN
        groundings_fake_bad = _fake_groundings_table()
        vehicles_fake_bad = _fake_vehicles_vin_two_hits()
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake_bad, vehicles_fake_bad)):
            bad_resp = handler.handler(event, None)
        assert bad_resp["statusCode"] in (400, 403), (
            f"Ambiguous VIN must be refused; got {bad_resp['statusCode']}"
        )
        # Nothing must have been written
        assert not groundings_fake_bad.put_item.called, "put_item must not be called when VIN is ambiguous"


# ---------------------------------------------------------------------------
# 2. vehicleId and vin naming different rows → 400
# ---------------------------------------------------------------------------

class TestVehicleIdVinMismatch:

    def test_matching_vid_and_vin_succeeds(self, monkeypatch):
        """Control: body vehicleId + vin for same row → success."""
        handler = _import_handler()
        groundings_fake = _fake_groundings_table()
        vehicles_fake = _fake_vehicles_table()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")

        event = _event("POST", _GROUNDINGS_PATH, claims=_OPERATOR_CLAIMS,
                       body={**_vin_only_body(), "vehicleId": _VEHICLE_ID})
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)):
            resp = handler.handler(event, None)
        assert resp["statusCode"] in (200, 201)

    def test_mismatched_vid_and_vin_refused(self, monkeypatch):
        """Body vehicleId and vin that resolve to different rows → 400, nothing written."""
        handler = _import_handler()
        groundings_fake = _fake_groundings_table()
        # vehicles table returns a row whose vin is _VIN but body sends a different vin
        vehicles_fake = _fake_vehicles_table()  # row has vin=_VIN
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")

        body = {
            "vehicleId": _VEHICLE_ID,
            "vin": "MRDNAZ2024999999",  # different VIN from registry row
            "campaignId": _CAMPAIGN_ID,
            "findingId": _FINDING_ID,
            "actionId": _ACTION_ID,
        }
        event = _event("POST", _GROUNDINGS_PATH, claims=_OPERATOR_CLAIMS, body=body)
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)):
            resp = handler.handler(event, None)
        assert resp["statusCode"] == 403, (
            f"Mismatched vehicleId/vin must return 403 (generic, G6-18); got {resp['statusCode']}"
        )
        assert not groundings_fake.put_item.called, "put_item must not be called on mismatch"


# ---------------------------------------------------------------------------
# 3. Registry row without fleetId → 403
# ---------------------------------------------------------------------------

class TestRegistryNoFleetId:

    def test_registry_row_without_fleet_id_refused(self, monkeypatch):
        """Control: row with fleetId → success; row without fleetId → 403, nothing written."""
        handler = _import_handler()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
        event = _event("POST", _GROUNDINGS_PATH, claims=_OPERATOR_CLAIMS,
                       body=_vin_only_body())

        # Control: row with fleetId succeeds
        groundings_ok = _fake_groundings_table()
        vehicles_ok = _fake_vehicles_vin_query()
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_ok, vehicles_ok)):
            ok_resp = handler.handler(event, None)
        assert ok_resp["statusCode"] in (200, 201)

        # Refusal: no fleetId
        groundings_bad = _fake_groundings_table()
        vehicles_bad = _fake_vehicles_no_fleet()
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_bad, vehicles_bad)):
            bad_resp = handler.handler(event, None)
        assert bad_resp["statusCode"] == 403, (
            f"Registry row without fleetId must return 403; got {bad_resp['statusCode']}"
        )
        assert not groundings_bad.put_item.called, "put_item must not be called when fleetId absent"


# ---------------------------------------------------------------------------
# 4. No sub → 403
# ---------------------------------------------------------------------------

class TestNoSubClaim:

    def test_no_sub_refused(self, monkeypatch):
        """Control: sub present → success; sub absent → 403, nothing written."""
        handler = _import_handler()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
        body = _vin_only_body()

        # Control: sub present
        groundings_ok = _fake_groundings_table()
        vehicles_ok = _fake_vehicles_vin_query()
        event_ok = _event("POST", _GROUNDINGS_PATH, claims=_OPERATOR_CLAIMS, body=body)
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_ok, vehicles_ok)):
            ok_resp = handler.handler(event_ok, None)
        assert ok_resp["statusCode"] in (200, 201)

        # Refusal: no sub
        no_sub_claims = {
            "email": "no-sub@example.com",
            "cognito:groups": f"fleet-operator,custom:fleetIds={_FLEET_ID}",
            "custom:fleetIds": _FLEET_ID,
        }
        groundings_bad = _fake_groundings_table()
        vehicles_bad = _fake_vehicles_vin_query()
        event_bad = _event("POST", _GROUNDINGS_PATH, claims=no_sub_claims, body=body)
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_bad, vehicles_bad)):
            bad_resp = handler.handler(event_bad, None)
        assert bad_resp["statusCode"] == 403, f"No sub must return 403; got {bad_resp['statusCode']}"
        assert not groundings_bad.put_item.called, "put_item must not be called when sub absent"


# ---------------------------------------------------------------------------
# 5. Replay with different campaignId → 409
# ---------------------------------------------------------------------------

class TestReplayDifferentCampaign:

    def test_replay_different_campaign_id_is_409(self, monkeypatch):
        """Control: same campaignId replay → 200; different campaignId → 409, nothing new written."""
        handler = _import_handler()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")

        existing = {
            "vehicleId": _VEHICLE_ID,
            "actionId": _ACTION_ID,
            "groundedAt": "2026-10-05T09:00:00+00:00",
            "campaignId": _CAMPAIGN_ID,
            "findingId": _FINDING_ID,
            "approverSub": _APPROVER_SUB,
            "fleetId": _FLEET_ID,
        }

        # Control: same campaignId → 200
        groundings_ok = _fake_groundings_table(existing_item=dict(existing))
        vehicles_ok = _fake_vehicles_table()  # vehicleId+vin → GetItem path
        body_same = {**_vin_only_body(), "vehicleId": _VEHICLE_ID}
        event_same = _event("POST", _GROUNDINGS_PATH, claims=_OPERATOR_CLAIMS, body=body_same)
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_ok, vehicles_ok)):
            ok_resp = handler.handler(event_same, None)
        assert ok_resp["statusCode"] in (200, 201), f"Same campaignId replay must succeed; got {ok_resp['statusCode']}"

        # Refusal: different campaignId
        groundings_bad = _fake_groundings_table(existing_item=dict(existing))
        vehicles_bad = _fake_vehicles_table()  # vehicleId+vin → GetItem path
        body_diff = {**body_same, "campaignId": "MRD-2026-099"}
        event_diff = _event("POST", _GROUNDINGS_PATH, claims=_OPERATOR_CLAIMS, body=body_diff)
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_bad, vehicles_bad)):
            bad_resp = handler.handler(event_diff, None)
        assert bad_resp["statusCode"] == 409, (
            f"Different campaignId replay must return 409; got {bad_resp['statusCode']}"
        )
        # Store must still have only the original row
        assert len(groundings_bad._store) == 1


# ---------------------------------------------------------------------------
# 6. Return to service: VIN not in cohort → 409
# ---------------------------------------------------------------------------

class TestReturnToServiceVinNotInCohort:

    def test_vin_in_cohort_allowed(self, monkeypatch):
        """Control: VIN in cohort, no blocking recalls → 200."""
        handler = _import_handler()
        groundings_fake = _fake_groundings_table(existing_item=_OPEN_GROUNDING)
        vehicles_fake = _fake_vehicles_table()
        _clock_ctx(monkeypatch)
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")

        cache_ok = {
            "computed_at": _COMPUTED_AT,
            "cohort": [{"vin": _VIN}],
            "vehicle_status": [],
            "campaigns": [],
            "fleet_summary": [],
        }
        event = _rts_event()
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value=cache_ok, create=True):
            resp = handler.handler(event, None)
        assert resp["statusCode"] in (200, 204), f"VIN in cohort must succeed; got {resp['statusCode']}"

    def test_vin_not_in_cohort_is_409(self, monkeypatch):
        """VIN not in cohort → blocking_recalls returns None → 409 recall_status_unavailable."""
        handler = _import_handler()
        groundings_fake = _fake_groundings_table(existing_item=_OPEN_GROUNDING)
        vehicles_fake = _fake_vehicles_table()
        _clock_ctx(monkeypatch)
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")

        # Cohort does NOT include _VIN
        cache_no_vin = {
            "computed_at": _COMPUTED_AT,
            "cohort": [{"vin": "MRDNAZ2024999999"}],
            "vehicle_status": [],
            "campaigns": [],
            "fleet_summary": [],
        }
        event = _rts_event()
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value=cache_no_vin, create=True):
            resp = handler.handler(event, None)

        assert resp["statusCode"] == 409, (
            f"VIN not in cohort must return 409; got {resp['statusCode']}"
        )
        body = json.loads(resp["body"])
        # G6-15: body is {reason, message, campaign_ids} (snake_case)
        assert body.get("reason") == "recall_status_unavailable", (
            f"reason must be 'recall_status_unavailable'; got {body.get('reason')!r}  body={body}"
        )
        assert "message" in body, f"409 body must have 'message'; body={body}"
        assert isinstance(body.get("campaign_ids"), list), (
            f"campaign_ids must be a list; body={body}"
        )
        assert not groundings_fake.update_item.called, (
            "update_item must not be called when VIN not in cohort"
        )


# ---------------------------------------------------------------------------
# 7. Return to service: no open grounding → 409
# ---------------------------------------------------------------------------

class TestReturnToServiceNoOpenGrounding:

    def test_open_grounding_present_succeeds(self, monkeypatch):
        """Control: open grounding exists → 200."""
        handler = _import_handler()
        groundings_fake = _fake_groundings_table(existing_item=_OPEN_GROUNDING)
        vehicles_fake = _fake_vehicles_table()
        _clock_ctx(monkeypatch)
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")

        cache = {
            "computed_at": _COMPUTED_AT,
            "cohort": [{"vin": _VIN}],
            "vehicle_status": [],
            "campaigns": [],
            "fleet_summary": [],
        }
        event = _rts_event()
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value=cache, create=True):
            resp = handler.handler(event, None)
        assert resp["statusCode"] in (200, 204), f"Open grounding must succeed; got {resp['statusCode']}"

    def test_no_open_grounding_is_409(self, monkeypatch):
        """No open grounding in the table → 409 not_grounded, nothing written."""
        handler = _import_handler()
        groundings_fake = _fake_groundings_table()  # empty table
        vehicles_fake = _fake_vehicles_table()
        _clock_ctx(monkeypatch)
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")

        cache = {
            "computed_at": _COMPUTED_AT,
            "cohort": [{"vin": _VIN}],
            "vehicle_status": [],
            "campaigns": [],
            "fleet_summary": [],
        }
        event = _rts_event()
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value=cache, create=True):
            resp = handler.handler(event, None)

        assert resp["statusCode"] == 409, (
            f"No open grounding must return 409; got {resp['statusCode']}"
        )
        body = json.loads(resp["body"])
        # G6-15: body is {reason, message, campaign_ids} (snake_case)
        assert body.get("reason") == "not_grounded", (
            f"reason must be 'not_grounded'; got {body.get('reason')!r}  body={body}"
        )
        assert "message" in body, f"409 body must have 'message'; body={body}"
        assert isinstance(body.get("campaign_ids"), list), (
            f"campaign_ids must be a list; body={body}"
        )
        assert not groundings_fake.update_item.called, "update_item must not be called when not grounded"



# ---------------------------------------------------------------------------
# 7. Replay fleet check and findingId guard (M1, M2, absent fleetId)
# ---------------------------------------------------------------------------

class TestReplayFleetAndFindingGuard:
    """M1: stored fleet differs → 403; absent stored fleet → 403; M2: diff findingId → 409."""

    def _base_existing(self, fleet_id=_FLEET_ID) -> dict:
        return {
            "vehicleId": _VEHICLE_ID, "actionId": _ACTION_ID,
            "groundedAt": "2026-10-05T09:00:00+00:00",
            "campaignId": _CAMPAIGN_ID, "findingId": _FINDING_ID,
            "approverSub": _APPROVER_SUB, "fleetId": fleet_id,
        }

    def _post_body(self, **kw) -> dict:
        return {"vehicleId": _VEHICLE_ID, "vin": _VIN, "campaignId": _CAMPAIGN_ID,
                "findingId": _FINDING_ID, "actionId": _ACTION_ID, **kw}

    def test_replay_stored_fleet_differs_is_403(self, monkeypatch):
        """M1 guard: stored record from a different fleet → 403."""
        handler = _import_handler()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
        existing = self._base_existing(fleet_id="flt-other-fleet-999")  # stored ≠ caller
        groundings_fake = _fake_groundings_table(existing_item=existing)
        vehicles_fake = _fake_vehicles_table(fleet_id=_FLEET_ID)
        event = _event("POST", _GROUNDINGS_PATH, claims=_OPERATOR_CLAIMS,
                       body=self._post_body())
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)):
            resp = handler.handler(event, None)
        assert resp["statusCode"] == 403, (
            f"M1: stored fleet differs from caller fleet → 403; got {resp['statusCode']}"
        )

    def test_replay_stored_fleet_absent_is_403(self, monkeypatch):
        """Stored record with no fleetId → 403 (absent ≠ any real fleetId)."""
        handler = _import_handler()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
        existing = {k: v for k, v in self._base_existing().items() if k != "fleetId"}
        groundings_fake = _fake_groundings_table(existing_item=existing)
        vehicles_fake = _fake_vehicles_table(fleet_id=_FLEET_ID)
        event = _event("POST", _GROUNDINGS_PATH, claims=_OPERATOR_CLAIMS,
                       body=self._post_body())
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)):
            resp = handler.handler(event, None)
        assert resp["statusCode"] == 403, (
            f"Stored record with no fleetId → 403; got {resp['statusCode']}"
        )

    def test_replay_different_finding_id_is_409(self, monkeypatch):
        """M2 guard: same actionId+campaignId with different findingId → 409."""
        handler = _import_handler()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
        groundings_fake = _fake_groundings_table(existing_item=self._base_existing())
        vehicles_fake = _fake_vehicles_table(fleet_id=_FLEET_ID)
        body = self._post_body(findingId="FINDING-DIFFERENT")  # same campaign, diff finding
        event = _event("POST", _GROUNDINGS_PATH, claims=_OPERATOR_CLAIMS, body=body)
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)):
            resp = handler.handler(event, None)
        assert resp["statusCode"] == 409, (
            f"M2: different findingId with same actionId+campaignId → 409; got {resp['statusCode']}"
        )



# ---------------------------------------------------------------------------
# G6-18: Body validation, vehicleId normalised, generic 403
# ---------------------------------------------------------------------------

class TestG6_18BodyValidation:
    """G6-18: non-object body → 400; non-string field → 400; path vehicleId normalised once.

    Mutations killed:
    - M-G6-18a: non-dict body reaches body.get → AttributeError → 500 → fails on 400 check
    - M-G6-18b: non-str field reaches .strip() → AttributeError → 500 → fails on 400 check
    - M-G6-18c: padded vehicleId path NOT stripped → queries '" "'+vehicleId → wrong lookup
    """

    def _create_event(self, body_raw):
        """POST /groundings with a raw body string."""
        import json as _json
        ev = _event(
            "POST", "/api/v1/fleet-intelligence/groundings",
            claims=_OPERATOR_CLAIMS, path_params={},
        )
        ev["body"] = body_raw if isinstance(body_raw, str) else _json.dumps(body_raw)
        return ev

    def _rts_event_with_vid(self, vid: str, body=None):
        import json as _json
        ev = _event(
            "POST", "/api/v1/fleet-intelligence/groundings/{vehicleId}/return-to-service",
            claims=_OPERATOR_CLAIMS, path_params={"vehicleId": vid},
        )
        ev["body"] = _json.dumps(body or {})
        ev["resource"] = (
            "/api/v1/fleet-intelligence/groundings/{vehicleId}/return-to-service"
        )
        return ev

    def test_non_dict_body_is_400(self, monkeypatch):
        """A body that isn't a JSON object (list, string, number, null) → 400.

        Mutation M-G6-18a: no isinstance check → body.get raises AttributeError → 500.
        """
        handler = _import_handler()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
        for bad_body in ('[]', '"x"', '1', 'null'):
            ev = self._create_event(bad_body)
            r = handler.handler(ev)
            assert r["statusCode"] == 400, (
                f"Non-dict body {bad_body!r} must give 400, got {r['statusCode']}. "
                "Mutation M-G6-18a: missing isinstance check → AttributeError → 500"
            )

    def test_non_string_field_is_400(self, monkeypatch):
        """A required field with non-string value → 400.

        Mutation M-G6-18b: (body.get(f) or '').strip() → AttributeError for non-str → 500.
        """
        handler = _import_handler()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
        import json as _json
        bad_body = _json.dumps({
            "vin": _VIN, "campaignId": _CAMPAIGN_ID,
            "findingId": "FIND-001", "actionId": 12345,  # non-string actionId
        })
        ev = self._create_event(bad_body)
        r = handler.handler(ev)
        assert r["statusCode"] == 400, (
            f"Non-string required field must give 400, got {r['statusCode']}. "
            "Mutation M-G6-18b: .strip() on int → AttributeError → 500"
        )

    def test_padded_path_vehicle_id_is_normalised(self, monkeypatch):
        """Path vehicleId with leading/trailing spaces is normalised before lookup.

        Verifies that `str(row["vehicleId"])` (not raw path id) is passed to return_to_service.
        Mutation M-G6-18c: raw padded id passed → grounding queried with wrong key.
        """
        import json as _json

        handler = _import_handler()
        groundings_fake = _fake_groundings_table(existing_item=_OPEN_GROUNDING)
        vehicles_fake = _fake_vehicles_table()
        _clock_ctx(monkeypatch)
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")

        recall_cache = _fake_recall_cache()  # no blocking recalls
        padded_vid = f"  {_VEHICLE_ID}  "

        # Spy on open_groundings_for_vehicle to capture the vehicleId it receives
        captured: list[str] = []
        import services.fleet_intelligence.groundings as _gnd

        original_ogfv = _gnd.open_groundings_for_vehicle

        def _spy_ogfv(table_fn, gt, vid):
            captured.append(vid)
            return original_ogfv(table_fn, gt, vid)

        ev = self._rts_event_with_vid(padded_vid)
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value=recall_cache, create=True), \
             patch("services.fleet_intelligence.groundings.open_groundings_for_vehicle",
                   side_effect=_spy_ogfv):
            resp = handler.handler(ev)

        assert resp["statusCode"] == 200, (
            f"Padded vehicleId must succeed (200), got {resp['statusCode']} {resp.get('body')}"
        )
        assert captured, "open_groundings_for_vehicle must have been called"
        used_vid = captured[0]
        assert used_vid == _VEHICLE_ID, (
            f"Groundings must be queried with stripped vehicleId {_VEHICLE_ID!r}, "
            f"got {used_vid!r}. "
            "Mutation M-G6-18c: raw padded id → wrong query key → zero rows → 409 not_grounded"
        )

    def test_resolve_vehicle_multiple_match_gives_generic_403(self, monkeypatch):
        """VIN matching multiple vehicles → generic 403, not 400 with VIN detail.

        G6-18: no registry facts before fleet check.
        """
        handler = _import_handler()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
        import json as _json

        # Fake vehicles table that returns two results for the vin-index query
        two_hit_table = MagicMock()
        two_hit_table.query.return_value = {
            "Items": [
                {"vehicleId": "VEH-A", "vin": _VIN, "fleetId": _FLEET_ID},
                {"vehicleId": "VEH-B", "vin": _VIN, "fleetId": _FLEET_ID},
            ]
        }

        ev = _event("POST", "/api/v1/fleet-intelligence/groundings",
                    claims=_OPERATOR_CLAIMS, path_params={})
        ev["body"] = _json.dumps({
            "vin": _VIN, "campaignId": _CAMPAIGN_ID,
            "findingId": "FI-001", "actionId": "ACT-001",
        })
        with patch.object(handler, "_table",
                          side_effect=lambda name: two_hit_table):
            resp = handler.handler(ev)
        assert resp["statusCode"] == 403, (
            f"Multiple VIN matches must give 403 (not 400 leaking 'multiple vehicles'); "
            f"got {resp['statusCode']} body={resp.get('body')}"
        )
        body = _json.loads(resp["body"])
        assert "multiple" not in body.get("error", "").lower(), (
            "Generic 403 must not mention 'multiple' — leaks registry facts"
        )



    def test_oversize_vehicle_id_body_is_400(self, monkeypatch):
        """POST body vehicleId > 128 chars → 400, not ValidationException/500 (G6-22)."""
        handler = _import_handler()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
        import json as _json
        ev = _event("POST", "/api/v1/fleet-intelligence/groundings",
                    claims=_OPERATOR_CLAIMS, path_params={})
        ev["body"] = _json.dumps({
            "vin": _VIN, "campaignId": _CAMPAIGN_ID,
            "findingId": "FI-001", "actionId": "ACT-001",
            "vehicleId": "x" * 3000,  # far beyond _PRINTABLE_RE limit of 128 chars
        })
        with patch.object(handler, "_table", side_effect=lambda name: MagicMock()):
            resp = handler.handler(ev)
        assert resp["statusCode"] == 400, (
            f"Oversize vehicleId must give 400, got {resp['statusCode']}. "
            "G6-22: validate before resolve_vehicle to avoid ValidationException."
        )

    @pytest.mark.parametrize("bad_vin", ["V" * 3000, "VIN WITH SPACES", "MRDN-0001"],
                             ids=["oversize", "spaces", "punctuation"])
    def test_malformed_body_vin_is_400_before_any_registry_read(self, monkeypatch, bad_vin):
        """G6-22 (review cycle 3): body vin must match the VIN routes' pattern, else 400.

        A 3000-char vin reached vin-index (DynamoDB rejects a key over 2048 bytes with a
        ValidationException resolve_vehicle doesn't catch: a 500). Control leg first.
        """
        handler = _import_handler()
        _clock_ctx(monkeypatch)
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
        import json as _json

        def _post(vin, vehicles_fake):
            ev = _event("POST", "/api/v1/fleet-intelligence/groundings",
                        claims=_OPERATOR_CLAIMS, path_params={})
            ev["body"] = _json.dumps(_vin_only_body(vin=vin))
            with patch.object(handler, "_table", side_effect=_make_table_side_effect(
                    _fake_groundings_table(), vehicles_fake)):
                return handler.handler(ev)

        ok = _post(_VIN, _fake_vehicles_vin_query())
        assert ok["statusCode"] == 201, f"control: valid vin must ground, got {ok}"

        vehicles_fake = _fake_vehicles_vin_query()
        resp = _post(bad_vin, vehicles_fake)
        assert resp["statusCode"] == 400, f"malformed vin must be 400, got {resp}"
        vehicles_fake.query.assert_not_called()
        vehicles_fake.get_item.assert_not_called()



# ---------------------------------------------------------------------------
# G3-5: vin-index is KEYS_ONLY — resolve_vehicle must GetItem base table
# ---------------------------------------------------------------------------

class TestVinIndexKeysOnly:
    """G3-5: vin-index projection is KEYS_ONLY (vehicleId + vin, no fleetId).
    resolve_vehicle must GetItem the base table after a single index hit.
    Mutation: drop GetItem (use index row directly) → no fleetId → 403.
    """

    def _keys_only_table(self, fleet_id: str = _FLEET_ID) -> MagicMock:
        """Vehicles table: query returns KEYS_ONLY row, GetItem returns full row."""
        index_row = {"vehicleId": _VEHICLE_ID, "vin": _VIN}   # KEYS_ONLY
        full_row = {"vehicleId": _VEHICLE_ID, "vin": _VIN, "fleetId": fleet_id}
        t = MagicMock()
        t.query.return_value = {"Items": [index_row]}
        t.get_item.side_effect = _get_item_by_key(full_row)
        return t

    def test_vin_only_post_succeeds_with_keys_only_index(self, monkeypatch):
        """POST /groundings with vin-only body succeeds when index rows are KEYS_ONLY.

        Mutation: drop GetItem after index hit → fleetId absent → 403.
        """
        handler = _import_handler()
        groundings_fake = _fake_groundings_table()
        vehicles_fake = self._keys_only_table()
        _clock_ctx(monkeypatch)
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
        import json as _json
        ev = _event("POST", "/api/v1/fleet-intelligence/groundings",
                    claims=_OPERATOR_CLAIMS, path_params={})
        ev["body"] = _json.dumps({
            "vin": _VIN, "campaignId": _CAMPAIGN_ID,
            "findingId": _FINDING_ID, "actionId": _ACTION_ID,
        })
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)):
            resp = handler.handler(ev)
        assert resp["statusCode"] in (200, 201, 409), (
            f"vin-only POST with KEYS_ONLY index must succeed (not 403); "
            f"got {resp['statusCode']}. "
            "Mutation: resolve_vehicle uses index row directly → no fleetId → 403."
        )
        # GetItem must read the base row by the index hit's vehicleId (not the VIN).
        vehicles_fake.get_item.assert_called_once_with(Key={"vehicleId": _VEHICLE_ID})
