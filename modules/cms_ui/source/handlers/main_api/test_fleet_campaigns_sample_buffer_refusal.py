"""W1 refusal tests: multi-sample templates refused on fleet-assign, create-vehicle,
and fleet-campaigns/status (RUNNING transition).

Review finding W1 (review-g8-cycle1.md): two write sites outside data_processing_api.py
copy a template's collectionScheme (including signalOptions.*.maxSampleCount) into RUNNING
vehicle rows without running the lake gate or the per-car estimator.

Fix F23.2: both sites now refuse (400) any template whose
collectionScheme.signalOptions.*.maxSampleCount > 1 with the message:
  "campaigns with sample buffers above 1 are assigned through
   /api/v1/campaigns/assign, which checks the sample lake and each car's memory"

Review-g8-cycle2 C1 fix: templates use the STORED shape — a map keyed by signal ID
string with Decimal values, e.g. ``{"1": {"maxSampleCount": Decimal(2)}}``.  The
production code handles the map via ``isinstance(opts, dict)``; this test file must
exercise that branch.

A template with maxSampleCount == 1 (or no signalOptions) must still work.

The create-vehicle refusal fires at step 1b (before Stage 2a vehicle write), so the
vehicle and cert are never written.

Mutations caught (verified before marking F23.2 [x]):

  M-ASSIGN-SKIP   drop the maxSampleCount check on fleet-assign entirely:
                  ``test_assign_refuses_multi_sample_template`` fails.

  M-INLINE-SKIP   drop the maxSampleCount check on create-vehicle inline path:
                  ``test_create_vehicle_inline_refuses_multi_sample_template`` fails.

  M-THRESHOLD     change the threshold to > 2 instead of > 1:
                  both refusal tests fail (maxSampleCount=2 would be accepted).

  M-ASSIGN-DICT   drop the ``isinstance(opts, dict)`` → ``list(opts.values())``
                  branch in the helper (_max_buffer_for_scheme) so a stored map
                  iterates keys instead of values:
                  ``test_assign_refuses_multi_sample_template`` fails (key strings
                  fail ``isinstance(o, dict)``, max stays 1, refusal never fires).

  M-INLINE-DICT   same mutation on the inline create-vehicle call site:
                  ``test_create_vehicle_inline_refuses_multi_sample_template`` fails.

  M-STATUS-RUNNING  drop the RUNNING guard on fleet-campaigns/status:
                  ``test_status_route_refuses_running_buffered_campaign`` fails.

Run from modules/cms_ui/source/handlers/main_api/:
  python3 -m pytest -q test_fleet_campaigns_sample_buffer_refusal.py
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from decimal import Decimal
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
CAMPAIGN_NAME = "camp-safety"
FLEET_ID = "FLEET#ALPHA"
# Valid 17-char VIN (A-H/J-N/P-R/0-9, no I/O/Q)
VALID_VIN = "1G1FY6S07N4100001"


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


def _template_with_max_sample(msc: int) -> dict:
    """Build a template in the STORED shape: signalOptions is a map keyed by
    signal ID string, values are dicts with Decimal maxSampleCount.

    M-ASSIGN-DICT / M-INLINE-DICT: if the dict→values conversion is dropped
    in _max_buffer_for_scheme, the loop iterates the string keys ("1", "2"),
    none of which are dicts, so max stays 1 and the refusal never fires.
    """
    return {
        "campaignName": CAMPAIGN_NAME,
        "targetArn": "template",
        "status": "ACTIVE",
        "owner": "oem",
        "decoderManifestId": "cms-fleet-v3",
        "collectionScheme": {
            "signalOptions": {
                "1": {"maxSampleCount": Decimal(msc)},
                "2": {"maxSampleCount": Decimal(1)},
            }
        },
        "signalsToCollect": [],
    }


def _template_no_signal_options() -> dict:
    return {
        "campaignName": CAMPAIGN_NAME,
        "targetArn": "template",
        "status": "ACTIVE",
        "owner": "oem",
        "decoderManifestId": "cms-fleet-v3",
        "collectionScheme": {},
        "signalsToCollect": [],
    }


class FleetAssignSampleBufferTests(unittest.TestCase):
    """POST /api/v1/fleet-campaigns/assign — multi-sample refusal."""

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
        vehicles_table.scan.return_value = {"Items": [{"vin": VALID_VIN, "vehicleId": VALID_VIN, "fleetId": FLEET_ID}]}

        def mock_table(name: str):
            if "vehicle" in (name or "").lower():
                return vehicles_table
            return camp_table

        with patch.object(self.index, "dynamodb") as m:
            m.Table.side_effect = mock_table
            m.meta.client.scan.return_value = {"Count": 0}
            return self.index.handler(_assign_event(), None)

    def test_assign_refuses_multi_sample_template(self):
        """M-ASSIGN-SKIP: dropping the check lets a maxSampleCount=2 template through;
        this test fails. M-THRESHOLD: > 2 accepts 2; this test fails.
        """
        resp = self._run(_template_with_max_sample(2))
        self.assertEqual(
            resp["statusCode"], 400,
            f"fleet-assign must refuse maxSampleCount=2; got {resp.get('statusCode')}: {resp.get('body')}",
        )
        body = json.loads(resp["body"])
        self.assertIn("campaigns with sample buffers above 1", body.get("error", ""))
        self.assertIn("/api/v1/campaigns/assign", body.get("error", ""))

    def test_assign_refuses_high_max_sample_count(self):
        """maxSampleCount=3000 (the cap) is also refused."""
        resp = self._run(_template_with_max_sample(3000))
        self.assertEqual(resp["statusCode"], 400,
                         f"must refuse maxSampleCount=3000; got {resp.get('statusCode')}")

    def test_assign_allows_single_sample_template(self):
        """Buffer == 1 (or no signalOptions) must still succeed.
        Without this positive control a blanket-deny would be green.
        """
        resp = self._run(_template_with_max_sample(1))
        self.assertEqual(
            resp["statusCode"], 200,
            f"maxSampleCount=1 must not be refused; got {resp.get('statusCode')}: {resp.get('body')}",
        )

    def test_assign_allows_no_signal_options(self):
        """A template with no signalOptions key must still succeed."""
        resp = self._run(_template_no_signal_options())
        self.assertEqual(
            resp["statusCode"], 200,
            f"template with no signalOptions must not be refused; got {resp.get('statusCode')}: {resp.get('body')}",
        )

    def test_assign_refuses_before_writing_ddb(self):
        """The refusal must happen before any put_item is called.
        Without this a check that happens AFTER the write would still give 400
        but would have corrupted the table first.
        """
        camp_table = MagicMock()
        camp_table.query.return_value = {"Items": [_template_with_max_sample(2)]}
        camp_table.put_item.return_value = {}
        vehicles_table = MagicMock()
        vehicles_table.scan.return_value = {"Items": [{"vin": VALID_VIN, "vehicleId": VALID_VIN, "fleetId": FLEET_ID}]}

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


# ---------------------------------------------------------------------------
# Create-vehicle inline campaign row
# ---------------------------------------------------------------------------

def _create_vehicle_event(vin: str = VALID_VIN, campaign_ref: str = CAMPAIGN_NAME) -> dict:
    """POST /api/v1/vehicles event with a campaignTemplateRef."""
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


class CreateVehicleInlineSampleBufferTests(unittest.TestCase):
    """POST /api/v1/vehicles — inline campaign row refuses maxSampleCount > 1.

    The check fires at step 1b (after campaign template is loaded and validated,
    before Stage 2a vehicle write), so nothing is written on refusal.
    """

    def setUp(self):
        if "index" in sys.modules:
            del sys.modules["index"]
        import index
        self.index = index

    def _make_mocks(self, template_row: dict):
        """Return (vehicles_table, model_table, campaigns_table) mocks."""
        vehicles_table = MagicMock()
        vehicles_table.get_item.return_value = {}   # no duplicate
        vehicles_table.query.return_value = {"Items": []}  # vin-index: not found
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

    def _run(self, template_row: dict, vin: str = VALID_VIN) -> dict:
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
                return self.index.handler(_create_vehicle_event(vin=vin), None)

    def test_create_vehicle_inline_refuses_multi_sample_template(self):
        """M-INLINE-SKIP: dropping the check lets a maxSampleCount=2 template through;
        this test fails. M-THRESHOLD: > 2 accepts 2; this test fails.
        """
        resp = self._run(_template_with_max_sample(2))
        self.assertEqual(
            resp["statusCode"], 400,
            f"create-vehicle inline must refuse maxSampleCount=2; "
            f"got {resp.get('statusCode')}: {resp.get('body')}",
        )
        body = json.loads(resp["body"])
        self.assertIn("campaigns with sample buffers above 1", body.get("error", ""))
        self.assertIn("/api/v1/campaigns/assign", body.get("error", ""))

    def test_create_vehicle_inline_allows_single_sample_template(self):
        """Buffer == 1 must succeed: assert 201 and that the campaign put_item ran.

        M-INLINE-DICT: if the dict→values branch is dropped, a Decimal(1) map
        still passes (max stays 1), so the refusal is NOT triggered for msc=1
        — this test verifies the success path is reachable.
        A blanket 400 on all templates would be caught here (statusCode != 201).
        A missing campaign write would be caught by put_item assertion.
        """
        vehicles_table, model_table, campaigns_table = self._make_mocks(
            _template_with_max_sample(1)
        )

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
                resp = self.index.handler(_create_vehicle_event(), None)

        self.assertEqual(
            resp["statusCode"], 201,
            f"maxSampleCount=1 must succeed with 201; "
            f"got {resp.get('statusCode')}: {resp.get('body')}",
        )
        # The campaign row must have been written.
        campaigns_table.put_item.assert_called_once()

    def test_create_vehicle_inline_refuses_before_writing_vehicle(self):
        """The refusal fires at step 1b (before Stage 2a vehicle write).
        Neither the vehicles table put_item nor the campaigns put_item must be called.
        """
        vehicles_table, model_table, campaigns_table = self._make_mocks(
            _template_with_max_sample(2)
        )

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

        self.assertEqual(resp["statusCode"], 400,
                         f"must refuse maxSampleCount=2; got {resp.get('statusCode')}")
        vehicles_table.put_item.assert_not_called()
        campaigns_table.put_item.assert_not_called()


# ---------------------------------------------------------------------------
# POST /api/v1/fleet-campaigns/status — RUNNING transition refuses buffer > 1
# ---------------------------------------------------------------------------

STATUS_PATH = "/api/v1/fleet-campaigns/status"


def _status_event(campaign_id: str, new_status: str) -> dict:
    return {
        "httpMethod": "POST",
        "path": STATUS_PATH,
        "queryStringParameters": None,
        "body": json.dumps({"campaignId": campaign_id, "status": new_status}),
        "requestContext": {"authorizer": {"claims": _admin_claims()}},
    }


def _fleet_row_with_buffer(msc: int, campaign_id: str = "camp-safety-fleet:FLEET#ALPHA") -> dict:
    """A fleet-level campaign row in the stored shape."""
    return {
        "campaignId": campaign_id,
        "campaignName": CAMPAIGN_NAME,
        "targetArn": f"fleet:{FLEET_ID}",
        "status": "SUSPENDED",
        "collectionScheme": {
            "signalOptions": {
                "1": {"maxSampleCount": Decimal(msc)},
            }
        },
    }


class FleetStatusSampleBufferTests(unittest.TestCase):
    """POST /api/v1/fleet-campaigns/status — refuse RUNNING when buffer > 1.

    Scenario (W1 review-g8-cycle2):
      1. Fleet-assign a buffer-1 template (allowed).
      2. Suspend the fleet campaign.
      3. Edit the template to have buffers > 1 via data-processing.
      4. Resume via this route — must be refused.

    M-STATUS-RUNNING: drop the RUNNING guard so the buffer check never fires;
    ``test_status_route_refuses_running_buffered_campaign`` fails.
    """

    def setUp(self):
        if "index" in sys.modules:
            del sys.modules["index"]
        import index
        self.index = index

    def _run(self, row: dict, new_status: str) -> tuple:
        """Return (response, camp_table_mock)."""
        camp_table = MagicMock()
        camp_table.get_item.return_value = {"Item": row}
        camp_table.update_item.return_value = {}
        camp_table.query.return_value = {"Items": []}

        with patch.object(self.index, "dynamodb") as m:
            m.Table.return_value = camp_table
            m.meta.client.scan.return_value = {"Count": 0}
            resp = self.index.handler(
                _status_event(row["campaignId"], new_status), None
            )
        return resp, camp_table

    def test_status_route_refuses_running_buffered_campaign(self):
        """RUNNING transition with buffer > 1 must return 400 and not write.

        M-STATUS-RUNNING: if the guard is dropped the route returns 200.
        """
        row = _fleet_row_with_buffer(2)
        resp, camp_table = self._run(row, "RUNNING")

        self.assertEqual(
            resp["statusCode"], 400,
            f"status route must refuse RUNNING for buffer=2; "
            f"got {resp.get('statusCode')}: {resp.get('body')}",
        )
        body = json.loads(resp["body"])
        self.assertIn("campaigns with sample buffers above 1", body.get("error", ""))
        # No write must have happened.
        camp_table.update_item.assert_not_called()

    def test_status_route_allows_running_single_buffer_campaign(self):
        """Buffer == 1 must resume successfully.

        Without this control leg a blanket refusal would be green.
        """
        row = _fleet_row_with_buffer(1)
        resp, _camp_table = self._run(row, "RUNNING")

        self.assertEqual(
            resp["statusCode"], 200,
            f"buffer=1 must be allowed to RUNNING; "
            f"got {resp.get('statusCode')}: {resp.get('body')}",
        )

    def test_status_route_allows_suspend_even_with_buffer(self):
        """Transitioning to SUSPENDED (not RUNNING) must always be allowed."""
        row = _fleet_row_with_buffer(2)
        resp, _camp_table = self._run(row, "SUSPENDED")

        self.assertEqual(
            resp["statusCode"], 200,
            f"SUSPENDED transition must not be refused; "
            f"got {resp.get('statusCode')}: {resp.get('body')}",
        )

    def _run_with_children(self, row: dict, children: list, new_status: str) -> tuple:
        camp_table = MagicMock()
        camp_table.get_item.return_value = {"Item": row}
        camp_table.update_item.return_value = {}
        camp_table.query.return_value = {"Items": children}
        with patch.object(self.index, "dynamodb") as m:
            m.Table.return_value = camp_table
            m.meta.client.scan.return_value = {"Count": 0}
            resp = self.index.handler(_status_event(row["campaignId"], new_status), None)
        return resp, camp_table

    def test_status_route_checks_every_child_it_resumes(self):
        """review g8 cycle 3 W1: the route sets RUNNING on every row with the fleet's sourceFleetId, which includes
        a sibling fleet campaign's children. Campaign A (buffer 1) is resumed while campaign B's child is buffered.

        Control leg first: the same resume with B's child at buffer 1 succeeds and writes every row.
        Mutant M-STATUS-NAMED-ROW-ONLY (check only the named row) → the refusal leg returns 200 → this test fails.
        """
        row = _fleet_row_with_buffer(1)
        fleet = row["campaignId"].rsplit("-fleet:", 1)[1]
        child_a = dict(_fleet_row_with_buffer(1), campaignId="camp-a-vehicle:VIN1", sourceFleetId=fleet)

        child_b_ok = dict(_fleet_row_with_buffer(1), campaignId="camp-b-vehicle:VIN1", sourceFleetId=fleet)
        resp, camp_table = self._run_with_children(row, [child_a, child_b_ok], "RUNNING")
        self.assertEqual(resp["statusCode"], 200, resp.get("body"))
        self.assertEqual(camp_table.update_item.call_count, 3)

        child_b_buf = dict(_fleet_row_with_buffer(3000), campaignId="camp-b-vehicle:VIN1", sourceFleetId=fleet)
        resp, camp_table = self._run_with_children(row, [child_a, child_b_buf], "RUNNING")
        self.assertEqual(resp["statusCode"], 400, resp.get("body"))
        self.assertIn("campaigns with sample buffers above 1", json.loads(resp["body"]).get("error", ""))
        camp_table.update_item.assert_not_called()


if __name__ == "__main__":
    unittest.main()
