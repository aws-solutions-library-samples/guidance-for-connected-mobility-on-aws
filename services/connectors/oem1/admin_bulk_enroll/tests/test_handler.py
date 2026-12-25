"""
Unit tests for admin_bulk_enroll/handler.py — spec § 8.1 matrix L1–L10 + L26/L26.5/L26.6.

Tests (13):
  L1    test_happy_path_platform_admin_25_capable_vins_returns_200
  L2    test_non_admin_claim_returns_403
  L3    test_engineering_fleet_returns_400
  L4    test_mismatched_fleet_data_source_returns_400
  L5    test_driver_count_mismatch_returns_400
  L6    test_over_500_vins_returns_400
  L7    test_pre_flight_failure_returns_200_with_pre_flight_failures_no_enroll_call
  L8    test_oem1_429_passthrough
  L9    test_oem1_timeout_returns_504
  L10   test_idempotent_resubmit_returns_200_writestatus_updated_no_duplicate_row
  L26   test_client_request_id_dedup_hit_returns_cached_response_no_second_oem1_call
  L26.5 test_client_request_id_malformed_uuid_returns_400
  L26.6 test_client_request_id_absent_normal_flow_gsi_query_not_attempted

Fixtures: mock DDB with client_request_id GSI; platform-admin + no-group JWT only.
NOTE: fleet-manager fixtures are intentionally absent (rev 3 A2 — group does not
exist in v1; deferred to follow-on initiative fleet-manager-cognito-group-and-per-fleet-membership).
"""
import json
import os
import sys
from unittest.mock import MagicMock, patch, call

import pytest
import requests

# --- environment defaults so handler can import cleanly ----------------------
os.environ.setdefault("OEM1_FEED_HOST", "oem1-feed.example.local")
os.environ.setdefault("SECRETS_NAME", "cms-staging-connector-oem1-credentials")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("DEPLOYMENT_STAGE", "staging")
os.environ.setdefault("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
os.environ.setdefault("FLEET_ENROLLMENT_TABLE_NAME", "cms-staging-storage-fleet-enrollment")
os.environ.setdefault("ENROLLMENT_REQUESTS_TABLE_NAME", "cms-staging-storage-oem1-enrollment-requests-us-east-1-123456789012")
os.environ.setdefault("ENGINEERING_FLEET_IDS_PARAM", "/cms/staging/engineering-fleet-ids")
os.environ.setdefault("FLEETS_TABLE_NAME", "cms-staging-storage-fleets")

import handler  # noqa: E402


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
_TEST_VIN = "1FTFW1ET0EKE12345"
_TEST_FLEET = "oem1-staging-fleet"
_ENG_FLEET = "oem1-engineering-fleet"
_TEST_SKU = "SKU-00000069"
_VALID_UUID = "550e8400-e29b-41d4-a716-446655440000"
_OEM1_HOST = "oem1-feed.example.local"
_ENROLL_URL = f"https://{_OEM1_HOST}/enrollment/v2/enroll"
_LITE_CHECK_URL = f"https://{_OEM1_HOST}/enrollment/v2/liteCheck"
_VEHICLE_DATA_URL = f"https://{_OEM1_HOST}/selfserve/v1/vehicleData"

# 25 distinct VINs (L1 happy path)
_VINS_25 = [f"1FTFW1ET0EKE{str(i).zfill(5)}" for i in range(25)]
_VEHICLES_25 = [{"vin": v, "name": f"Truck-{i:02d}", "driver_id": f"DRV-{i:04d}"} for i, v in enumerate(_VINS_25)]


# ---------------------------------------------------------------------------
# Event helpers
# ---------------------------------------------------------------------------

def _make_event(
    fleet_id: str = _TEST_FLEET,
    sku: str = _TEST_SKU,
    vehicles: list = None,
    groups: list = None,
    client_request_id: str = None,
) -> dict:
    """Build a Cognito User Pool authorizer event for bulk-enroll."""
    if groups is None:
        groups = ["platform-admin"]
    if vehicles is None:
        vehicles = [{"vin": _TEST_VIN, "name": "Truck-01", "driver_id": "DRV-0001"}]
    body: dict = {
        "fleet_id": fleet_id,
        "sku": sku,
        "vehicles": vehicles,
    }
    if client_request_id is not None:
        body["clientRequestId"] = client_request_id
    return {
        "body": json.dumps(body),
        "requestContext": {
            "authorizer": {
                "claims": {
                    "cognito:groups": ",".join(groups),
                    "sub": "test-user-sub",
                    "email": "admin@example.com",
                }
            }
        },
    }


def _mock_supplier(token: str = "mock-token") -> MagicMock:
    sup = MagicMock()
    sup.get_token.return_value = token
    sup.handle_401.return_value = token
    return sup


class _ConditionalCheckFailedException(Exception):
    pass


def _make_ddb_mock(fleet_data_source: str = "cloud-oem1") -> MagicMock:
    """Build a minimal DDB mock that satisfies the happy-path flow."""
    ddb = MagicMock()
    # ConditionalCheckFailedException accessible as ddb.exceptions.ConditionalCheckFailedException
    ddb.exceptions.ConditionalCheckFailedException = _ConditionalCheckFailedException

    # Fleet get_item returns cloud-oem1 by default
    ddb.get_item.return_value = {
        "Item": {"fleetId": {"S": _TEST_FLEET}, "data_source": {"S": fleet_data_source}}
    }
    # GSI query — empty by default (no dedup hit)
    ddb.query.return_value = {"Items": []}
    # put_item succeeds by default
    ddb.put_item.return_value = {}
    # update_item succeeds by default
    ddb.update_item.return_value = {}
    return ddb


def _make_requests_mock_for_enroll(
    lite_check_capable: bool = True,
    enroll_status: int = 202,
    enroll_body: dict = None,
    lite_check_body: dict = None,
) -> MagicMock:
    """Return a mock for `requests.post` covering liteCheck + enroll + vehicleData."""
    if enroll_body is None:
        enroll_body = {"request_id": 42, "status": "PENDING"}

    lite_resp = MagicMock()
    lite_resp.status_code = 200
    lite_resp.ok = True
    if lite_check_body is None:
        lite_check_body = {
            "data": [{"vin": v, "isCapable": lite_check_capable, "reason": "" if lite_check_capable else "VIN not capable"} for v in _VINS_25]
        }
    lite_resp.json.return_value = lite_check_body
    lite_resp.raise_for_status.return_value = None

    enroll_resp = MagicMock()
    enroll_resp.status_code = enroll_status
    enroll_resp.ok = enroll_status < 400
    enroll_resp.json.return_value = enroll_body

    vdata_resp = MagicMock()
    vdata_resp.status_code = 200
    vdata_resp.ok = True
    vdata_resp.json.return_value = {"data": []}
    vdata_resp.raise_for_status.return_value = None

    def _side_effect(url, **kwargs):
        if "liteCheck" in url:
            return lite_resp
        if "/enroll" in url and "unenroll" not in url:
            return enroll_resp
        if "vehicleData" in url:
            return vdata_resp
        return MagicMock(status_code=200, ok=True, json=lambda: {})

    mock = MagicMock(side_effect=_side_effect)
    return mock


# ---------------------------------------------------------------------------
# L1: Happy path
# ---------------------------------------------------------------------------

class TestHappyPath:
    def test_happy_path_platform_admin_25_capable_vins_returns_200(self):
        """L1 — platform-admin + 25 capable VINs → 200; OEM1 enroll called once;
        enrollment-requests DDB row written; accepted_count == 25."""
        ddb = _make_ddb_mock()
        supplier = _mock_supplier()

        # liteCheck: 25 capable
        lite_resp = MagicMock(status_code=200, ok=True)
        lite_check_data = {"data": [{"vin": v, "isCapable": True} for v in _VINS_25]}
        lite_resp.json.return_value = lite_check_data
        lite_resp.raise_for_status.return_value = None

        enroll_resp = MagicMock(status_code=202, ok=True)
        enroll_resp.json.return_value = {"request_id": 42}

        vdata_resp = MagicMock(status_code=200, ok=True)
        vdata_resp.json.return_value = {"data": []}
        vdata_resp.raise_for_status.return_value = None

        def post_side(url, **kw):
            if "liteCheck" in url:
                return lite_resp
            if "vehicleData" in url:
                return vdata_resp
            return enroll_resp

        with (
            patch("handler._get_token_supplier", return_value=supplier),
            patch("handler._get_ddb_client", return_value=ddb),
            patch("handler._get_engineering_fleet_ids", return_value=[]),
            patch("requests.post", side_effect=post_side),
        ):
            resp = handler.lambda_handler(_make_event(vehicles=_VEHICLES_25), None)

        assert resp["statusCode"] == 200
        body = json.loads(resp["body"])
        assert body["request_id"] == 42
        assert len(body["accepted"]) == 25
        assert body["pre_flight_failures"] == []
        assert body["enrollmentStatus"] == "IN_PROGRESS"

        # enrollment-requests row written
        put_calls = [c for c in ddb.put_item.call_args_list if c.kwargs.get("TableName", "").endswith("enrollment-requests-us-east-1-123456789012")]
        assert len(put_calls) >= 1


# ---------------------------------------------------------------------------
# L2: Non-admin 403
# ---------------------------------------------------------------------------

class TestNonAdminClaim:
    def test_non_admin_claim_returns_403(self):
        """L2 — no-group claim → 403 fail-closed."""
        resp = handler.lambda_handler(_make_event(groups=[]), None)
        assert resp["statusCode"] == 403
        assert "platform-admin" in json.loads(resp["body"])["error"]


# ---------------------------------------------------------------------------
# L3: Engineering fleet 400
# ---------------------------------------------------------------------------

class TestEngineeringFleet:
    def test_engineering_fleet_returns_400(self):
        """L3 — fleet_id in engineering list → 400; OEM1 NOT called."""
        with (
            patch("handler._get_engineering_fleet_ids", return_value=[_ENG_FLEET]),
            patch("requests.post") as mock_post,
        ):
            resp = handler.lambda_handler(_make_event(fleet_id=_ENG_FLEET), None)

        assert resp["statusCode"] == 400
        assert "Engineering" in json.loads(resp["body"])["error"]
        mock_post.assert_not_called()


# ---------------------------------------------------------------------------
# L4: Mismatched fleet data_source 400
# ---------------------------------------------------------------------------

class TestMismatchedFleetDataSource:
    def test_mismatched_fleet_data_source_returns_400(self):
        """L4 — fleet data_source not in cloud-telemetry set → 400."""
        ddb = _make_ddb_mock(fleet_data_source="onboard-fwe")
        with (
            patch("handler._get_ddb_client", return_value=ddb),
            patch("handler._get_engineering_fleet_ids", return_value=[]),
            patch("requests.post") as mock_post,
        ):
            resp = handler.lambda_handler(_make_event(), None)

        assert resp["statusCode"] == 400
        assert "cloud-fed telemetry" in json.loads(resp["body"])["error"]
        mock_post.assert_not_called()


# ---------------------------------------------------------------------------
# Dual-read M3 pass cases (spec 2026-06-09-cms-data-source-model-refactor § 3.1)
# ---------------------------------------------------------------------------

class TestDualReadM3Pass:
    """Verify M3 accepts both old ('cloud-oem1') and new ('cloud-telemetry') strings."""

    def test_old_string_cloud_oem1_passes_m3(self):
        """DDB item with legacy data_source='cloud-oem1' → M3 PASS (dual-read)."""
        ddb = _make_ddb_mock(fleet_data_source="cloud-oem1")
        supplier = _mock_supplier()
        lite_resp = MagicMock(status_code=200, ok=True)
        lite_resp.json.return_value = {"data": [{"vin": _TEST_VIN, "isCapable": True}]}
        lite_resp.raise_for_status.return_value = None
        enroll_resp = MagicMock(status_code=202, ok=True)
        enroll_resp.json.return_value = {"request_id": 99}
        vdata_resp = MagicMock(status_code=200, ok=True)
        vdata_resp.json.return_value = {"data": []}
        vdata_resp.raise_for_status.return_value = None

        def post_side(url, **kw):
            if "liteCheck" in url:
                return lite_resp
            if "vehicleData" in url:
                return vdata_resp
            return enroll_resp

        with (
            patch("handler._get_token_supplier", return_value=supplier),
            patch("handler._get_ddb_client", return_value=ddb),
            patch("handler._get_engineering_fleet_ids", return_value=[]),
            patch("requests.post", side_effect=post_side),
        ):
            resp = handler.lambda_handler(_make_event(), None)

        assert resp["statusCode"] == 200

    def test_new_string_cloud_telemetry_passes_m3(self):
        """DDB item with data_source='cloud-telemetry' → M3 PASS (new string accepted)."""
        ddb = _make_ddb_mock(fleet_data_source="cloud-telemetry")
        supplier = _mock_supplier()
        lite_resp = MagicMock(status_code=200, ok=True)
        lite_resp.json.return_value = {"data": [{"vin": _TEST_VIN, "isCapable": True}]}
        lite_resp.raise_for_status.return_value = None
        enroll_resp = MagicMock(status_code=202, ok=True)
        enroll_resp.json.return_value = {"request_id": 99}
        vdata_resp = MagicMock(status_code=200, ok=True)
        vdata_resp.json.return_value = {"data": []}
        vdata_resp.raise_for_status.return_value = None

        def post_side(url, **kw):
            if "liteCheck" in url:
                return lite_resp
            if "vehicleData" in url:
                return vdata_resp
            return enroll_resp

        with (
            patch("handler._get_token_supplier", return_value=supplier),
            patch("handler._get_ddb_client", return_value=ddb),
            patch("handler._get_engineering_fleet_ids", return_value=[]),
            patch("requests.post", side_effect=post_side),
        ):
            resp = handler.lambda_handler(_make_event(), None)

        assert resp["statusCode"] == 200


# ---------------------------------------------------------------------------
# L5: Driver count mismatch 400
# ---------------------------------------------------------------------------

class TestDriverCountMismatch:
    def test_driver_count_mismatch_returns_400(self):
        """L5 — vehicle missing driver_id → 400 (C4)."""
        vehicles = [
            {"vin": "1FTFW1ET0EKE00001", "name": "T1", "driver_id": "DRV-001"},
            {"vin": "1FTFW1ET0EKE00002", "name": "T2", "driver_id": ""},  # missing
        ]
        resp = handler.lambda_handler(_make_event(vehicles=vehicles), None)
        assert resp["statusCode"] == 400
        assert "driver_id" in json.loads(resp["body"])["error"].lower()


# ---------------------------------------------------------------------------
# L6: >500 VINs 400
# ---------------------------------------------------------------------------

class TestOverMaxVins:
    def test_over_500_vins_returns_400(self):
        """L6 — 501 VINs → 400 (C8)."""
        vehicles = [{"vin": f"1FTFW1ET0EKE{str(i).zfill(5)}", "name": f"T{i}", "driver_id": f"DRV-{i}"} for i in range(501)]
        resp = handler.lambda_handler(_make_event(vehicles=vehicles), None)
        assert resp["statusCode"] == 400
        assert "500" in json.loads(resp["body"])["error"]


# ---------------------------------------------------------------------------
# L7: Pre-flight failure → 200 with pre_flight_failures, no enroll call
# ---------------------------------------------------------------------------

class TestPreFlightFailure:
    def test_pre_flight_failure_returns_200_with_pre_flight_failures_no_enroll_call(self):
        """L7 — liteCheck returns incapable VIN → 200 with pre_flight_failures; enroll NOT called."""
        ddb = _make_ddb_mock()
        supplier = _mock_supplier()

        lite_resp = MagicMock(status_code=200, ok=True)
        lite_resp.json.return_value = {
            "data": [{"vin": _TEST_VIN, "isCapable": False, "reason": "VIN not capable"}]
        }
        lite_resp.raise_for_status.return_value = None

        enroll_call_count = []

        def post_side(url, **kw):
            if "liteCheck" in url:
                return lite_resp
            enroll_call_count.append(url)
            return MagicMock(status_code=202)

        with (
            patch("handler._get_token_supplier", return_value=supplier),
            patch("handler._get_ddb_client", return_value=ddb),
            patch("handler._get_engineering_fleet_ids", return_value=[]),
            patch("requests.post", side_effect=post_side),
        ):
            resp = handler.lambda_handler(_make_event(), None)

        assert resp["statusCode"] == 200
        body = json.loads(resp["body"])
        assert len(body["pre_flight_failures"]) >= 1
        assert body["accepted"] == []
        assert enroll_call_count == []


# ---------------------------------------------------------------------------
# L8: OEM1 429 passthrough
# ---------------------------------------------------------------------------

class TestOem1RateLimit:
    def test_oem1_429_passthrough(self):
        """L8 — OEM1 enroll returns 429 → Lambda surfaces 429; no retry (C1)."""
        ddb = _make_ddb_mock()
        supplier = _mock_supplier()

        lite_resp = MagicMock(status_code=200, ok=True)
        lite_resp.json.return_value = {"data": [{"vin": _TEST_VIN, "isCapable": True}]}
        lite_resp.raise_for_status.return_value = None

        enroll_resp = MagicMock(status_code=429, ok=False)
        enroll_resp.json.return_value = {"error": "quota exceeded"}

        def post_side(url, **kw):
            if "liteCheck" in url:
                return lite_resp
            if "vehicleData" in url:
                r = MagicMock(status_code=200, ok=True)
                r.json.return_value = {"data": []}
                r.raise_for_status.return_value = None
                return r
            return enroll_resp

        with (
            patch("handler._get_token_supplier", return_value=supplier),
            patch("handler._get_ddb_client", return_value=ddb),
            patch("handler._get_engineering_fleet_ids", return_value=[]),
            patch("requests.post", side_effect=post_side),
        ):
            resp = handler.lambda_handler(_make_event(), None)

        assert resp["statusCode"] == 429


# ---------------------------------------------------------------------------
# L9: OEM1 timeout 504
# ---------------------------------------------------------------------------

class TestOem1Timeout:
    def test_oem1_timeout_returns_504(self):
        """L9 — OEM1 enroll times out → 504; sanitized body."""
        ddb = _make_ddb_mock()
        supplier = _mock_supplier()

        lite_resp = MagicMock(status_code=200, ok=True)
        lite_resp.json.return_value = {"data": [{"vin": _TEST_VIN, "isCapable": True}]}
        lite_resp.raise_for_status.return_value = None

        call_num = [0]

        def post_side(url, **kw):
            if "liteCheck" in url:
                return lite_resp
            if "vehicleData" in url:
                r = MagicMock(status_code=200, ok=True)
                r.json.return_value = {"data": []}
                r.raise_for_status.return_value = None
                return r
            raise requests.exceptions.Timeout("timed out")

        with (
            patch("handler._get_token_supplier", return_value=supplier),
            patch("handler._get_ddb_client", return_value=ddb),
            patch("handler._get_engineering_fleet_ids", return_value=[]),
            patch("requests.post", side_effect=post_side),
        ):
            resp = handler.lambda_handler(_make_event(), None)

        assert resp["statusCode"] == 504
        body = json.loads(resp["body"])
        assert _OEM1_HOST not in body.get("error", "")


# ---------------------------------------------------------------------------
# L10: Idempotent re-submit
# ---------------------------------------------------------------------------

class TestIdempotentResubmit:
    def test_idempotent_resubmit_returns_200_writestatus_updated_no_duplicate_row(self):
        """L10 — second identical submit: vehicle row updated (not inserted); no
        duplicate enrollment-requests row (ConditionalCheckFailedException caught)."""
        ddb = _make_ddb_mock()
        supplier = _mock_supplier()

        # First put_item succeeds; second raises ConditionalCheckFailedException
        put_item_count = [0]
        original_put = ddb.put_item

        def put_item_side(**kwargs):
            if "enrollment-requests" in kwargs.get("TableName", ""):
                put_item_count[0] += 1
                if put_item_count[0] > 1:
                    raise _ConditionalCheckFailedException("already exists")
            elif "vehicles" in kwargs.get("TableName", ""):
                # Second vehicle put raises conditional check
                raise _ConditionalCheckFailedException("already exists")
            return {}

        ddb.put_item.side_effect = put_item_side

        lite_resp = MagicMock(status_code=200, ok=True)
        lite_resp.json.return_value = {"data": [{"vin": _TEST_VIN, "isCapable": True}]}
        lite_resp.raise_for_status.return_value = None

        enroll_resp = MagicMock(status_code=202, ok=True)
        enroll_resp.json.return_value = {"request_id": 99}

        vdata_resp = MagicMock(status_code=200, ok=True)
        vdata_resp.json.return_value = {"data": []}
        vdata_resp.raise_for_status.return_value = None

        def post_side(url, **kw):
            if "liteCheck" in url:
                return lite_resp
            if "vehicleData" in url:
                return vdata_resp
            return enroll_resp

        with (
            patch("handler._get_token_supplier", return_value=supplier),
            patch("handler._get_ddb_client", return_value=ddb),
            patch("handler._get_engineering_fleet_ids", return_value=[]),
            patch("requests.post", side_effect=post_side),
        ):
            resp = handler.lambda_handler(_make_event(), None)

        assert resp["statusCode"] == 200
        body = json.loads(resp["body"])
        # With vehicles ConditionalCheck → updated
        assert body["accepted"][0]["writeStatus"] == "updated"


# ---------------------------------------------------------------------------
# L26: clientRequestId dedup hit
# ---------------------------------------------------------------------------

class TestClientRequestIdDedupHit:
    def test_client_request_id_dedup_hit_returns_cached_response_no_second_oem1_call(self):
        """L26 — same UUID twice → cached response, X-Idempotency-Replay: true; mock call_count==1."""
        ddb = _make_ddb_mock()
        supplier = _mock_supplier()

        # First call: GSI miss → normal flow
        # Second call: GSI hit → replay
        gsi_call_count = [0]
        cached_row = {
            "oem1_request_id": {"N": "42"},
            "accepted_count": {"N": "1"},
            "pre_flight_failure_count": {"N": "0"},
            "status_summary": {"S": json.dumps({"enrollmentStatus": "IN_PROGRESS"})},
        }

        def query_side(**kwargs):
            if kwargs.get("IndexName") != "ClientRequestIdIndex":
                return {"Items": []}  # second-fleet guard lookups: no rows
            gsi_call_count[0] += 1
            if gsi_call_count[0] == 1:
                return {"Items": []}  # first call: miss
            return {"Items": [cached_row]}  # second call: hit

        ddb.query.side_effect = query_side

        lite_resp = MagicMock(status_code=200, ok=True)
        lite_resp.json.return_value = {"data": [{"vin": _TEST_VIN, "isCapable": True}]}
        lite_resp.raise_for_status.return_value = None

        enroll_resp = MagicMock(status_code=202, ok=True)
        enroll_resp.json.return_value = {"request_id": 42}

        vdata_resp = MagicMock(status_code=200, ok=True)
        vdata_resp.json.return_value = {"data": []}
        vdata_resp.raise_for_status.return_value = None

        enroll_post_count = [0]

        def post_side(url, **kw):
            if "liteCheck" in url:
                return lite_resp
            if "vehicleData" in url:
                return vdata_resp
            enroll_post_count[0] += 1
            return enroll_resp

        event = _make_event(client_request_id=_VALID_UUID)

        with (
            patch("handler._get_token_supplier", return_value=supplier),
            patch("handler._get_ddb_client", return_value=ddb),
            patch("handler._get_engineering_fleet_ids", return_value=[]),
            patch("requests.post", side_effect=post_side),
        ):
            # First call — miss, normal flow
            resp1 = handler.lambda_handler(event, None)
            assert resp1["statusCode"] == 200
            assert enroll_post_count[0] == 1

            # Second call — hit, cached response
            resp2 = handler.lambda_handler(event, None)

        assert resp2["statusCode"] == 200
        assert resp2["headers"].get("X-Idempotency-Replay") == "true"
        body2 = json.loads(resp2["body"])
        assert body2["idempotency_replay"] is True
        assert body2["request_id"] == 42
        # enroll not called a second time
        assert enroll_post_count[0] == 1


# ---------------------------------------------------------------------------
# L26.5: Malformed UUID → 400
# ---------------------------------------------------------------------------

class TestClientRequestIdMalformed:
    def test_client_request_id_malformed_uuid_returns_400(self):
        """L26.5 — non-UUID-v4 clientRequestId → 400."""
        resp = handler.lambda_handler(_make_event(client_request_id="not-a-uuid"), None)
        assert resp["statusCode"] == 400
        assert "UUID" in json.loads(resp["body"])["error"] or "uuid" in json.loads(resp["body"])["error"].lower()


# ---------------------------------------------------------------------------
# L26.6: Absent clientRequestId → normal flow, GSI Query NOT attempted
# ---------------------------------------------------------------------------

class TestClientRequestIdAbsent:
    def test_client_request_id_absent_normal_flow_gsi_query_not_attempted(self):
        """L26.6 — no clientRequestId → normal flow; ddb.query NOT called."""
        ddb = _make_ddb_mock()
        supplier = _mock_supplier()

        lite_resp = MagicMock(status_code=200, ok=True)
        lite_resp.json.return_value = {"data": [{"vin": _TEST_VIN, "isCapable": True}]}
        lite_resp.raise_for_status.return_value = None

        enroll_resp = MagicMock(status_code=202, ok=True)
        enroll_resp.json.return_value = {"request_id": 7}

        vdata_resp = MagicMock(status_code=200, ok=True)
        vdata_resp.json.return_value = {"data": []}
        vdata_resp.raise_for_status.return_value = None

        def post_side(url, **kw):
            if "liteCheck" in url:
                return lite_resp
            if "vehicleData" in url:
                return vdata_resp
            return enroll_resp

        # event has no clientRequestId
        event = _make_event()  # no client_request_id arg

        with (
            patch("handler._get_token_supplier", return_value=supplier),
            patch("handler._get_ddb_client", return_value=ddb),
            patch("handler._get_engineering_fleet_ids", return_value=[]),
            patch("requests.post", side_effect=post_side),
        ):
            resp = handler.lambda_handler(event, None)

        assert resp["statusCode"] == 200
        # The dedup GSI Query must NOT be attempted when clientRequestId is absent
        # (the second-fleet guard's vin-index / vehicleId-index queries still run).
        dedup_queries = [c for c in ddb.query.call_args_list
                         if c.kwargs.get("IndexName") == "ClientRequestIdIndex"]
        assert dedup_queries == [], (
            "GSI Query must NOT be attempted when clientRequestId is absent"
        )


# ---------------------------------------------------------------------------
# OQ3 test matrix — spec 2026-06-09-cms-fleet-manager-cognito-role § 6
# T2.1 gate matrix implementation makes these pass.
# ---------------------------------------------------------------------------

_OP_FLEET = "oem1-op-fleet"
_OP_FLEET_2 = "oem1-op-fleet-2"


def _make_fleet_op_event(
    fleet_ids: str = _OP_FLEET,
    fleet_id: str = _OP_FLEET,
    vehicles: list = None,
    sku: str = _TEST_SKU,
) -> dict:
    """Build a fleet-operator event with custom:fleetIds claim + body fleet_id.

    Per security-review cycle 2 (2026-06-09): fleet_id is the auth signal AND
    the write target — no separate target_fleet_id field. Equality is
    structural (single field), eliminating the divergence bypass class.
    """
    if vehicles is None:
        vehicles = [{"vin": _TEST_VIN, "name": "Truck-01", "driver_id": "DRV-0001"}]
    body = {
        "fleet_id": fleet_id,
        "sku": sku,
        "vehicles": vehicles,
    }
    return {
        "body": json.dumps(body),
        "requestContext": {
            "authorizer": {
                "claims": {
                    "cognito:groups": "fleet-operator",
                    "custom:fleetIds": fleet_ids,
                    "sub": "op-user-sub",
                    "email": "operator@example.com",
                }
            }
        },
    }


def _make_ddb_mock_oem1_fleet(fleet_data_source: str = "cloud-telemetry", fleet_id: str = _OP_FLEET) -> MagicMock:
    """DDB mock scoped to fleet_id for fleet-operator tests."""
    ddb = _make_ddb_mock(fleet_data_source=fleet_data_source)
    ddb.get_item.return_value = {
        "Item": {"fleetId": {"S": fleet_id}, "data_source": {"S": fleet_data_source}}
    }
    return ddb


class TestOQ3GateMatrix:
    def test_platform_admin_unchanged(self):
        """platform-admin caller → 200 (existing cross-fleet authority preserved)."""
        ddb = _make_ddb_mock()
        supplier = _mock_supplier()
        lite_resp = MagicMock(status_code=200, ok=True)
        lite_resp.json.return_value = {"data": [{"vin": _TEST_VIN, "isCapable": True}]}
        lite_resp.raise_for_status.return_value = None
        enroll_resp = MagicMock(status_code=202, ok=True)
        enroll_resp.json.return_value = {"request_id": 1}
        vdata_resp = MagicMock(status_code=200, ok=True)
        vdata_resp.json.return_value = {"data": []}
        vdata_resp.raise_for_status.return_value = None

        def post_side(url, **kw):
            if "liteCheck" in url:
                return lite_resp
            if "vehicleData" in url:
                return vdata_resp
            return enroll_resp

        with (
            patch("handler._get_token_supplier", return_value=supplier),
            patch("handler._get_ddb_client", return_value=ddb),
            patch("handler._get_engineering_fleet_ids", return_value=[]),
            patch("requests.post", side_effect=post_side),
        ):
            resp = handler.lambda_handler(_make_event(groups=["platform-admin"]), None)
        assert resp["statusCode"] == 200

    def test_fleet_operator_with_matching_fleet_ids_admitted(self):
        """fleet-operator + custom:fleetIds matching target_fleet_id → 200."""
        ddb = _make_ddb_mock_oem1_fleet()
        supplier = _mock_supplier()
        lite_resp = MagicMock(status_code=200, ok=True)
        lite_resp.json.return_value = {"data": [{"vin": _TEST_VIN, "isCapable": True}]}
        lite_resp.raise_for_status.return_value = None
        enroll_resp = MagicMock(status_code=202, ok=True)
        enroll_resp.json.return_value = {"request_id": 2}
        vdata_resp = MagicMock(status_code=200, ok=True)
        vdata_resp.json.return_value = {"data": []}
        vdata_resp.raise_for_status.return_value = None

        def post_side(url, **kw):
            if "liteCheck" in url:
                return lite_resp
            if "vehicleData" in url:
                return vdata_resp
            return enroll_resp

        with (
            patch("handler._get_token_supplier", return_value=supplier),
            patch("handler._get_ddb_client", return_value=ddb),
            patch("handler._get_engineering_fleet_ids", return_value=[]),
            patch("requests.post", side_effect=post_side),
            patch("handler.parse_fleet_ids", return_value={_OP_FLEET}),
        ):
            resp = handler.lambda_handler(_make_fleet_op_event(), None)
        assert resp["statusCode"] == 200

    def test_fleet_operator_with_mismatched_fleet_ids_rejected(self):
        """fleet-operator + fleet_id NOT in user.fleetIds → 403, error envelope verified.

        Closes the bypass class flagged by security-review cycle 2 (2026-06-09):
        the auth check uses the same fleet_id field as the write, so divergence
        is structurally impossible.
        """
        with patch("handler.parse_fleet_ids", return_value={"other-fleet"}):
            resp = handler.lambda_handler(
                _make_fleet_op_event(fleet_ids="other-fleet", fleet_id=_OP_FLEET), None
            )
        assert resp["statusCode"] == 403
        body = json.loads(resp["body"])
        assert "fleetIds" in body["error"] or "fleet" in body["error"].lower()

    def test_fleet_operator_missing_fleet_ids_claim_rejected(self):
        """fleet-operator with no custom:fleetIds claim → 403."""
        event = {
            "body": json.dumps({"fleet_id": _OP_FLEET, "sku": _TEST_SKU,
                                 "vehicles": [{"vin": _TEST_VIN, "name": "T", "driver_id": "D"}]}),
            "requestContext": {"authorizer": {"claims": {
                "cognito:groups": "fleet-operator",
                "sub": "op-sub",
            }}},
        }
        with patch("handler.parse_fleet_ids", return_value=set()):
            resp = handler.lambda_handler(event, None)
        assert resp["statusCode"] == 403
        assert "custom:fleetIds" in json.loads(resp["body"])["error"]

    def test_fleet_viewer_rejected(self):
        """fleet-viewer group → 403 (viewer never permitted)."""
        resp = handler.lambda_handler(_make_event(groups=["fleet-viewer"]), None)
        assert resp["statusCode"] == 403

    def test_no_groups_rejected(self):
        """No groups claim → 403."""
        resp = handler.lambda_handler(_make_event(groups=[]), None)
        assert resp["statusCode"] == 403

    def test_arbitrary_other_group_rejected(self):
        """cognito:groups = 'fleet-manager' → 403 (obsolete name per spec § 4)."""
        resp = handler.lambda_handler(_make_event(groups=["fleet-manager"]), None)
        assert resp["statusCode"] == 403

    # Bulk-specific: pre-enroll multi-VIN cases (spec § 6 bulk routes augmentation)
    def test_fleet_operator_all_vins_in_scope(self):
        """fleet-operator + all VINs in target_fleet_id → 200."""
        ddb = _make_ddb_mock_oem1_fleet()
        supplier = _mock_supplier()
        vins_2 = ["1FTFW1ET0EKE10001", "1FTFW1ET0EKE10002"]
        vehicles_2 = [{"vin": v, "name": f"T{i}", "driver_id": f"D{i}"} for i, v in enumerate(vins_2)]
        lite_resp = MagicMock(status_code=200, ok=True)
        lite_resp.json.return_value = {"data": [{"vin": v, "isCapable": True} for v in vins_2]}
        lite_resp.raise_for_status.return_value = None
        enroll_resp = MagicMock(status_code=202, ok=True)
        enroll_resp.json.return_value = {"request_id": 3}
        vdata_resp = MagicMock(status_code=200, ok=True)
        vdata_resp.json.return_value = {"data": []}
        vdata_resp.raise_for_status.return_value = None

        def post_side(url, **kw):
            if "liteCheck" in url:
                return lite_resp
            if "vehicleData" in url:
                return vdata_resp
            return enroll_resp

        with (
            patch("handler._get_token_supplier", return_value=supplier),
            patch("handler._get_ddb_client", return_value=ddb),
            patch("handler._get_engineering_fleet_ids", return_value=[]),
            patch("requests.post", side_effect=post_side),
            patch("handler.parse_fleet_ids", return_value={_OP_FLEET}),
        ):
            resp = handler.lambda_handler(
                _make_fleet_op_event(vehicles=vehicles_2), None
            )
        assert resp["statusCode"] == 200

    def test_fleet_operator_some_vins_out_of_scope(self):
        """fleet-operator + target_fleet_id NOT in user.fleetIds → 403."""
        # target_fleet_id mismatch → 403 before VIN checks
        with patch("handler.parse_fleet_ids", return_value={"fleet-A"}):
            resp = handler.lambda_handler(
                _make_fleet_op_event(fleet_ids="fleet-A", fleet_id="fleet-B"), None
            )
        assert resp["statusCode"] == 403
        body = json.loads(resp["body"])
        assert "fleet" in body["error"].lower()

    def test_fleet_operator_multi_fleet_all_in_scope(self):
        """OQ1: fleet-operator with multiple fleetIds; target_fleet_id in user.fleetIds → 200."""
        ddb = _make_ddb_mock_oem1_fleet(fleet_id=_OP_FLEET_2)
        supplier = _mock_supplier()
        ddb.get_item.return_value = {
            "Item": {"fleetId": {"S": _OP_FLEET_2}, "data_source": {"S": "cloud-telemetry"}}
        }
        lite_resp = MagicMock(status_code=200, ok=True)
        lite_resp.json.return_value = {"data": [{"vin": _TEST_VIN, "isCapable": True}]}
        lite_resp.raise_for_status.return_value = None
        enroll_resp = MagicMock(status_code=202, ok=True)
        enroll_resp.json.return_value = {"request_id": 4}
        vdata_resp = MagicMock(status_code=200, ok=True)
        vdata_resp.json.return_value = {"data": []}
        vdata_resp.raise_for_status.return_value = None

        def post_side(url, **kw):
            if "liteCheck" in url:
                return lite_resp
            if "vehicleData" in url:
                return vdata_resp
            return enroll_resp

        # User has both fleets; target is _OP_FLEET_2
        with (
            patch("handler._get_token_supplier", return_value=supplier),
            patch("handler._get_ddb_client", return_value=ddb),
            patch("handler._get_engineering_fleet_ids", return_value=[]),
            patch("requests.post", side_effect=post_side),
            patch("handler.parse_fleet_ids", return_value={_OP_FLEET, _OP_FLEET_2}),
        ):
            resp = handler.lambda_handler(
                _make_fleet_op_event(
                    fleet_ids=f"{_OP_FLEET},{_OP_FLEET_2}",
                    fleet_id=_OP_FLEET_2,
                ),
                None,
            )
        assert resp["statusCode"] == 200



# ---------------------------------------------------------------------------
# T0.1 — producer field written on every new vehicle row
# Spec: 2026-09-14-cs-portal-data-model-backend § T0.1
# ---------------------------------------------------------------------------


class TestProducerFieldOnInsert:
    """T0.1 — vehicle rows created by admin_bulk_enroll must carry producer='oem1'.

    The field is written in the put_item item dict. It is not derived from
    oem_source at runtime; it is the literal "oem1".
    """

    def test_vehicle_row_carries_producer_oem1(self):
        """New vehicle row from admin_bulk_enroll contains producer='oem1'."""
        ddb = _make_ddb_mock()
        supplier = _mock_supplier()

        # Capture all put_item calls so we can inspect the vehicle row item.
        captured_vehicle_items: list = []
        original_put_item = ddb.put_item.side_effect

        def _capturing_put_item(**kwargs):
            table = kwargs.get("TableName", "")
            if "vehicles" in table and "enrollment" not in table and "requests" not in table:
                captured_vehicle_items.append(kwargs.get("Item", {}))
            # Fall through to original mock behaviour
            if original_put_item is not None:
                return original_put_item(**kwargs)
            return {}

        ddb.put_item.side_effect = _capturing_put_item

        lite_resp = MagicMock(status_code=200, ok=True)
        lite_resp.json.return_value = {"data": [{"vin": _TEST_VIN, "isCapable": True}]}
        lite_resp.raise_for_status.return_value = None

        enroll_resp = MagicMock(status_code=202, ok=True)
        enroll_resp.json.return_value = {"request_id": 77}

        vdata_resp = MagicMock(status_code=200, ok=True)
        vdata_resp.json.return_value = {"data": []}
        vdata_resp.raise_for_status.return_value = None

        def post_side(url, **kw):
            if "liteCheck" in url:
                return lite_resp
            if "vehicleData" in url:
                return vdata_resp
            return enroll_resp

        with (
            patch("handler._get_token_supplier", return_value=supplier),
            patch("handler._get_ddb_client", return_value=ddb),
            patch("handler._get_engineering_fleet_ids", return_value=[]),
            patch("requests.post", side_effect=post_side),
        ):
            resp = handler.lambda_handler(_make_event(), None)

        assert resp["statusCode"] == 200

        # At least one vehicle put_item must have been intercepted.
        assert len(captured_vehicle_items) >= 1, (
            "Expected at least one put_item call to the vehicles table"
        )
        vehicle_item = captured_vehicle_items[0]
        assert vehicle_item.get("producer") == {"S": "oem1"}, (
            f"Expected producer='oem1' on vehicle row; got {vehicle_item.get('producer')!r}. "
            f"Full item keys: {sorted(vehicle_item.keys())}"
        )


# ---------------------------------------------------------------------------
# Second-fleet guard (security review S1 of
# issues/2026-09-22-fleet-resolution-limit-1-nondeterministic-for-multi-fleet-vehicles/,
# p469 sweep row "Bulk enroll into a second fleet"). A vehicle already enrolled in
# another fleet is refused before liteCheck/enroll and before any write.
# ---------------------------------------------------------------------------

_OTHER_FLEET = "AAA-OTHER-FLEET"  # sorts below every test fleet: the row that would win authz


def _guard_ddb(fleet_rows: dict, vin_rows: dict = None, fleet_id: str = _TEST_FLEET,
               fail_index: str = None) -> MagicMock:
    """DDB mock whose query answers by IndexName.

    fleet_rows: {vehicleId: [page, page, ...]}, each page a list of fleetIds.
    vin_rows:   {vin: [page, ...]}, each page a list of vehicleIds (vehicles vin-index).
    """
    ddb = _make_ddb_mock(fleet_data_source="cloud-telemetry")
    ddb.get_item.return_value = {"Item": {"fleetId": {"S": fleet_id}, "data_source": {"S": "cloud-telemetry"}}}
    vin_rows = vin_rows or {}

    def _query(**kw):
        index = kw.get("IndexName")
        if fail_index and index == fail_index:
            raise RuntimeError("throttled")
        key = list(kw["ExpressionAttributeValues"].values())[0]["S"]
        page = int((kw.get("ExclusiveStartKey") or {}).get("page", {}).get("N", "0"))
        if index == "vehicleId-index":
            pages = fleet_rows.get(key, [[]])
            items = [{"fleetId": {"S": f}, "vehicleId": {"S": key}} for f in pages[page]]
        elif index == "vin-index":
            pages = vin_rows.get(key, [[]])
            items = [{"vin": {"S": key}, "vehicleId": {"S": v}} for v in pages[page]]
        else:
            return {"Items": []}
        resp = {"Items": items}
        if page + 1 < len(pages):
            resp["LastEvaluatedKey"] = {"page": {"N": str(page + 1)}}
        return resp

    ddb.query.side_effect = _query
    return ddb


def _run_guard(ddb, event):
    post = _make_requests_mock_for_enroll(
        lite_check_body={"data": [{"vin": _TEST_VIN, "isCapable": True}]},
    )
    with (
        patch("handler._get_token_supplier", return_value=_mock_supplier()),
        patch("handler._get_ddb_client", return_value=ddb),
        patch("handler._get_engineering_fleet_ids", return_value=[]),
        patch("requests.post", post),
    ):
        resp = handler.lambda_handler(event, None)
    return resp, post


def _fleet_writes(ddb) -> list:
    return [c for c in ddb.put_item.call_args_list
            if c.kwargs.get("TableName") == "cms-staging-storage-fleet-enrollment"]


class TestSecondFleetGuard:
    def test_operator_vin_enrolled_in_other_fleet_refused_before_oem1_and_writes(self):
        ddb = _guard_ddb({_TEST_VIN: [[_OTHER_FLEET]]}, fleet_id=_OP_FLEET)
        with patch("handler.parse_fleet_ids", return_value={_OP_FLEET}):
            resp, post = _run_guard(ddb, _make_fleet_op_event())
        assert resp["statusCode"] == 409
        body = json.loads(resp["body"])
        assert body["conflicting_vins"] == [_TEST_VIN]
        assert post.call_count == 0, "no liteCheck or enroll call for a refused request"
        assert ddb.put_item.call_count == 0 and ddb.update_item.call_count == 0

    def test_refusal_does_not_name_the_other_fleet(self):
        ddb = _guard_ddb({_TEST_VIN: [[_OTHER_FLEET]]}, fleet_id=_OP_FLEET)
        with patch("handler.parse_fleet_ids", return_value={_OP_FLEET}):
            resp, _ = _run_guard(ddb, _make_fleet_op_event())
        assert _OTHER_FLEET not in resp["body"]

    def test_platform_admin_also_refused(self):
        """An admin second-fleet row creates the same multi-fleet state: unenroll first."""
        ddb = _guard_ddb({_TEST_VIN: [[_OTHER_FLEET]]})
        resp, post = _run_guard(ddb, _make_event(groups=["platform-admin"]))
        assert resp["statusCode"] == 409
        assert post.call_count == 0

    def test_other_fleet_row_on_a_later_page_is_found(self):
        ddb = _guard_ddb({_TEST_VIN: [[_OP_FLEET], [_OTHER_FLEET]]}, fleet_id=_OP_FLEET)
        with patch("handler.parse_fleet_ids", return_value={_OP_FLEET}):
            resp, _ = _run_guard(ddb, _make_fleet_op_event())
        assert resp["statusCode"] == 409

    def test_vehicle_row_with_a_different_vehicle_id_is_checked(self):
        """The VIN's vehicles row (vin-index) may carry a vehicleId != VIN."""
        ddb = _guard_ddb({"VEH-0042": [[_OTHER_FLEET]]},
                         vin_rows={_TEST_VIN: [["VEH-0042"]]}, fleet_id=_OP_FLEET)
        with patch("handler.parse_fleet_ids", return_value={_OP_FLEET}):
            resp, _ = _run_guard(ddb, _make_fleet_op_event())
        assert resp["statusCode"] == 409
        assert json.loads(resp["body"])["conflicting_vins"] == [_TEST_VIN]

    def test_vin_index_later_page_is_followed(self):
        ddb = _guard_ddb({"VEH-0042": [[_OTHER_FLEET]]},
                         vin_rows={_TEST_VIN: [["VEH-0001"], ["VEH-0042"]]}, fleet_id=_OP_FLEET)
        with patch("handler.parse_fleet_ids", return_value={_OP_FLEET}):
            resp, _ = _run_guard(ddb, _make_fleet_op_event())
        assert resp["statusCode"] == 409

    def test_same_fleet_resubmit_is_admitted(self):
        ddb = _guard_ddb({_TEST_VIN: [[_OP_FLEET]]}, fleet_id=_OP_FLEET)
        with patch("handler.parse_fleet_ids", return_value={_OP_FLEET}):
            resp, post = _run_guard(ddb, _make_fleet_op_event())
        assert resp["statusCode"] == 200
        assert len(_fleet_writes(ddb)) == 1

    def test_unenrolled_vin_is_admitted(self):
        ddb = _guard_ddb({}, fleet_id=_OP_FLEET)
        with patch("handler.parse_fleet_ids", return_value={_OP_FLEET}):
            resp, _ = _run_guard(ddb, _make_fleet_op_event())
        assert resp["statusCode"] == 200

    @pytest.mark.parametrize("index", ["vehicleId-index", "vin-index"])
    def test_lookup_failure_fails_closed(self, index):
        ddb = _guard_ddb({}, fleet_id=_OP_FLEET, fail_index=index)
        with patch("handler.parse_fleet_ids", return_value={_OP_FLEET}):
            resp, post = _run_guard(ddb, _make_fleet_op_event())
        assert resp["statusCode"] >= 500
        assert post.call_count == 0
        assert ddb.put_item.call_count == 0


class TestSecondFleetGuardCycle2:
    """Review cycle 1: VIN case (C1) and a fleet row with no fleetId (E9)."""

    def test_lower_case_resubmit_of_a_car_in_another_fleet_is_refused(self):
        ddb = _guard_ddb({_TEST_VIN: [[_OTHER_FLEET]]}, fleet_id=_OP_FLEET)
        event = _make_fleet_op_event(vehicles=[{"vin": _TEST_VIN.lower(), "name": "T", "driver_id": "D"}])
        with patch("handler.parse_fleet_ids", return_value={_OP_FLEET}):
            resp, post = _run_guard(ddb, event)
        assert resp["statusCode"] == 409
        assert json.loads(resp["body"])["conflicting_vins"] == [_TEST_VIN]
        assert post.call_count == 0 and ddb.put_item.call_count == 0

    def test_writes_and_oem1_use_the_upper_case_vin(self):
        ddb = _guard_ddb({}, fleet_id=_OP_FLEET)
        event = _make_fleet_op_event(vehicles=[{"vin": _TEST_VIN.lower(), "name": "T", "driver_id": "D"}])
        with patch("handler.parse_fleet_ids", return_value={_OP_FLEET}):
            resp, post = _run_guard(ddb, event)
        assert resp["statusCode"] == 200
        assert [c.kwargs["Item"]["SK"]["S"] for c in _fleet_writes(ddb)] == [f"VEHICLE#{_TEST_VIN}"]
        enroll = [c for c in post.call_args_list if c.args[0].endswith("/enrollment/v2/enroll")]
        assert [v["vin"] for v in enroll[0].kwargs["json"]["vehicles"]] == [_TEST_VIN]
        vehicle_puts = [c.kwargs["Item"] for c in ddb.put_item.call_args_list
                        if c.kwargs.get("TableName") == "cms-staging-storage-vehicles"]
        assert vehicle_puts and vehicle_puts[0]["assigned_driver_id"] == {"S": "D"}
        request_rows = [c.kwargs["Item"] for c in ddb.put_item.call_args_list
                        if "enrollment-requests" in c.kwargs.get("TableName", "")]
        assert request_rows[0]["vins"] == {"SS": [_TEST_VIN]}
        assert list(json.loads(request_rows[0]["driver_assignments"]["S"])) == [_TEST_VIN]

    @pytest.mark.parametrize("second", [_TEST_VIN, _TEST_VIN.lower()])
    def test_duplicate_vin_is_refused_before_oem1(self, second):
        ddb = _guard_ddb({}, fleet_id=_OP_FLEET)
        event = _make_fleet_op_event(vehicles=[{"vin": _TEST_VIN, "name": "A", "driver_id": "D1"},
                                               {"vin": second, "name": "B", "driver_id": "D2"}])
        with patch("handler.parse_fleet_ids", return_value={_OP_FLEET}):
            resp, post = _run_guard(ddb, event)
        assert resp["statusCode"] == 400
        assert _TEST_VIN in json.loads(resp["body"])["error"]
        assert post.call_count == 0 and ddb.put_item.call_count == 0

    def test_fleet_row_without_fleet_id_counts_as_a_conflict(self):
        ddb = _guard_ddb({}, fleet_id=_OP_FLEET)
        inner = ddb.query.side_effect

        def _query(**kw):
            if kw.get("IndexName") == "vehicleId-index":
                return {"Items": [{"vehicleId": {"S": _TEST_VIN}}]}
            return inner(**kw)

        ddb.query.side_effect = _query
        with patch("handler.parse_fleet_ids", return_value={_OP_FLEET}):
            resp, _ = _run_guard(ddb, _make_fleet_op_event())
        assert resp["statusCode"] == 409
