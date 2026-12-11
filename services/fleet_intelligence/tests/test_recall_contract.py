"""Contract file byte-pinning test for recallApiContract.json (G6-10, part F).

Run with REGENERATE_RECALL_CONTRACT=1 to (re)write the file from the real handler.
Without that env var, the test asserts the handler's output is byte-equal to the
committed file — the same pattern as test_cost_source.py's costApiContract.json test.

Killers pinned:
 - confirmed and population never summed in any campaign field
 - safety_text byte-equal to catalog (no strip/normalise)
 - grounded field present on fleet campaigns and absent when no groundings
 - warranty claims have paid_amount_usd=null when status != 'Paid'
 - 503 body contains available=false (G6-4 additive)
"""
from __future__ import annotations

import datetime
import json
import os
import pathlib
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Fixed contract inputs — must never be changed without regenerating the file
# ---------------------------------------------------------------------------

_CONTRACT_FLEET_ID = "flt-contract"
_CONTRACT_VIN = "MRDAZ2024CGA00001"
_CONTRACT_VID = "VEH-CONTRACT-R1"
_CONTRACT_CAMPAIGN = "MRD-2026-004"
_CONTRACT_COMPUTED_AT = "2026-10-10T10:00:00+00:00"
_CONTRACT_TODAY = datetime.date(2026, 10, 10)
# Exactly 2 h before a fixed "now" — see recall_source.RECALL_MAX_AGE_SECONDS (26 h).
_CONTRACT_NOW = datetime.datetime(2026, 10, 10, 12, 0, 0, tzinfo=datetime.timezone.utc)
_SAFETY_TEXT = (
    "Do not drive.\n\nThe component may fail without warning.\n\nDealer fix available."
)

_CONTRACT_PATH = (
    pathlib.Path(__file__).parents[3]
    / "modules" / "cms_ui" / "source" / "frontend" / "src"
    / "components" / "recall-warranty" / "recallApiContract.json"
)


def _recall_slice() -> dict:
    return {
        "computed_at": _CONTRACT_COMPUTED_AT,
        "managed_as_of": "2026-10-09",
        "campaigns": [{
            "campaign_id": _CONTRACT_CAMPAIGN,
            "recall_class": "safety",
            "do_not_drive": True,
            "park_outside": False,
            "safety_text": _SAFETY_TEXT,
            "component": "High-voltage battery module",
            "catalog_version": "3",
            "remedy_available_from": "2026-09-01",
            "received_date": "2026-08-15",
        }],
        "fleet_summary": [{
            "fleet_id": _CONTRACT_FLEET_ID,
            "campaign_id": _CONTRACT_CAMPAIGN,
            "confirmed": 3,
            "population": 7,
            "remedied": 1,
            "completion_pct": 9.09,  # ADP: 100 * remedied / (confirmed + population + remedied)
        }],
        "vehicle_status": [{
            "campaign_id": _CONTRACT_CAMPAIGN,
            "vin": _CONTRACT_VIN,
            "vehicle_id": _CONTRACT_VID,
            "fleet_id": _CONTRACT_FLEET_ID,
            "match_basis": "CONFIRMED",
            "confirming_code": "P0AB6",
            "confirming_seen_on": "2026-09-20",
            "confirming_source": "service_records",
            "remedied": False,
            "remedy_ref": None,
            "remedied_on": None,
        }, {
            "campaign_id": _CONTRACT_CAMPAIGN,
            "vin": "MRDAZ2024CGA00002",
            "vehicle_id": "VEH-CONTRACT-R2",
            "fleet_id": _CONTRACT_FLEET_ID,
            "match_basis": "POPULATION",
            "confirming_code": None,
            "confirming_seen_on": None,
            "confirming_source": None,
            "remedied": False,
            "remedy_ref": None,
            "remedied_on": None,
        }],
        # 00001 has an open recall; 00002 is the grounded vehicle (same open recall);
        # 00003 is in the cohort with no recall rows ("no open recalls"); 00004 is
        # outside the cohort (not_in_cohort).
        "cohort": [
            {"vin": _CONTRACT_VIN, "fleet_id": _CONTRACT_FLEET_ID, "vehicle_id": _CONTRACT_VID},
            {"vin": "MRDAZ2024CGA00002", "fleet_id": _CONTRACT_FLEET_ID, "vehicle_id": "VEH-CONTRACT-R2"},
            {"vin": "MRDAZ2024CGA00003", "fleet_id": _CONTRACT_FLEET_ID, "vehicle_id": "VEH-CONTRACT-R3"},
        ],
    }


# Claims and candidates come from Athena-shaped rows (every value a string or None, the
# DMS lake's column names) through recall_source's own parsers, then the refresh's
# vehicle_id fill, so the contract carries exactly the shape the deployed refresh writes.
# Hand-written rows here once carried `candidate_id` and `estimated_amount_usd`, which no
# parser writes, and the Warranty tab crashed on the first real candidate (CMS issue
# 2026-10-14-warranty-tab-candidates-crash).
_ATHENA_CLAIM_ROWS = [
    {"claim_id": "CLM-CONTRACT-001", "ro_id": "RO-CONTRACT-001", "line_no": "1",
     "vehicle_vin": _CONTRACT_VIN, "dealer_id": "dealer-contract", "labor_op": "EV-MOTOR-REPLACE",
     "fault_code": "P1A0F", "status": "Paid", "verdict_status": "approved",
     "verdict_reason": "valid claim — part within coverage window",
     "claimed_amount_usd": "850.00", "paid_amount_usd": "750.00", "paid_at": "2026-01-22",
     "terms_version": "1.0.0"},
    {"claim_id": "CLM-CONTRACT-002", "ro_id": "RO-CONTRACT-002", "line_no": "1",
     "vehicle_vin": _CONTRACT_VIN, "dealer_id": "dealer-contract", "labor_op": "EV-BATTERY-DIAG",
     "fault_code": "P9A7F", "status": "Pending", "verdict_status": "requires_review",
     "verdict_reason": "additional documentation requested",
     "claimed_amount_usd": "320.00", "paid_amount_usd": "0.00", "paid_at": None,
     "terms_version": "1.0.0"},
]
_ATHENA_CANDIDATE_ROWS = [
    {"ro_id": "RO-CONTRACT-003", "line_no": "1", "vehicle_vin": _CONTRACT_VIN,
     "dealer_id": "dealer-contract", "labor_op": "EV-BATTERY-REPLACE", "fault_code": "P1E00",
     "coverage_group": "hv_battery", "in_service_date": "2024-03-15", "odometer_km": "80000",
     "repair_date": "2026-09-25", "verdict_status": "approved",
     "verdict_reason": "part eligible for reimbursement", "matched_rule_id": "RULE-TERM-HV_BATTERY",
     "claimed": "false"},
]


def _warranty_slice() -> dict:
    import services.fleet_intelligence.recall_source as rs
    from services.fleet_intelligence import index as _idx

    vin_map = {_CONTRACT_VIN: (_CONTRACT_VID, _CONTRACT_FLEET_ID)}
    rows = {"claims": [rs._parse_claim(r) for r in _ATHENA_CLAIM_ROWS],
            "candidates": [rs._parse_candidate(r) for r in _ATHENA_CANDIDATE_ROWS]}
    _idx._fill_vehicle_ids(rows, vin_map)
    return {
        "computed_at": _CONTRACT_COMPUTED_AT,
        "claims": rows["claims"],
        "candidates": rows["candidates"],
        "coverage": [{
            "vin": _CONTRACT_VIN,
            "fleet_id": _CONTRACT_FLEET_ID,
            "coverage_group": "basic",
            "in_service_date": "2024-03-15",
            "managed_as_of": "2026-10-09",
            "not_in_service": False,
            "miles_to_date": 2000,
            "ends_on": "2028-03-15",
            "miles_limit": 50000,
            "miles_left": 48000,
            "daily_avg_miles_30d": 31.5,
            "expires_within_30d": True,
        }],
        # 00001 has an open recall; 00002 is the grounded vehicle (same open recall);
        # 00003 is in the cohort with no recall rows ("no open recalls"); 00004 is
        # outside the cohort (not_in_cohort).
        "cohort": [
            {"vin": _CONTRACT_VIN, "fleet_id": _CONTRACT_FLEET_ID, "vehicle_id": _CONTRACT_VID},
            {"vin": "MRDAZ2024CGA00002", "fleet_id": _CONTRACT_FLEET_ID, "vehicle_id": "VEH-CONTRACT-R2"},
            {"vin": "MRDAZ2024CGA00003", "fleet_id": _CONTRACT_FLEET_ID, "vehicle_id": "VEH-CONTRACT-R3"},
        ],
    }


def _build_contract() -> dict:
    """Build all contract entries from fixed slices using the real handler functions.

    G6-15: all entries generated from the handler — no hand-written entries.
    Covers all six GETs (incl. three vehicle-recalls cases), both POSTs' 2xx,
    each 409 reason, and one 503.
    """
    import services.fleet_intelligence.recall_source as rs
    from services.fleet_intelligence import index as _idx, lifecycle_cache
    from services.fleet_intelligence import groundings as _gnd

    rc = _recall_slice()
    wc = _warranty_slice()

    # --- VIN-GROUNDED: same VIN, one open grounding row ---
    _GROUNDED_AT = "2026-10-09T10:00:00+00:00"
    _OPEN_GROUNDING_ROW = {
        "vehicleId": _CONTRACT_VID, "vin": _CONTRACT_VIN,
        "actionId": "ACT-CONTRACT-001", "campaignId": _CONTRACT_CAMPAIGN,
        "findingId": "FIND-CONTRACT-001", "groundedAt": _GROUNDED_AT,
        "openFleetId": _CONTRACT_FLEET_ID,
    }

    # --- VIN-NO-RECALLS: same VIN but empty vehicle_status (no open recalls) ---
    rc_no_recalls = {**rc,
                     "vehicle_status": [],  # no status rows → campaigns list empty
                     "campaigns": [{**rc["campaigns"][0], "do_not_drive": False}]}

    # --- not_in_cohort: a VIN not in the cohort ---
    _NC_VIN = "MRDAZ2024CGA00004"
    rc_nic = {**rc, "cohort": []}  # empty cohort → not_in_cohort for any VIN

    # Define grounded/no-recalls VINs early so _recall_slice_se can reference them.
    _GROUNDED_VIN_KEY = "MRDAZ2024CGA00002"
    _NR_VIN_KEY = "MRDAZ2024CGA00003"

    def _recall_slice_se(kind, *, fleet_id=None, vin=None, s3_client=None):
        if kind == lifecycle_cache.KIND_WARRANTY:
            return wc
        # For VIN-NOT-IN-COHORT, return a slice with empty cohort
        if vin == _NC_VIN:
            return rc_nic
        # For grounded/no-recalls VINs, use variant slices
        if vin == _GROUNDED_VIN_KEY:
            return rc  # normal recall slice (with vehicle_status)
        if vin == _NR_VIN_KEY:
            return rc_no_recalls
        return rc

    def _veh_table(fleet_id=_CONTRACT_FLEET_ID, vid=_CONTRACT_VID, vin=_CONTRACT_VIN):
        row = {"vehicleId": vid, "vin": vin, "fleetId": fleet_id}
        from services.fleet_intelligence.tests.test_groundings import _get_item_by_key
        t = MagicMock()
        t.get_item.side_effect = _get_item_by_key(row)
        t.query.return_value = {"Items": [{"vehicleId": vid, "vin": vin}]}  # KEYS_ONLY
        return t

    def _gnd_table_empty():
        t = MagicMock(); t.query.return_value = {"Items": []}; return t

    def _gnd_table_open():
        t = MagicMock(); t.query.return_value = {"Items": [_OPEN_GROUNDING_ROW]}; return t

    platform_admin = {"sub": "sub-contract", "cognito:groups": "platform-admin"}

    # --- Six GET routes (fleet recalls, campaign vehicles, VIN recalls×3, VIN coverage,
    #     warranty summary, warranty claims) ---
    with patch.object(rs, "_utcnow", lambda: _CONTRACT_NOW), \
         patch.object(_idx, "_recall_slice", side_effect=_recall_slice_se), \
         patch.object(_idx, "_table", side_effect=lambda name: (
             _gnd_table_empty() if (not str(name).lower() or "grounding" in str(name).lower()) else _veh_table()
         )), \
         patch("services.fleet_intelligence.groundings.open_groundings_for_fleet",
               return_value=[]), \
         patch("services.fleet_intelligence.groundings.open_groundings_for_vehicle",
               return_value=[]):
        os.environ["VEHICLES_TABLE_NAME"] = "cms-test-vehicles"
        os.environ["GROUNDINGS_TABLE_NAME"] = "cms-test-groundings"
        try:
            recalls = _idx._handle_recalls_get({"fleetId": _CONTRACT_FLEET_ID})
            camp_veh = _idx._handle_campaign_vehicles_get(
                _CONTRACT_CAMPAIGN, {"fleetId": _CONTRACT_FLEET_ID}
            )
            vin_recalls = _idx._handle_vehicle_recalls_get(
                _CONTRACT_VIN, {"fleetId": _CONTRACT_FLEET_ID}, platform_admin
            )
            vin_coverage = _idx._handle_vehicle_coverage_get(
                _CONTRACT_VIN, {"fleetId": _CONTRACT_FLEET_ID}, platform_admin
            )
            with patch("services.fleet_intelligence.index._date") as mock_date:
                mock_date.today.return_value = _CONTRACT_TODAY
                warranty_summary = _idx._handle_warranty_summary_get(
                    {"fleetId": _CONTRACT_FLEET_ID}
                )
            warranty_claims = _idx._handle_warranty_claims_get(
                {"fleetId": _CONTRACT_FLEET_ID}
            )
        finally:
            os.environ.pop("VEHICLES_TABLE_NAME", None)
            os.environ.pop("GROUNDINGS_TABLE_NAME", None)

    # --- VIN-GROUNDED: recalls for a grounded VIN ---
    _GROUNDED_VIN = "MRDAZ2024CGA00002"
    _GROUNDED_VID = "VEH-CONTRACT-GROUNDED"
    _GROUNDED_ROW_FOR_VIN = {**_OPEN_GROUNDING_ROW, "vin": _GROUNDED_VIN, "vehicleId": _GROUNDED_VID}
    with patch.object(rs, "_utcnow", lambda: _CONTRACT_NOW), \
         patch.object(_idx, "_recall_slice", side_effect=_recall_slice_se), \
         patch.object(_idx, "_table", side_effect=lambda name: (
             _gnd_table_empty() if (not str(name).lower() or "grounding" in str(name).lower())
             else _veh_table(vid=_GROUNDED_VID, vin=_GROUNDED_VIN)
         )), \
         patch("services.fleet_intelligence.groundings.open_groundings_for_vehicle",
               return_value=[_GROUNDED_ROW_FOR_VIN]):
        os.environ["VEHICLES_TABLE_NAME"] = "cms-test-vehicles"
        os.environ["GROUNDINGS_TABLE_NAME"] = "cms-test-groundings"
        try:
            vin_recalls_grounded = _idx._handle_vehicle_recalls_get(
                _GROUNDED_VIN, {"fleetId": _CONTRACT_FLEET_ID}, platform_admin
            )
        finally:
            os.environ.pop("VEHICLES_TABLE_NAME", None)
            os.environ.pop("GROUNDINGS_TABLE_NAME", None)

    # --- VIN-NO-RECALLS: recalls for a VIN with no open recalls ---
    _NR_VIN = "MRDAZ2024CGA00003"
    _NR_VID = "VEH-CONTRACT-NO-RECALLS"
    with patch.object(rs, "_utcnow", lambda: _CONTRACT_NOW), \
         patch.object(_idx, "_recall_slice", side_effect=_recall_slice_se), \
         patch.object(_idx, "_table", side_effect=lambda name: (
             _gnd_table_empty() if (not str(name).lower() or "grounding" in str(name).lower())
             else _veh_table(vid=_NR_VID, vin=_NR_VIN)
         )), \
         patch("services.fleet_intelligence.groundings.open_groundings_for_vehicle",
               return_value=[]):
        os.environ["VEHICLES_TABLE_NAME"] = "cms-test-vehicles"
        os.environ["GROUNDINGS_TABLE_NAME"] = "cms-test-groundings"
        try:
            vin_recalls_no_recalls = _idx._handle_vehicle_recalls_get(
                _NR_VIN, {}, platform_admin
            )
        finally:
            os.environ.pop("VEHICLES_TABLE_NAME", None)
            os.environ.pop("GROUNDINGS_TABLE_NAME", None)

    # --- VIN-NOT-IN-COHORT: not_in_cohort response (G6-16: grounding present) ---
    _NC_VID = "VEH-CONTRACT-NIC"
    with patch.object(rs, "_utcnow", lambda: _CONTRACT_NOW), \
         patch.object(_idx, "_recall_slice", side_effect=_recall_slice_se), \
         patch.object(_idx, "_table", side_effect=lambda name: (
             _gnd_table_empty() if (not str(name).lower() or "grounding" in str(name).lower())
             else _veh_table(vid=_NC_VID, vin=_NC_VIN)
         )), \
         patch("services.fleet_intelligence.groundings.open_groundings_for_vehicle",
               return_value=[]):
        os.environ["VEHICLES_TABLE_NAME"] = "cms-test-vehicles"
        os.environ["GROUNDINGS_TABLE_NAME"] = "cms-test-groundings"
        try:
            vin_recalls_nic = _idx._handle_vehicle_recalls_get(
                _NC_VIN, {}, platform_admin
            )
        finally:
            os.environ.pop("VEHICLES_TABLE_NAME", None)
            os.environ.pop("GROUNDINGS_TABLE_NAME", None)

    # --- Grounded vehicle whose recall data is out of reach (G6-16, G6-23): the banner
    # must survive. 00005 is outside the cohort; 00006's recall slice is stale (503).
    def _open_row(vid, vin, suffix):
        return {"vehicleId": vid, "vin": vin, "actionId": f"ACT-CONTRACT-{suffix}",
                "campaignId": _CONTRACT_CAMPAIGN, "findingId": f"FIND-CONTRACT-{suffix}",
                "groundedAt": "2026-10-09T10:00:00+00:00", "openFleetId": _CONTRACT_FLEET_ID,
                "fleetId": _CONTRACT_FLEET_ID}

    def _grounded_case(vin, vid, suffix, slice_side_effect):
        row = _open_row(vid, vin, suffix)
        with patch.object(rs, "_utcnow", lambda: _CONTRACT_NOW), \
             patch.object(_idx, "_recall_slice", side_effect=slice_side_effect), \
             patch.object(_idx, "_table", side_effect=lambda name: (
                 _gnd_table_empty() if (not str(name).lower() or "grounding" in str(name).lower())
                 else _veh_table(vid=vid, vin=vin)
             )), \
             patch("services.fleet_intelligence.groundings.open_groundings_for_vehicle",
                   return_value=[row]):
            os.environ["VEHICLES_TABLE_NAME"] = "cms-test-vehicles"
            os.environ["GROUNDINGS_TABLE_NAME"] = "cms-test-groundings"
            try:
                return _idx._handle_vehicle_recalls_get(vin, {}, platform_admin)
            finally:
                os.environ.pop("VEHICLES_TABLE_NAME", None)
                os.environ.pop("GROUNDINGS_TABLE_NAME", None)

    vin_recalls_nic_grounded = _grounded_case(
        "MRDAZ2024CGA00005", "VEH-CONTRACT-R5", "NC-001",
        lambda kind, **kw: rc_nic)
    vin_recalls_503_grounded = _grounded_case(
        "MRDAZ2024CGA00006", "VEH-CONTRACT-R6", "503-001",
        lifecycle_cache.ViewUnavailable("stale", "2026-10-08T10:00:00+00:00"))

    # --- 503 from ViewUnavailable (G6-4) ---
    stale_exc = lifecycle_cache.ViewUnavailable("stale", "2026-10-08T10:00:00+00:00")
    with patch.object(_idx, "_recall_slice", side_effect=stale_exc):
        unavailable_503_resp = _idx.handler(
            {"httpMethod": "GET",
             "resource": "/api/v1/fleet-intelligence/recalls",
             "path": "/api/v1/fleet-intelligence/recalls",
             "pathParameters": {},
             "queryStringParameters": {"fleetId": _CONTRACT_FLEET_ID},
             "body": None,
             "requestContext": {"authorizer": {"claims": platform_admin}}},
        )

    # --- POST /groundings 201 ---
    _FINDING_ID = "FIND-CONTRACT-POST-001"
    _ACTION_ID = "ACT-CONTRACT-POST-001"
    _GROUNDED_AT_POST = "2026-10-10T12:00:00+00:00"
    _POST_BODY = json.dumps({
        "vin": _CONTRACT_VIN, "campaignId": _CONTRACT_CAMPAIGN,
        "findingId": _FINDING_ID, "actionId": _ACTION_ID,
    })
    with patch.object(_idx, "_table", side_effect=lambda name: (
        _gnd_table_empty() if (not str(name).lower() or "grounding" in str(name).lower())
        else _veh_table()
    )), patch.object(_gnd, "_utcnow", lambda: _GROUNDED_AT_POST):
        os.environ["VEHICLES_TABLE_NAME"] = "cms-test-vehicles"
        os.environ["GROUNDINGS_TABLE_NAME"] = "cms-test-groundings"
        try:
            create_201_resp = _idx.handler(
                {"httpMethod": "POST",
                 "resource": "/api/v1/fleet-intelligence/groundings",
                 "path": "/api/v1/fleet-intelligence/groundings",
                 "pathParameters": {},
                 "queryStringParameters": {},
                 "body": _POST_BODY,
                 "requestContext": {"authorizer": {"claims": platform_admin}}},
            )
        finally:
            os.environ.pop("VEHICLES_TABLE_NAME", None)
            os.environ.pop("GROUNDINGS_TABLE_NAME", None)

    # --- POST /return-to-service: 200 success ---
    _recall_cache_for_rts = {**rc, "vehicle_status": []}  # no blocking recalls
    _RETURNED_AT = "2026-10-10T12:00:00+00:00"
    with patch.object(_idx, "_table", side_effect=lambda name: (
        _gnd_table_open() if (not str(name).lower() or "grounding" in str(name).lower())
        else _veh_table()
    )), patch.object(_idx, "_load_recall_cache", return_value=_recall_cache_for_rts), \
       patch.object(_idx, "_utcnow", lambda: _CONTRACT_NOW), \
       patch.object(rs, "_utcnow", lambda: _CONTRACT_NOW):
        os.environ["VEHICLES_TABLE_NAME"] = "cms-test-vehicles"
        os.environ["GROUNDINGS_TABLE_NAME"] = "cms-test-groundings"
        try:
            rts_200_resp = _idx.handler(
                {"httpMethod": "POST",
                 "resource": "/api/v1/fleet-intelligence/groundings/{vehicleId}/return-to-service",
                 "path": f"/api/v1/fleet-intelligence/groundings/{_CONTRACT_VID}/return-to-service",
                 "pathParameters": {"vehicleId": _CONTRACT_VID},
                 "queryStringParameters": {},
                 "body": "{}",
                 "requestContext": {"authorizer": {"claims": platform_admin}}},
            )
        finally:
            os.environ.pop("VEHICLES_TABLE_NAME", None)
            os.environ.pop("GROUNDINGS_TABLE_NAME", None)

    # --- POST /return-to-service: 409 not_grounded ---
    with patch.object(_idx, "_table", side_effect=lambda name: (
        _gnd_table_empty() if (not str(name).lower() or "grounding" in str(name).lower())
        else _veh_table()
    )):
        os.environ["VEHICLES_TABLE_NAME"] = "cms-test-vehicles"
        os.environ["GROUNDINGS_TABLE_NAME"] = "cms-test-groundings"
        try:
            rts_409_not_grounded_resp = _idx.handler(
                {"httpMethod": "POST",
                 "resource": "/api/v1/fleet-intelligence/groundings/{vehicleId}/return-to-service",
                 "path": f"/api/v1/fleet-intelligence/groundings/{_CONTRACT_VID}/return-to-service",
                 "pathParameters": {"vehicleId": _CONTRACT_VID},
                 "queryStringParameters": {},
                 "body": "{}",
                 "requestContext": {"authorizer": {"claims": platform_admin}}},
            )
        finally:
            os.environ.pop("VEHICLES_TABLE_NAME", None)
            os.environ.pop("GROUNDINGS_TABLE_NAME", None)

    # --- POST /return-to-service: 409 recall_status_unavailable ---
    with patch.object(_idx, "_table", side_effect=lambda name: (
        _gnd_table_open() if (not str(name).lower() or "grounding" in str(name).lower())
        else _veh_table()
    )), patch.object(_idx, "_load_recall_cache", return_value=None):
        os.environ["VEHICLES_TABLE_NAME"] = "cms-test-vehicles"
        os.environ["GROUNDINGS_TABLE_NAME"] = "cms-test-groundings"
        try:
            rts_409_unavailable_resp = _idx.handler(
                {"httpMethod": "POST",
                 "resource": "/api/v1/fleet-intelligence/groundings/{vehicleId}/return-to-service",
                 "path": f"/api/v1/fleet-intelligence/groundings/{_CONTRACT_VID}/return-to-service",
                 "pathParameters": {"vehicleId": _CONTRACT_VID},
                 "queryStringParameters": {},
                 "body": "{}",
                 "requestContext": {"authorizer": {"claims": platform_admin}}},
            )
        finally:
            os.environ.pop("VEHICLES_TABLE_NAME", None)
            os.environ.pop("GROUNDINGS_TABLE_NAME", None)

    # --- POST /return-to-service: 409 open_safety_recall ---
    _recall_cache_blocking = rc  # has do_not_drive campaign + vehicle_status
    with patch.object(rs, "_utcnow", lambda: _CONTRACT_NOW), \
         patch.object(_idx, "_table", side_effect=lambda name: (
             _gnd_table_open() if (not str(name).lower() or "grounding" in str(name).lower())
             else _veh_table()
         )), patch.object(_idx, "_load_recall_cache", return_value=_recall_cache_blocking):
        os.environ["VEHICLES_TABLE_NAME"] = "cms-test-vehicles"
        os.environ["GROUNDINGS_TABLE_NAME"] = "cms-test-groundings"
        try:
            rts_409_safety_resp = _idx.handler(
                {"httpMethod": "POST",
                 "resource": "/api/v1/fleet-intelligence/groundings/{vehicleId}/return-to-service",
                 "path": f"/api/v1/fleet-intelligence/groundings/{_CONTRACT_VID}/return-to-service",
                 "pathParameters": {"vehicleId": _CONTRACT_VID},
                 "queryStringParameters": {},
                 "body": "{}",
                 "requestContext": {"authorizer": {"claims": platform_admin}}},
            )
        finally:
            os.environ.pop("VEHICLES_TABLE_NAME", None)
            os.environ.pop("GROUNDINGS_TABLE_NAME", None)

    def _entry(resp):
        return {"status": resp["statusCode"], "body": json.loads(resp["body"])}

    return {
        "recalls": {_CONTRACT_FLEET_ID: _entry(recalls)},
        "recallCampaignVehicles": {_CONTRACT_CAMPAIGN: _entry(camp_veh)},
        "vehicleRecalls": {
            _CONTRACT_VIN: _entry(vin_recalls),
            _GROUNDED_VIN: _entry(vin_recalls_grounded),
            _NR_VIN: _entry(vin_recalls_no_recalls),
            _NC_VIN: _entry(vin_recalls_nic),
            "MRDAZ2024CGA00005": _entry(vin_recalls_nic_grounded),
            "MRDAZ2024CGA00006": _entry(vin_recalls_503_grounded),
        },
        "vehicleCoverage": {_CONTRACT_VIN: _entry(vin_coverage)},
        "warrantySummary": {_CONTRACT_FLEET_ID: _entry(warranty_summary)},
        "warrantyClaims": {_CONTRACT_FLEET_ID: _entry(warranty_claims)},
        "groundingsCreate201": _entry(create_201_resp),
        "groundingsRts200": _entry(rts_200_resp),
        "groundingsRts409": {
            "not_grounded": _entry(rts_409_not_grounded_resp),
            "recall_status_unavailable": _entry(rts_409_unavailable_resp),
            "open_safety_recall": _entry(rts_409_safety_resp),
        },
        "unavailable503": _entry(unavailable_503_resp),
    }
    # G6-15: no hand-written entries — every key is generated from the handler


def test_recall_api_contract_file_matches_handlers():
    """G6-10: recallApiContract.json is the exact output of the real handlers on fixed inputs.

    Killed mutants:
    - confirmed+population summed in any campaign field → contract body changes → byte diff
    - safety_text truncated/normalised → contract body changes → byte diff
    - grounded not added to campaign → contract body changes → byte diff
    - paid_amount_usd not nulled for non-Paid claims → contract body changes → byte diff
    - available:false missing from 503 body → contract 503 body changes → byte diff
    """
    contract = _build_contract()
    if os.environ.get("REGENERATE_RECALL_CONTRACT") == "1":
        _CONTRACT_PATH.parent.mkdir(parents=True, exist_ok=True)
        _CONTRACT_PATH.write_text(json.dumps(contract, indent=2, ensure_ascii=False) + "\n")
        pytest.skip("recallApiContract.json regenerated — re-run without REGENERATE_RECALL_CONTRACT=1")

    assert _CONTRACT_PATH.exists(), (
        f"recallApiContract.json not found at {_CONTRACT_PATH}.\n"
        "Run with REGENERATE_RECALL_CONTRACT=1 to generate it."
    )
    on_disk = json.loads(_CONTRACT_PATH.read_text())
    assert contract == on_disk, (
        "recallApiContract.json does not match handler output on fixed inputs.\n"
        "Run with REGENERATE_RECALL_CONTRACT=1 to regenerate it."
    )

    # --- Status code assertions ---
    assert contract["recalls"][_CONTRACT_FLEET_ID]["status"] == 200
    assert contract["recallCampaignVehicles"][_CONTRACT_CAMPAIGN]["status"] == 200
    assert contract["vehicleRecalls"][_CONTRACT_VIN]["status"] == 200
    assert contract["vehicleRecalls"]["MRDAZ2024CGA00002"]["status"] == 200
    assert contract["vehicleRecalls"]["MRDAZ2024CGA00003"]["status"] == 200
    # Each vehicle case is the case it is named for (the first regeneration stored
    # three not_in_cohort bodies under these keys and every status check passed).
    r1 = contract["vehicleRecalls"][_CONTRACT_VIN]["body"]
    assert r1.get("available") is True and [c["campaign_id"] for c in r1["campaigns"]] == [_CONTRACT_CAMPAIGN]
    r2 = contract["vehicleRecalls"]["MRDAZ2024CGA00002"]["body"]
    assert r2.get("available") is True and r2["grounding"]["grounded"] is True
    assert [c["match_basis"] for c in r2["campaigns"]] == ["POPULATION"]
    r3 = contract["vehicleRecalls"]["MRDAZ2024CGA00003"]["body"]
    assert r3.get("available") is True and r3["campaigns"] == []
    # not-in-cohort: 200 with available=false and a grounding key
    for key, status in (("MRDAZ2024CGA00005", 200), ("MRDAZ2024CGA00006", 503)):
        entry = contract["vehicleRecalls"][key]
        assert entry["status"] == status, (key, entry["status"])
        assert entry["body"]["available"] is False
        assert entry["body"]["grounding"]["grounded"] is True, key
    nic = contract["vehicleRecalls"]["MRDAZ2024CGA00004"]
    assert nic["status"] == 200, f"not-in-cohort must be 200; got {nic['status']}"
    assert nic["body"].get("available") is False, "not-in-cohort body must have available=false"
    assert "grounding" in nic["body"], "not-in-cohort body must carry grounding key"
    assert contract["vehicleCoverage"][_CONTRACT_VIN]["status"] == 200
    assert contract["warrantySummary"][_CONTRACT_FLEET_ID]["status"] == 200
    assert contract["warrantyClaims"][_CONTRACT_FLEET_ID]["status"] == 200
    assert contract["groundingsCreate201"]["status"] == 201
    assert contract["groundingsRts200"]["status"] == 200, (
        "RTS 200 entry must have status 200; check that rs._utcnow is patched so "
        "blocking_recalls' load_recall_cache age check passes"
    )
    assert "reason" not in contract["groundingsRts200"]["body"], (
        "groundingsRts200.body must not contain 'reason' (would indicate a 409 body)"
    )
    assert contract["groundingsRts409"]["not_grounded"]["status"] == 409
    assert contract["groundingsRts409"]["recall_status_unavailable"]["status"] == 409
    assert contract["groundingsRts409"]["open_safety_recall"]["status"] == 409
    assert contract["unavailable503"]["status"] == 503

    # Spot-checks for killer properties (provide readable failure messages):
    recalls_body = contract["recalls"][_CONTRACT_FLEET_ID]["body"]
    for c in recalls_body.get("campaigns", []):
        confirmed = c.get("confirmed")
        population = c.get("population")
        if isinstance(confirmed, (int, float)) and isinstance(population, (int, float)):
            summed = confirmed + population
            for field, value in c.items():
                if isinstance(value, (int, float)) and value == summed:
                    pytest.fail(
                        f"Contract killer: {field!r}={value} equals confirmed+population; "
                        "G6-5/MH9 requires they are separate"
                    )
        assert c.get("safety_text") == _SAFETY_TEXT, (
            f"safety_text must be byte-equal to catalog; got {c.get('safety_text')!r}"
        )
        assert "grounded" in c, "grounded count must be present on each campaign"

    assert "grounded_vehicles" in recalls_body, (
        "grounded_vehicles must be a top-level field on the /recalls response; "
        "mutation: grounded summed per campaign → sum != distinct → byte diff"
    )
    assert isinstance(recalls_body.get("grounded_vehicles"), int), (
        "grounded_vehicles must be an integer"
    )
    claims = contract["warrantyClaims"][_CONTRACT_FLEET_ID]["body"].get("claims", [])
    for claim in claims:
        if claim.get("status") != "Paid":
            assert claim.get("paid_amount_usd") is None, (
                f"paid_amount_usd must be null for non-Paid claim; got {claim.get('paid_amount_usd')}"
            )

    assert contract["unavailable503"]["body"].get("available") is False, (
        "503 body must contain available=false (G6-4)"
    )



def _select_columns(sql: str) -> set[str]:
    """Column names of the final SELECT list of a recall_source query (aliases not used)."""
    tail = sql[sql.rindex("SELECT ") + len("SELECT "):sql.index(" FROM latest")]
    return {c.strip() for c in tail.split(",")}


def test_warranty_fixture_rows_carry_the_lake_queries_columns():
    """The contract's Athena-shaped input rows have exactly the columns the deployed queries
    select, as strings or None (Athena's result type), so the parsers see what they see live."""
    import services.fleet_intelligence.recall_source as rs

    for rows, sql in ((_ATHENA_CLAIM_ROWS, rs._SQL_WARRANTY_CLAIMS),
                      (_ATHENA_CANDIDATE_ROWS, rs._SQL_WARRANTY_CANDIDATES)):
        assert rows
        for r in rows:
            assert set(r) == _select_columns(sql)
            assert all(v is None or isinstance(v, str) for v in r.values())


def test_warranty_rows_in_contract_have_the_writers_shape():
    """Every claim and candidate in the committed contract carries exactly the fields the
    deployed refresh writes (the recall_source parser's keys plus the refresh's vehicle_id).
    A field only a hand-made fixture has (candidate_id, estimated_amount_usd: issue
    2026-10-14-warranty-tab-candidates-crash) fails here, and so does a writer field the
    contract drops."""
    import services.fleet_intelligence.recall_source as rs

    body = json.loads(_CONTRACT_PATH.read_text())["warrantyClaims"][_CONTRACT_FLEET_ID]["body"]
    want_claim = set(rs._parse_claim(_ATHENA_CLAIM_ROWS[0])) | {"vehicle_id"}
    want_cand = set(rs._parse_candidate(_ATHENA_CANDIDATE_ROWS[0])) | {"vehicle_id"}
    assert body["claims"] and body["candidates"]
    for c in body["claims"]:
        assert set(c) == want_claim, sorted(set(c) ^ want_claim)
    for c in body["candidates"]:
        assert set(c) == want_cand, sorted(set(c) ^ want_cand)



def test_warranty_rows_in_contract_equal_the_parsers_output():
    """Key sets alone admit a hand-written row with the parser's keys but Athena's string values
    (review cycle 1, mutant R3). The committed contract's rows must equal what the parsers and the
    refresh's vehicle_id fill make of the Athena-shaped input, after the route's own rules (a
    non-Paid claim's paid amount is null; only unclaimed approvable candidates)."""
    import services.fleet_intelligence.recall_source as rs
    from services.fleet_intelligence import index as _idx

    rows = {"claims": [rs._parse_claim(r) for r in _ATHENA_CLAIM_ROWS],
            "candidates": [rs._parse_candidate(r) for r in _ATHENA_CANDIDATE_ROWS]}
    _idx._fill_vehicle_ids(rows, {_CONTRACT_VIN: (_CONTRACT_VID, _CONTRACT_FLEET_ID)})
    want_claims = [{**c, "paid_amount_usd": c["paid_amount_usd"] if c["status"] == "Paid" else None}
                   for c in rows["claims"]]
    want_cands = [c for c in rows["candidates"]
                  if not c["claimed"] and c["verdict"] in ("approved", "requires_review")]
    body = json.loads(_CONTRACT_PATH.read_text())["warrantyClaims"][_CONTRACT_FLEET_ID]["body"]
    # Compare serialized forms: Python's == lets 0 == False and 1 == 1.0 through.
    assert json.dumps(body["claims"], sort_keys=True) == json.dumps(want_claims, sort_keys=True)
    assert json.dumps(body["candidates"], sort_keys=True) == json.dumps(want_cands, sort_keys=True)
    assert want_cands, "the fixture must keep at least one candidate the route returns"
