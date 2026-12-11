"""test_fleet_campaigns_snf_refusal.py
Tests for T11.1a: main_api refuses store-and-forward templates at three fan-out writers.

An S&F template is one whose collectionScheme dict contains the key dataPartitions,
whatever the value (None, [], a non-empty list — all count).  This matches the
validators' rule (Java containsKey, Python PARTITION_COUNT).
The three writers that copy collectionScheme into RUNNING vehicle rows must refuse S&F
templates with 400 before any write, using the message:
  "store-and-forward campaigns are assigned through /api/v1/campaigns/assign,
   which checks each car's stored-data cap"

Mutations caught:
  M1   drop create-vehicle S&F check → test_create_vehicle_refuses_snf_template fails
  M2   drop fleet-assign S&F check   → test_assign_refuses_snf_template fails
  M3   drop status S&F check         → test_status_running_refuses_snf_fleet_row fails
  M4   status checks only fleet row  → test_status_running_refuses_snf_child_only fails
  MB1  _has_snf_partitions returns False for [] → test_helper_empty_list fails
  MB2  _has_snf_partitions returns False for None → test_helper_none_partitions fails
  M6   _has_snf_partitions returns False for dict value → test_helper_dict_value fails
  MB3  _has_snf_partitions returns True for absent key → test_helper_missing_data_partitions_key fails

Run:
  python3 -m pytest -q test_fleet_campaigns_snf_refusal.py
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("REDIS_ENDPOINT", "")
os.environ.setdefault("VEHICLES_TABLE_NAME", "cms-test-storage-vehicles")
os.environ.setdefault("MAINTENANCE_ALERTS_TABLE_NAME", "cms-test-storage-maintenance-alerts")
os.environ.setdefault("SAFETY_EVENTS_TABLE_NAME", "cms-test-storage-safety-events")
os.environ.setdefault("FLEETS_TABLE_NAME", "cms-test-storage-fleets")
os.environ.setdefault("FLEET_ENROLLMENT_TABLE_NAME", "cms-test-storage-fleet-enrollment")
os.environ.setdefault("SERVICE_HISTORY_TABLE_NAME", "cms-test-storage-service-history")
os.environ.setdefault("DASHBOARD_METRICS_CACHE_TABLE", "cms-test-storage-dashboard-metrics-cache")
os.environ.setdefault("DRIVERS_TABLE_NAME", "cms-test-storage-drivers")
os.environ.setdefault("DEPLOYMENT_STAGE", "test")
os.environ.setdefault("MODEL_MANIFEST_TABLE_NAME", "cms-test-model-manifest")
os.environ.setdefault("CAMPAIGNS_TABLE_NAME", "cms-test-campaigns")

ASSIGN = "/api/v1/fleet-campaigns/assign"
STATUS_PATH = "/api/v1/fleet-campaigns/status"
CAMPAIGN_NAME = "camp-safety"
FLEET_ID = "FLEET#ALPHA"
VALID_VIN = "1G1FY6S07N4100001"


# ---------------------------------------------------------------------------
# Template / row builders
# ---------------------------------------------------------------------------

def _snf_template(partitions=None) -> dict:
    """Return an S&F template with one non-empty dataPartition by default."""
    if partitions is None:
        partitions = [{"id": "default", "storageMaximumSize": {"value": 10, "unit": "MB"}}]
    return {
        "campaignName": CAMPAIGN_NAME,
        "targetArn": "template",
        "status": "ACTIVE",
        "owner": "oem",
        "decoderManifestId": "cms-fleet-v3",
        "collectionScheme": {
            "signalOptions": {"1": {"maxSampleCount": 1}},
            "dataPartitions": partitions,
        },
        "signalsToCollect": [],
    }


def _plain_template() -> dict:
    """A template with no dataPartitions key — must be allowed."""
    return {
        "campaignName": CAMPAIGN_NAME,
        "targetArn": "template",
        "status": "ACTIVE",
        "owner": "oem",
        "decoderManifestId": "cms-fleet-v3",
        "collectionScheme": {
            "signalOptions": {"1": {"maxSampleCount": 1}},
        },
        "signalsToCollect": [],
    }


def _empty_partitions_template() -> dict:
    """A template with dataPartitions: [] — now treated as S&F (key present), refused."""
    return {
        "campaignName": CAMPAIGN_NAME,
        "targetArn": "template",
        "status": "ACTIVE",
        "owner": "oem",
        "decoderManifestId": "cms-fleet-v3",
        "collectionScheme": {
            "signalOptions": {"1": {"maxSampleCount": 1}},
            "dataPartitions": [],
        },
        "signalsToCollect": [],
    }


def _snf_fleet_row(campaign_id="camp-safety-fleet:FLEET#ALPHA") -> dict:
    return dict(_snf_template(), campaignId=campaign_id, status="SUSPENDED")


def _admin_claims() -> dict:
    return {
        "sub": "admin-user",
        "email": "admin@example.com",
        "cognito:groups": "platform-admin",
        "custom:tenantId": "test",
    }


def _assign_event(campaign_name: str = CAMPAIGN_NAME, fleet_id: str = FLEET_ID) -> dict:
    return {
        "httpMethod": "POST",
        "path": ASSIGN,
        "queryStringParameters": None,
        "body": json.dumps({"fleetId": fleet_id, "campaignName": campaign_name}),
        "requestContext": {"authorizer": {"claims": _admin_claims()}},
    }


def _status_event(campaign_id: str, new_status: str) -> dict:
    return {
        "httpMethod": "POST",
        "path": STATUS_PATH,
        "queryStringParameters": None,
        "body": json.dumps({"campaignId": campaign_id, "status": new_status}),
        "requestContext": {"authorizer": {"claims": _admin_claims()}},
    }


def _create_vehicle_event(vin: str = VALID_VIN, campaign_ref: str = CAMPAIGN_NAME) -> dict:
    return {
        "httpMethod": "POST",
        "path": "/api/v1/vehicles",
        "queryStringParameters": None,
        "body": json.dumps({
            "entry": {
                "vin": vin,
                "modelManifestName": "CMS-Fleet-Default",
                "producer": "cms-native",
                "campaignTemplateRef": campaign_ref,
            }
        }),
        "requestContext": {
            "authorizer": {
                "claims": {
                    "sub": "admin",
                    "email": "admin@example.com",
                    "cognito:groups": "platform-admin",
                    "custom:tenantId": "test",
                }
            }
        },
    }


SNF_MSG = "store-and-forward campaigns are assigned through /api/v1/campaigns/assign"


# ---------------------------------------------------------------------------
# Helper unit tests
# ---------------------------------------------------------------------------

class TestHasSnfPartitions(unittest.TestCase):
    """Unit tests for _has_snf_partitions — imported directly."""

    def setUp(self):
        if "index" in sys.modules:
            del sys.modules["index"]
        import index
        self.fn = index._has_snf_partitions

    def test_helper_none_partitions(self):
        """dataPartitions: None → True (key is present, value does not matter).
        MB2: if the helper returns False for None this test fails.
        """
        self.assertTrue(self.fn({"collectionScheme": {"dataPartitions": None}}))

    def test_helper_empty_list(self):
        """dataPartitions: [] → True (key is present, value does not matter).
        MB1: if the helper returns False for [] this test fails.
        """
        self.assertTrue(self.fn({"collectionScheme": {"dataPartitions": []}}))

    def test_helper_nonempty_list(self):
        """dataPartitions: [{}] → True (non-empty list)."""
        self.assertTrue(self.fn({"collectionScheme": {"dataPartitions": [{}]}}))

    def test_helper_dict_value(self):
        """dataPartitions is a dict → True (fail-closed).
        M6: if the helper returns False for a dict value this test fails.
        """
        self.assertTrue(self.fn({"collectionScheme": {"dataPartitions": {"k": "v"}}}))

    def test_helper_string_value(self):
        """dataPartitions is a string → True (fail-closed)."""
        self.assertTrue(self.fn({"collectionScheme": {"dataPartitions": "s3://bucket"}}))

    def test_helper_missing_collection_scheme(self):
        """No collectionScheme key → False."""
        self.assertFalse(self.fn({}))

    def test_helper_non_dict_collection_scheme(self):
        """collectionScheme is not a dict → False."""
        self.assertFalse(self.fn({"collectionScheme": None}))
        self.assertFalse(self.fn({"collectionScheme": "bad"}))

    def test_helper_missing_data_partitions_key(self):
        """collectionScheme dict with no dataPartitions key → False."""
        self.assertFalse(self.fn({"collectionScheme": {"signalOptions": {}}}))


# ---------------------------------------------------------------------------
# Fleet-assign S&F refusal
# ---------------------------------------------------------------------------

class FleetAssignSnfRefusalTests(unittest.TestCase):
    """POST /api/v1/fleet-campaigns/assign — S&F refusal."""

    def setUp(self):
        if "index" in sys.modules:
            del sys.modules["index"]
        import index
        self.index = index

    def _run(self, template_row: dict) -> dict:
        camp_table = MagicMock()
        camp_table.query.return_value = {"Items": [template_row]}
        camp_table.put_item.return_value = {}
        vehicles_table = MagicMock()
        vehicles_table.scan.return_value = {
            "Items": [{"vin": VALID_VIN, "vehicleId": VALID_VIN, "fleetId": FLEET_ID}]
        }

        def mock_table(name: str):
            if "vehicle" in (name or "").lower():
                return vehicles_table
            return camp_table

        with patch.object(self.index, "dynamodb") as m:
            m.Table.side_effect = mock_table
            m.meta.client.scan.return_value = {"Count": 0}
            return self.index.handler(_assign_event(), None)

    def test_assign_refuses_snf_template(self):
        """M2: drop fleet-assign S&F check → returns 200 → this test fails."""
        resp = self._run(_snf_template())
        self.assertEqual(
            resp["statusCode"], 400,
            f"fleet-assign must refuse S&F template; got {resp.get('statusCode')}: {resp.get('body')}",
        )
        body = json.loads(resp["body"])
        self.assertIn(SNF_MSG, body.get("error", ""),
                      f"unexpected error message: {body.get('error')}")

    def test_assign_refuses_snf_before_writing(self):
        """The refusal fires before any put_item call."""
        camp_table = MagicMock()
        camp_table.query.return_value = {"Items": [_snf_template()]}
        camp_table.put_item.return_value = {}
        vehicles_table = MagicMock()
        vehicles_table.scan.return_value = {
            "Items": [{"vin": VALID_VIN, "vehicleId": VALID_VIN, "fleetId": FLEET_ID}]
        }

        def mock_table(name: str):
            if "vehicle" in (name or "").lower():
                return vehicles_table
            return camp_table

        with patch.object(self.index, "dynamodb") as m:
            m.Table.side_effect = mock_table
            m.meta.client.scan.return_value = {"Count": 0}
            resp = self.index.handler(_assign_event(), None)

        self.assertEqual(resp["statusCode"], 400)
        camp_table.put_item.assert_not_called()
        vehicles_table.put_item.assert_not_called()

    def test_assign_allows_no_data_partitions(self):
        """Template with no dataPartitions must still succeed."""
        resp = self._run(_plain_template())
        self.assertEqual(
            resp["statusCode"], 200,
            f"plain template must not be refused; got {resp.get('statusCode')}: {resp.get('body')}",
        )

    def test_assign_refuses_empty_data_partitions(self):
        """Template with dataPartitions: [] is S&F (key present) → refused with 400."""
        resp = self._run(_empty_partitions_template())
        self.assertEqual(
            resp["statusCode"], 400,
            f"empty dataPartitions is now S&F (key present) → must be refused; got {resp.get('statusCode')}: {resp.get('body')}",
        )


# ---------------------------------------------------------------------------
# Create-vehicle S&F refusal
# ---------------------------------------------------------------------------

class CreateVehicleSnfRefusalTests(unittest.TestCase):
    """POST /api/v1/vehicles — S&F template refused before any write."""

    def setUp(self):
        if "index" in sys.modules:
            del sys.modules["index"]
        import index
        self.index = index

    def _make_mocks(self, template_row: dict):
        vehicles_table = MagicMock()
        vehicles_table.get_item.return_value = {}
        vehicles_table.query.return_value = {"Items": []}
        vehicles_table.put_item.return_value = {}

        model_table = MagicMock()
        model_table.scan.return_value = {
            "Items": [{
                "modelManifestName": "CMS-Fleet-Default",
                "modelManifestVersion": "1",
                "status": "ACTIVE",
                "decoderManifestRef": template_row.get("decoderManifestId", "cms-fleet-v3"),
            }]
        }

        campaigns_table = MagicMock()
        campaigns_table.get_item.return_value = {"Item": template_row}
        campaigns_table.put_item.return_value = {}

        return vehicles_table, model_table, campaigns_table

    def _run(self, template_row: dict) -> dict:
        vehicles_table, model_table, campaigns_table = self._make_mocks(template_row)

        def mock_table(name: str):
            n = (name or "").lower()
            if "model" in n or "manifest" in n:
                return model_table
            if "campaign" in n:
                return campaigns_table
            return vehicles_table

        iot_client = MagicMock()
        iot_client.list_things.return_value = {"things": []}
        iot_client.create_keys_and_certificate.return_value = {
            "certificateArn": "arn:aws:iot:us-east-1:123456789012:cert/abc123",
            "certificateId": "abc123",
            "certificatePem": "-----BEGIN CERTIFICATE-----\nMOCK\n-----END CERTIFICATE-----\n",
            "keyPair": {"PublicKey": "MOCK_PUB", "PrivateKey": "MOCK_PRIV"},
        }

        with patch.object(self.index, "dynamodb") as m:
            m.Table.side_effect = mock_table
            m.meta.client.scan.return_value = {"Count": 0}
            with patch.object(self.index.boto3, "client", return_value=iot_client):
                return self.index.handler(_create_vehicle_event(), None)

    def test_create_vehicle_refuses_snf_template(self):
        """M1: drop create-vehicle S&F check → returns 201 → this test fails."""
        resp = self._run(_snf_template())
        self.assertEqual(
            resp["statusCode"], 400,
            f"create-vehicle must refuse S&F template; got {resp.get('statusCode')}: {resp.get('body')}",
        )
        body = json.loads(resp["body"])
        self.assertIn(SNF_MSG, body.get("error", ""),
                      f"unexpected error: {body.get('error')}")

    def test_create_vehicle_refuses_snf_before_writing(self):
        """The refusal fires at step 1b — no vehicle, no cert, no campaign row."""
        vehicles_table, model_table, campaigns_table = self._make_mocks(_snf_template())

        def mock_table(name: str):
            n = (name or "").lower()
            if "model" in n or "manifest" in n:
                return model_table
            if "campaign" in n:
                return campaigns_table
            return vehicles_table

        iot_client = MagicMock()
        iot_client.list_things.return_value = {"things": []}

        with patch.object(self.index, "dynamodb") as m:
            m.Table.side_effect = mock_table
            m.meta.client.scan.return_value = {"Count": 0}
            with patch.object(self.index.boto3, "client", return_value=iot_client):
                resp = self.index.handler(_create_vehicle_event(), None)

        self.assertEqual(resp["statusCode"], 400)
        vehicles_table.put_item.assert_not_called()
        campaigns_table.put_item.assert_not_called()
        iot_client.create_keys_and_certificate.assert_not_called()

    def test_create_vehicle_allows_no_data_partitions(self):
        """Template without dataPartitions must succeed (201)."""
        resp = self._run(_plain_template())
        self.assertEqual(
            resp["statusCode"], 201,
            f"plain template must succeed; got {resp.get('statusCode')}: {resp.get('body')}",
        )

    def test_create_vehicle_refuses_empty_data_partitions(self):
        """Template with dataPartitions: [] is S&F (key present) → refused with 400."""
        resp = self._run(_empty_partitions_template())
        self.assertEqual(
            resp["statusCode"], 400,
            f"empty dataPartitions is now S&F (key present) → must be refused; got {resp.get('statusCode')}: {resp.get('body')}",
        )


# ---------------------------------------------------------------------------
# fleet-campaigns/status RUNNING refusal
# ---------------------------------------------------------------------------

class FleetStatusSnfRefusalTests(unittest.TestCase):
    """POST /api/v1/fleet-campaigns/status — S&F refusal on RUNNING transition."""

    def setUp(self):
        if "index" in sys.modules:
            del sys.modules["index"]
        import index
        self.index = index

    def _run(self, row: dict, children: list, new_status: str) -> tuple:
        camp_table = MagicMock()
        camp_table.get_item.return_value = {"Item": row}
        camp_table.update_item.return_value = {}
        camp_table.query.return_value = {"Items": children}

        with patch.object(self.index, "dynamodb") as m:
            m.Table.return_value = camp_table
            m.meta.client.scan.return_value = {"Count": 0}
            resp = self.index.handler(_status_event(row["campaignId"], new_status), None)
        return resp, camp_table

    def test_status_running_refuses_snf_fleet_row(self):
        """M3: drop status S&F check → returns 200 → this test fails."""
        row = _snf_fleet_row()
        resp, camp_table = self._run(row, [], "RUNNING")
        self.assertEqual(
            resp["statusCode"], 400,
            f"status RUNNING must refuse S&F fleet row; got {resp.get('statusCode')}: {resp.get('body')}",
        )
        body = json.loads(resp["body"])
        self.assertIn(SNF_MSG, body.get("error", ""))
        camp_table.update_item.assert_not_called()

    def test_status_running_refuses_snf_child_only(self):
        """M4: check only fleet row → misses S&F child → returns 200 → this test fails."""
        plain_row = dict(_plain_template(), campaignId="camp-safety-fleet:FLEET#ALPHA",
                         status="SUSPENDED")
        fleet_id_part = "FLEET#ALPHA"
        snf_child = dict(
            _snf_template(),
            campaignId="camp-safety-vehicle:VIN1",
            sourceFleetId=fleet_id_part,
            status="SUSPENDED",
        )
        resp, camp_table = self._run(plain_row, [snf_child], "RUNNING")
        self.assertEqual(
            resp["statusCode"], 400,
            f"status RUNNING must refuse if any child is S&F; got {resp.get('statusCode')}: {resp.get('body')}",
        )
        camp_table.update_item.assert_not_called()

    def test_status_running_allows_plain_rows(self):
        """RUNNING transition with no S&F rows must succeed."""
        row = dict(_plain_template(), campaignId="camp-safety-fleet:FLEET#ALPHA",
                   status="SUSPENDED")
        child = dict(_plain_template(), campaignId="camp-safety-vehicle:VIN1",
                     status="SUSPENDED")
        resp, _camp = self._run(row, [child], "RUNNING")
        self.assertEqual(
            resp["statusCode"], 200,
            f"RUNNING with plain rows must succeed; got {resp.get('statusCode')}: {resp.get('body')}",
        )

    def test_status_suspended_allowed_with_snf_row(self):
        """SUSPENDED transition must always be allowed, even for S&F rows."""
        row = _snf_fleet_row()
        resp, _camp = self._run(row, [], "SUSPENDED")
        self.assertEqual(
            resp["statusCode"], 200,
            f"SUSPENDED must not be refused; got {resp.get('statusCode')}: {resp.get('body')}",
        )

    def test_status_running_refuses_empty_partitions_rows(self):
        """dataPartitions: [] on fleet row and child is S&F (key present) → refused with 400."""
        row = dict(_empty_partitions_template(), campaignId="camp-safety-fleet:FLEET#ALPHA",
                   status="SUSPENDED")
        child = dict(_empty_partitions_template(), campaignId="camp-safety-vehicle:VIN1",
                     status="SUSPENDED")
        resp, _camp = self._run(row, [child], "RUNNING")
        self.assertEqual(
            resp["statusCode"], 400,
            f"empty dataPartitions is now S&F (key present) → must be refused; got {resp.get('statusCode')}: {resp.get('body')}",
        )


if __name__ == "__main__":
    unittest.main()
