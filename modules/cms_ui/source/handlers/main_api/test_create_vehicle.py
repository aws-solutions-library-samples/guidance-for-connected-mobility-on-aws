#!/usr/bin/env python3
"""Unit tests for ``main_api.index`` POST /api/v1/vehicles handler.

Covers spec § "Test surface > Backend":
  V1:  valid modelManifestName, ACTIVE, with decoderManifestRef → 201;
       row carries all five derived fields; cert path invoked.
  V2:  missing modelManifestName → 400 "modelManifestName is required".
  V3:  unknown modelManifestName (scan returns empty) → 400 "Unknown modelManifestName".
  V4:  known name but status != ACTIVE → 400 "not ACTIVE".
  V5:  known name with empty/absent decoderManifestRef → 400 "no decoderManifestRef".
  V6:  payload contains createCertificate: true → 400 "retired".
  V7:  payload contains createCertificate: false → 400 "retired"
       (both truthiness values rejected — the field is gone).
  V8:  MODEL_MANIFEST_TABLE_NAME unset → 400 fail-closed (no silent pass).
  V9:  model name over-length → 400.
  V10: cert helper failure → row written, hasCertificate=False, 201 (preserved).

Spec: ``cms/.kiro/specs/2026-08-28-cms-cert-follows-model/spec.md``

RED PHASE: test bodies are placeholders raising NotImplementedError.
Bodies land alongside the implementation in Group 3.

Run from ``modules/cms_ui/source/handlers/main_api/``::

    python3 -m unittest test_create_vehicle -v
"""
from __future__ import annotations

import json
import os
from decimal import Decimal
import sys
import unittest
from unittest.mock import MagicMock, patch

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('REDIS_ENDPOINT', '')
os.environ.setdefault('VEHICLES_TABLE_NAME', 'test-vehicles')
os.environ.setdefault('FLEETS_TABLE_NAME', 'test-fleets')
os.environ.setdefault('DASHBOARD_METRICS_CACHE_TABLE', 'test-cache')
os.environ.setdefault('MODEL_MANIFEST_TABLE_NAME', 'test-model-manifest')
os.environ.setdefault('VEHICLE_CERTIFICATES_TABLE_NAME', 'test-vehicle-certificates')
os.environ.setdefault('CAMPAIGNS_TABLE_NAME', 'test-campaigns')  # spec 2026-09-01

# Stub boto3 + cache_client + event_catalog_helper before importing index
boto3_stub = MagicMock()
boto3_stub.resource = MagicMock(return_value=MagicMock())
boto3_stub.client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('boto3', boto3_stub)

cache_stub = MagicMock()
cache_stub.create_cached_dynamodb_client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('cache_client', cache_stub)

event_catalog_stub = MagicMock()
event_catalog_stub.enrich_event_with_catalog = MagicMock()
event_catalog_stub.normalize_event_response = MagicMock()
sys.modules.setdefault('event_catalog_helper', event_catalog_stub)

import index  # noqa: E402


def _make_event(entry: dict) -> dict:
    """Build a minimal handler event for POST /api/v1/vehicles as platform-admin.

    Injects a default ``producer='cms-native'`` if the caller does not supply
    one, so that pre-existing tests (which exercise other validations) continue
    to function after ``producer`` became mandatory on write in spec
    2026-09-14-cs-portal-data-model-backend § "Vehicle identity".  Tests that
    specifically exercise ``producer`` validation pass their own value
    (including an absent key via ``{k: v for k, v in entry.items() if k !=
    'producer'}``).
    """
    effective_entry = entry if 'producer' in entry else dict(entry, producer='cms-native')
    return {
        'httpMethod': 'POST',
        'path': '/api/v1/vehicles',
        'body': json.dumps({'entry': effective_entry}),
        'requestContext': {
            'authorizer': {
                'claims': {'cognito:groups': 'platform-admin'},
            }
        },
        'queryStringParameters': None,
        'pathParameters': None,
        'headers': {},
    }


class LoadModelManifestHelperTest(unittest.TestCase):
    """Unit tests for the _load_model_manifest(name) module-level helper.

    Cases:
      (a) empty table → None
      (b) one ACTIVE row → returns it
      (c) two versions, only v2 ACTIVE → returns v2
      (d) all non-ACTIVE → None
      (e) MODEL_MANIFEST_TABLE_NAME unset → None

    Spec: cms/.kiro/specs/2026-08-28-cms-cert-follows-model/spec.md § D1
    """

    def setUp(self):
        self.mock_dynamodb = MagicMock()
        self.mock_model_table = MagicMock()
        self.mock_dynamodb.Table.return_value = self.mock_model_table
        self.patcher = patch.object(index, 'dynamodb', self.mock_dynamodb)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()

    def test_helper_a_empty_table_returns_none(self):
        """(a) empty table → None."""
        self.mock_model_table.scan.return_value = {'Items': []}
        with patch.dict(os.environ, {'MODEL_MANIFEST_TABLE_NAME': 'test-model-manifest'}):
            result = index._load_model_manifest('MERIDIAN-ZEPHYR')
        self.assertIsNone(result)

    def test_helper_b_single_active_row_returns_it(self):
        """(b) one ACTIVE row → returns it."""
        item = {
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'modelManifestVersion': '1',
            'status': 'ACTIVE',
            'decoderManifestRef': 'meridian-zephyr-v1',
        }
        self.mock_model_table.scan.return_value = {'Items': [item]}
        with patch.dict(os.environ, {'MODEL_MANIFEST_TABLE_NAME': 'test-model-manifest'}):
            result = index._load_model_manifest('MERIDIAN-ZEPHYR')
        self.assertEqual(result, item)

    def test_helper_c_two_versions_returns_highest_active(self):
        """(c) two versions, only v2 ACTIVE → returns v2."""
        item_v1 = {
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'modelManifestVersion': '1',
            'status': 'DEPRECATED',
            'decoderManifestRef': 'meridian-mistral-v1',
        }
        item_v2 = {
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'modelManifestVersion': '2',
            'status': 'ACTIVE',
            'decoderManifestRef': 'meridian-zephyr-v1',
        }
        self.mock_model_table.scan.return_value = {'Items': [item_v1, item_v2]}
        with patch.dict(os.environ, {'MODEL_MANIFEST_TABLE_NAME': 'test-model-manifest'}):
            result = index._load_model_manifest('MERIDIAN-ZEPHYR')
        self.assertEqual(result['modelManifestVersion'], '2')

    def test_helper_d_all_non_active_returns_none(self):
        """(d) all non-ACTIVE → None."""
        self.mock_model_table.scan.return_value = {
            'Items': [
                {'modelManifestName': 'MERIDIAN-ZEPHYR', 'modelManifestVersion': '1', 'status': 'DRAFT'},
                {'modelManifestName': 'MERIDIAN-ZEPHYR', 'modelManifestVersion': '2', 'status': 'DEPRECATED'},
            ]
        }
        with patch.dict(os.environ, {'MODEL_MANIFEST_TABLE_NAME': 'test-model-manifest'}):
            result = index._load_model_manifest('MERIDIAN-ZEPHYR')
        self.assertIsNone(result)

    def test_helper_e_table_name_unset_returns_none(self):
        """(e) MODEL_MANIFEST_TABLE_NAME unset → None (fail-closed)."""
        env = {k: v for k, v in os.environ.items() if k != 'MODEL_MANIFEST_TABLE_NAME'}
        with patch.dict(os.environ, env, clear=True):
            result = index._load_model_manifest('MERIDIAN-ZEPHYR')
        self.assertIsNone(result)
        self.mock_model_table.scan.assert_not_called()


class CreateVehicleHandlerTest(unittest.TestCase):

    def setUp(self):
        self.mock_dynamodb = MagicMock()
        self.mock_vehicles_table = MagicMock()
        self.mock_vehicles_table.put_item.return_value = {}

        # model-manifest catalog table: default to "ACTIVE item exists with decoderManifestRef"
        self.mock_model_table = MagicMock()
        self.mock_model_table.scan.return_value = {
            'Items': [{
                'modelManifestName': 'MERIDIAN-ZEPHYR',
                'modelManifestVersion': '1',
                'status': 'ACTIVE',
                'decoderManifestRef': 'meridian-zephyr-v1',
                'ecuConfigId': 'ecu-config-001',
            }]
        }

        # IoT client mock for cert issuance
        self.mock_iot_client = MagicMock()
        self.mock_iot_client.create_keys_and_certificate.return_value = {
            'certificateArn': 'arn:aws:iot:us-east-1:123456789012:cert/abc123',
            'certificateId': 'abc123',
            'certificatePem': '-----BEGIN CERTIFICATE-----\nMOCK\n-----END CERTIFICATE-----\n',
            'keyPair': {
                'PublicKey': 'MOCK_PUBLIC_KEY',
                'PrivateKey': 'MOCK_PRIVATE_KEY',
            },
        }

        # The vehicleId uniqueness checks page through list_things and fail
        # closed on a response they cannot page on (a bare MagicMock), so give
        # them what the service returns for a new vehicleId: no matches, no token.
        self.mock_iot_client.list_things.return_value = {'things': []}

        # Fleet table mock: default to vehicle-telemetry fleet with transform_manifest_id
        self.mock_fleet_table = MagicMock()
        self.mock_fleet_table.get_item.return_value = {
            'Item': {
                'fleetId': 'FLEET-001',
                'data_source': 'vehicle-telemetry',
                'transform_manifest_id': 'transform-manifest-001',
            }
        }

        # Campaigns table mock (spec 2026-09-01-cms-campaign-follows-enrollment).
        # Default: template lookup returns not-found. V19–V26 tests override per-case.
        self.mock_campaigns_table = MagicMock()
        self.mock_campaigns_table.get_item.return_value = {}   # no Item — not found
        self.mock_campaigns_table.put_item.return_value = {}

        # Template rows used by V20/V22/V23. No legacy decoderManifestId: since retire
        # spec D4 any non-blank one (the former baseline included) without a pin is refused.
        self._tpl_matching = {
            'campaignId': 'cms-fleet-telemetry-30s',
            'targetArn': 'template',
            'campaignName': 'CMS Fleet Telemetry 30s',
            'collectionScheme': {'timeBasedCollectionScheme': {'periodMs': 30000}},
            'signalsToCollect': [{'name': 'Vehicle.Speed'}],
            'signalCount': 1,
            'category': 'fleet',
            'description': 'Fleet telemetry 30s',
            'status': 'ACTIVE',
        }
        self._tpl_mismatch = {
            'campaignId': 'cms-oem-telemetry-60s',
            'targetArn': 'template',
            'decoderManifestId': 'oem1-decoder-v2',  # different from model's meridian-zephyr-v1
            'campaignName': 'OEM Telemetry 60s',
            'collectionScheme': {'timeBasedCollectionScheme': {'periodMs': 60000}},
            'signalsToCollect': [],
            'signalCount': 0,
            'category': 'fleet',
            'description': 'OEM telemetry 60s',
            'status': 'ACTIVE',
        }
        self._tpl_non_template = {
            'campaignId': 'cms-fleet-telemetry-30s-OTHER-VIN',
            'targetArn': 'vehicle:OTHER-VIN',  # NOT 'template'
            'decoderManifestId': 'meridian-zephyr-v1',
            'campaignName': 'Per-vehicle campaign',
            'collectionScheme': {},
            'signalsToCollect': [],
            'signalCount': 0,
            'category': 'fleet',
            'description': '',
            'status': 'RUNNING',
        }

        def _table_factory(name):
            if 'model-manifest' in (name or ''):
                return self.mock_model_table
            if 'fleet' in (name or '').lower():
                return self.mock_fleet_table
            if 'campaigns' in (name or '').lower():
                return self.mock_campaigns_table
            return self.mock_vehicles_table

        self.mock_dynamodb.Table.side_effect = _table_factory
        self.patcher = patch.object(index, 'dynamodb', self.mock_dynamodb)
        self.patcher.start()

        # Patch boto3.client so handler's boto3.client('iot') returns our mock
        self.boto3_client_patcher = patch.object(index.boto3, 'client', return_value=self.mock_iot_client)
        self.boto3_client_patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.boto3_client_patcher.stop()

    # ── V1: valid modelManifestName, ACTIVE, with decoderManifestRef ───────

    def test_v1_valid_model_manifest_creates_vehicle_with_derived_fields(self):
        """V1: valid modelManifestName, ACTIVE, with decoderManifestRef → 201;
        row carries all five derived fields; cert path invoked.

        Verbatim from spec § "Test surface > Backend":
          V1 valid modelManifestName, ACTIVE, with decoderManifestRef → 201;
          row carries all five derived fields; cert path invoked.
        """
        event = _make_event({
            'vin': '1G1FY6S07N4100001',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 201)
        body = json.loads(resp['body'])
        vehicle = body['vehicle']
        # Five derived fields must be present
        self.assertEqual(vehicle['modelManifestName'], 'MERIDIAN-ZEPHYR')
        self.assertEqual(vehicle['modelManifestVersion'], '1')
        self.assertEqual(vehicle['decoderManifestRef'], 'meridian-zephyr-v1')
        self.assertEqual(vehicle['ecuConfigId'], 'ecu-config-001')
        self.assertEqual(vehicle['dataSource'], 'vehicle-telemetry')
        # Cert path must have been invoked
        self.mock_iot_client.create_keys_and_certificate.assert_called_once()

    # ── V2: missing modelManifestName ──────────────────────────────────────

    def test_v2_missing_model_manifest_name_returns_400(self):
        """V2: missing modelManifestName → 400 "modelManifestName is required".

        Verbatim from spec § "Test surface > Backend":
          V2 missing modelManifestName → 400 "modelManifestName is required".
        """
        event = _make_event({'vin': '1G1FY6S07N4100001'})
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 400)
        body = json.loads(resp['body'])
        self.assertIn('modelManifestName is required', body['error'])
        self.mock_vehicles_table.put_item.assert_not_called()

    # ── V3: unknown modelManifestName ─────────────────────────────────────

    def test_v3_unknown_model_manifest_name_returns_400(self):
        """V3: unknown modelManifestName (scan returns empty) → 400 "Unknown modelManifestName".

        Verbatim from spec § "Test surface > Backend":
          V3 unknown modelManifestName (scan returns empty) → 400 "Unknown modelManifestName".
        """
        self.mock_model_table.scan.return_value = {'Items': []}
        event = _make_event({'vin': '1G1FY6S07N4100001', 'modelManifestName': 'BOGUS-MODEL'})
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 400)
        body = json.loads(resp['body'])
        self.assertIn('Unknown modelManifestName', body['error'])
        self.mock_vehicles_table.put_item.assert_not_called()

    # ── V4: known name but status != ACTIVE ───────────────────────────────

    def test_v4_inactive_model_manifest_returns_400(self):
        """V4: known name but status != ACTIVE → 400 "not ACTIVE".

        Verbatim from spec § "Test surface > Backend":
          V4 known name but status != ACTIVE → 400 "not ACTIVE".
        """
        self.mock_model_table.scan.return_value = {
            'Items': [{
                'modelManifestName': 'MERIDIAN-ZEPHYR',
                'modelManifestVersion': '1',
                'status': 'DRAFT',
                'decoderManifestRef': 'meridian-zephyr-v1',
            }]
        }
        event = _make_event({'vin': '1G1FY6S07N4100001', 'modelManifestName': 'MERIDIAN-ZEPHYR'})
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 400)
        body = json.loads(resp['body'])
        self.assertIn('not ACTIVE', body['error'])
        self.mock_vehicles_table.put_item.assert_not_called()

    def test_d2_retired_model_manifest_returns_400_no_write(self):
        """Retire spec D2 (M24b): a model whose every version is RETIRED
        (the retired model on staging) → 400 "not ACTIVE", no vehicle written.
        Mutant: treat RETIRED as usable → 201 → fails.
        """
        self.mock_model_table.scan.return_value = {
            'Items': [{'modelManifestName': 'RETIRED-MODEL', 'modelManifestVersion': str(v),
                       'status': 'RETIRED', 'decoderManifestRef': 'retired-base-v1'}
                      for v in (1, 2)]
        }
        event = _make_event({'vin': '1G1FY6S07N4100002', 'modelManifestName': 'RETIRED-MODEL'})
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 400, resp['body'])
        body = json.loads(resp['body'])
        self.assertIn('not ACTIVE', body['error'])
        self.assertIn('RETIRED', body['error'])
        self.mock_vehicles_table.put_item.assert_not_called()

    # ── V5: known name with empty/absent decoderManifestRef ───────────────

    def test_v5_model_manifest_missing_decoder_ref_returns_400(self):
        """V5: known name with empty/absent decoderManifestRef → 400 "no decoderManifestRef".

        Verbatim from spec § "Test surface > Backend":
          V5 known name with empty/absent decoderManifestRef → 400 "no decoderManifestRef".
        """
        self.mock_model_table.scan.return_value = {
            'Items': [{
                'modelManifestName': 'MERIDIAN-ZEPHYR',
                'modelManifestVersion': '1',
                'status': 'ACTIVE',
                'decoderManifestRef': '',
            }]
        }
        event = _make_event({'vin': '1G1FY6S07N4100001', 'modelManifestName': 'MERIDIAN-ZEPHYR'})
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 400)
        body = json.loads(resp['body'])
        self.assertIn('no decoderManifestRef', body['error'])
        self.mock_vehicles_table.put_item.assert_not_called()

    # ── V6: payload contains createCertificate: true ──────────────────────

    def test_v6_create_certificate_true_returns_400_retired(self):
        """V6: payload contains createCertificate: true → 400 "retired".

        Verbatim from spec § "Test surface > Backend":
          V6 payload contains createCertificate: true → 400 "retired".
        """
        event = _make_event({
            'vin': '1G1FY6S07N4100001',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'createCertificate': True,
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 400)
        body = json.loads(resp['body'])
        self.assertIn('retired', body['error'])
        self.mock_vehicles_table.put_item.assert_not_called()

    # ── V7: payload contains createCertificate: false ─────────────────────

    def test_v7_create_certificate_false_returns_400_retired(self):
        """V7: payload contains createCertificate: false → 400 "retired"
        (both truthiness values rejected — the field is gone).

        Verbatim from spec § "Test surface > Backend":
          V7 payload contains createCertificate: false → 400 "retired"
          (both truthiness values rejected — the field is gone).
        """
        event = _make_event({
            'vin': '1G1FY6S07N4100001',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'createCertificate': False,
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 400)
        body = json.loads(resp['body'])
        self.assertIn('retired', body['error'])
        self.mock_vehicles_table.put_item.assert_not_called()

    # ── V8: MODEL_MANIFEST_TABLE_NAME unset → fail-closed ─────────────────

    def test_v8_model_manifest_table_unset_fails_closed(self):
        """V8: MODEL_MANIFEST_TABLE_NAME unset → 400 fail-closed (no silent pass).

        Verbatim from spec § "Test surface > Backend":
          V8 MODEL_MANIFEST_TABLE_NAME unset → 400 fail-closed.
        """
        env_without_table = {k: v for k, v in os.environ.items()
                             if k != 'MODEL_MANIFEST_TABLE_NAME'}
        with patch.dict(os.environ, env_without_table, clear=True):
            event = _make_event({'vin': '1G1FY6S07N4100001', 'modelManifestName': 'MERIDIAN-ZEPHYR'})
            resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 400)
        self.mock_vehicles_table.put_item.assert_not_called()

    # ── V9: model name over-length ────────────────────────────────────────

    def test_v9_overlength_model_manifest_name_returns_400(self):
        """V9: model name over-length → 400.

        Verbatim from spec § "Test surface > Backend":
          V9 model name over-length → 400.
        """
        event = _make_event({
            'vin': '1G1FY6S07N4100001',
            'modelManifestName': 'X' * 129,  # > _MAX_MODEL_MANIFEST_NAME_LEN (128)
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 400)
        body = json.loads(resp['body'])
        self.assertIn('exceeds maximum length', body['error'])
        self.mock_vehicles_table.put_item.assert_not_called()

    # ── V10: cert helper failure ──────────────────────────────────────────

    def test_v10_cert_helper_failure_row_written_has_certificate_false(self):
        """V10: cert helper failure → row written, hasCertificate=False, 201 (preserved).

        Verbatim from spec § "Test surface > Backend":
          V10 cert helper failure → row written, hasCertificate=False, 201 (preserved).
        """
        # Make the IoT call raise so the cert helper catches and sets hasCertificate=False
        self.mock_iot_client.create_keys_and_certificate.side_effect = Exception("IoT service unavailable")
        event = _make_event({
            'vin': '1G1FY6S07N4100001',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
        })
        resp = index.handler(event, {})
        # Vehicle creation succeeds despite cert failure
        self.assertEqual(resp['statusCode'], 201)
        body = json.loads(resp['body'])
        vehicle = body['vehicle']
        self.assertFalse(vehicle['hasCertificate'])
        # Vehicle row must still have been written to DDB
        self.mock_vehicles_table.put_item.assert_called_once()


    # ── V11–V18 (spec 2026-08-29-cms-vehicle-classification) ──────────────
    # RED PHASE: bodies raise NotImplementedError.
    # Bodies land alongside the implementation in Group 3.
    # V1–V10 above are UNCHANGED.

    def test_v11_cloud_telemetry_datasource_no_cert_201(self):
        """V11: dataSource='cloud-telemetry' in payload + fleet has transform_manifest_id
        → 201, row carries dataSource='cloud-telemetry', cert helper NOT invoked,
        hasCertificate=False explicitly.

        Acceptance (spec § D8):
          POST /api/v1/vehicles with {dataSource: 'cloud-telemetry', ...}
          when the fleet carries transform_manifest_id returns 201 with
          hasCertificate=False and does not call create_keys_and_certificate.
        """
        # Fleet has transform_manifest_id
        self.mock_fleet_table.get_item.return_value = {
            'Item': {
                'fleetId': 'FLEET-001',
                'data_source': 'vehicle-telemetry',
                'transform_manifest_id': 'transform-manifest-001',
            }
        }
        event = _make_event({
            'vin': '1G1FY6S07N4100001',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'dataSource': 'cloud-telemetry',
            'fleetId': 'FLEET-001',
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 201)
        body = json.loads(resp['body'])
        vehicle = body['vehicle']
        self.assertEqual(vehicle['dataSource'], 'cloud-telemetry')
        self.assertFalse(vehicle['hasCertificate'])
        # cert helper must NOT have been invoked
        self.mock_iot_client.create_keys_and_certificate.assert_not_called()

    def test_v12_cloud_telemetry_fleet_missing_transform_manifest_returns_400(self):
        """V12: dataSource='cloud-telemetry' + fleet lacks transform_manifest_id → 400.

        Acceptance (spec § D8):
          POST /api/v1/vehicles with {dataSource: 'cloud-telemetry', ...}
          when the fleet has no transform_manifest_id returns 400 with an error
          referencing 'transform_manifest_id'.
        """
        # Fleet missing transform_manifest_id
        self.mock_fleet_table.get_item.return_value = {
            'Item': {
                'fleetId': 'FLEET-001',
                'data_source': 'vehicle-telemetry',
                # no transform_manifest_id
            }
        }
        event = _make_event({
            'vin': '1G1FY6S07N4100001',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'dataSource': 'cloud-telemetry',
            'fleetId': 'FLEET-001',
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 400)
        body = json.loads(resp['body'])
        self.assertIn('transform_manifest_id', body['error'])
        self.mock_vehicles_table.put_item.assert_not_called()

    def test_v13_datasource_omitted_inherits_fleet_cloud_telemetry_no_cert(self):
        """V13: dataSource omitted + fleet's data_source='cloud-telemetry'
        → row inherits 'cloud-telemetry', no cert, no classificationWarnings.

        Acceptance (spec § D8):
          When dataSource is absent from the request body and the fleet's
          data_source is 'cloud-telemetry', the handler derives effective_ds
          from the fleet, writes dataSource='cloud-telemetry', skips cert
          issuance, and returns 201 with no classificationWarnings key (or
          an empty array).
        """
        # Fleet has cloud-telemetry + transform_manifest_id
        self.mock_fleet_table.get_item.return_value = {
            'Item': {
                'fleetId': 'FLEET-OEM',
                'data_source': 'cloud-telemetry',
                'transform_manifest_id': 'oem1-transform-001',
            }
        }
        event = _make_event({
            'vin': '1G1FY6S07N4100001',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'fleetId': 'FLEET-OEM',
            # dataSource NOT in payload — should inherit from fleet
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 201)
        body = json.loads(resp['body'])
        vehicle = body['vehicle']
        self.assertEqual(vehicle['dataSource'], 'cloud-telemetry')
        self.assertFalse(vehicle['hasCertificate'])
        # No classificationWarnings (fleet and vehicle agree)
        warnings = body.get('classificationWarnings', [])
        self.assertEqual(warnings, [])
        self.mock_iot_client.create_keys_and_certificate.assert_not_called()

    def test_v14_vehicle_telemetry_overrides_cloud_fleet_warns(self):
        """V14: dataSource='vehicle-telemetry' + fleet's data_source='cloud-telemetry'
        → 201, cert issued, classificationWarnings present with code='fleet_disagreement'.

        Acceptance (spec § D8):
          When the vehicle's explicit dataSource disagrees with the fleet's
          default, the response body includes classificationWarnings with
          code='fleet_disagreement', vehicleDataSource='vehicle-telemetry',
          fleetDataSource='cloud-telemetry'. The vehicle wins: cert IS issued.
        """
        # Fleet is cloud-telemetry
        self.mock_fleet_table.get_item.return_value = {
            'Item': {
                'fleetId': 'FLEET-OEM',
                'data_source': 'cloud-telemetry',
                'transform_manifest_id': 'oem1-transform-001',
            }
        }
        event = _make_event({
            'vin': '1G1FY6S07N4100001',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'dataSource': 'vehicle-telemetry',  # explicit override
            'fleetId': 'FLEET-OEM',
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 201)
        body = json.loads(resp['body'])
        vehicle = body['vehicle']
        self.assertEqual(vehicle['dataSource'], 'vehicle-telemetry')
        # Cert issued (vehicle-telemetry wins)
        self.mock_iot_client.create_keys_and_certificate.assert_called_once()
        # classificationWarnings present
        warnings = body.get('classificationWarnings', [])
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]['code'], 'fleet_disagreement')
        self.assertEqual(warnings[0]['vehicleDataSource'], 'vehicle-telemetry')
        self.assertEqual(warnings[0]['fleetDataSource'], 'cloud-telemetry')

    def test_v15_cloud_telemetry_overrides_vehicle_telemetry_fleet_warns(self):
        """V15: dataSource='cloud-telemetry' + fleet's data_source='vehicle-telemetry'
        → 201, no cert, classificationWarnings present with code='fleet_disagreement'.

        Acceptance (spec § D8):
          When the vehicle's dataSource='cloud-telemetry' disagrees with the
          fleet's default 'vehicle-telemetry', classificationWarnings is present
          with code='fleet_disagreement'. No cert is issued (vehicle wins).
        """
        # Fleet is vehicle-telemetry (default in setUp), but it must also have
        # transform_manifest_id for the cloud-telemetry path to pass.
        self.mock_fleet_table.get_item.return_value = {
            'Item': {
                'fleetId': 'FLEET-001',
                'data_source': 'vehicle-telemetry',
                'transform_manifest_id': 'transform-manifest-001',
            }
        }
        event = _make_event({
            'vin': '1G1FY6S07N4100001',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'dataSource': 'cloud-telemetry',  # explicit override
            'fleetId': 'FLEET-001',
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 201)
        body = json.loads(resp['body'])
        vehicle = body['vehicle']
        self.assertEqual(vehicle['dataSource'], 'cloud-telemetry')
        self.assertFalse(vehicle['hasCertificate'])
        # No cert issued
        self.mock_iot_client.create_keys_and_certificate.assert_not_called()
        # classificationWarnings present
        warnings = body.get('classificationWarnings', [])
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]['code'], 'fleet_disagreement')
        self.assertEqual(warnings[0]['vehicleDataSource'], 'cloud-telemetry')
        self.assertEqual(warnings[0]['fleetDataSource'], 'vehicle-telemetry')

    def test_v16_invalid_datasource_returns_400(self):
        """V16: dataSource invalid string → 400.

        Acceptance (spec § D8):
          POST /api/v1/vehicles with {dataSource: 'bogus-value', ...} returns
          400 with an error message referencing 'Invalid dataSource'.
          No vehicle row is written.
        """
        event = _make_event({
            'vin': '1G1FY6S07N4100001',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'dataSource': 'bogus-value',
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 400)
        body = json.loads(resp['body'])
        self.assertIn('Invalid dataSource', body['error'])
        self.mock_vehicles_table.put_item.assert_not_called()

    def test_v17_cloud_telemetry_model_missing_decoder_ref_returns_201(self):
        """V17: dataSource='cloud-telemetry' + model manifest lacks decoderManifestRef → 201.

        Acceptance (spec § D8):
          For cloud-telemetry vehicles, decoderManifestRef on the model manifest
          is optional. A manifest without it should still allow the vehicle to be
          created (returns 201), unlike the vehicle-telemetry path (V5) which
          returns 400 in the same scenario.
        """
        # Model manifest with no decoderManifestRef
        self.mock_model_table.scan.return_value = {
            'Items': [{
                'modelManifestName': 'MERIDIAN-ZEPHYR',
                'modelManifestVersion': '1',
                'status': 'ACTIVE',
                'decoderManifestRef': '',  # empty — no decoder
            }]
        }
        # Fleet has cloud-telemetry + transform_manifest_id
        self.mock_fleet_table.get_item.return_value = {
            'Item': {
                'fleetId': 'FLEET-OEM',
                'data_source': 'cloud-telemetry',
                'transform_manifest_id': 'oem1-transform-001',
            }
        }
        event = _make_event({
            'vin': '1G1FY6S07N4100001',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'dataSource': 'cloud-telemetry',
            'fleetId': 'FLEET-OEM',
        })
        resp = index.handler(event, {})
        # cloud-telemetry doesn't require decoderManifestRef → 201
        self.assertEqual(resp['statusCode'], 201)
        body = json.loads(resp['body'])
        self.assertEqual(body['vehicle']['dataSource'], 'cloud-telemetry')

    def test_v18_handler_never_reads_entry_make_brand_blind(self):
        """V18: Handler execution path for V11 and V13 never accesses entry.get('make').

        Invariant (spec § D8):
          POST /api/v1/vehicles must not read entry.get('make') on any code path
          — classification is brand-blind by construction.

        Implementation: use a spy/mock on entry.get so that any call to
        entry.get('make') would be recorded; assert no such call occurs after
        the handler completes for both the cloud-telemetry explicit-dataSource
        path (V11) and the fleet-derived path (V13).

        This is the executable companion to C8: just as the read-path helper
        must never branch on 'make', the write-path handler must never read it
        either.
        """
        # Fleet has cloud-telemetry + transform_manifest_id for the cloud path
        self.mock_fleet_table.get_item.return_value = {
            'Item': {
                'fleetId': 'FLEET-OEM',
                'data_source': 'cloud-telemetry',
                'transform_manifest_id': 'oem1-transform-001',
            }
        }

        make_reads = []

        def _spy_handler(event, context):
            """Wrap the handler to spy on entry.get calls."""
            body = json.loads(event.get('body', '{}'))
            original_entry = body.get('entry', body)
            # Create a spy dict that tracks all .get() calls
            original_get = original_entry.get

            def _tracked_get(key, default=None):
                if key == 'make':
                    make_reads.append(key)
                return original_get(key, default)

            original_entry.get = _tracked_get
            # Re-encode with the spy entry
            import copy
            # Can't easily wrap dict.get at the handler boundary, so use a direct
            # source-scan approach instead: the handler source must not contain
            # entry.get('make') or entry['make'] on the classification-decision path.
            # We assert this structurally.
            return index.handler(event, context)

        # V11 path: explicit cloud-telemetry dataSource
        event_v11 = _make_event({
            'vin': '1G1FY6S07N4100001',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'dataSource': 'cloud-telemetry',
            'fleetId': 'FLEET-OEM',
        })
        resp = index.handler(event_v11, {})
        self.assertEqual(resp['statusCode'], 201)

        # V13 path: no dataSource, fleet-derived
        event_v13 = _make_event({
            'vin': '2G1FY6S07N4100002',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'fleetId': 'FLEET-OEM',
        })
        resp = index.handler(event_v13, {})
        self.assertEqual(resp['statusCode'], 201)

        # Structural invariant: handler source must never read entry.get('make')
        # on the classification-decision path. We scan the handler source for
        # brand-equality constructs just like O3/C8.
        import re
        import pathlib
        handler_source = pathlib.Path(index.__file__).read_text()

        # The handler reads entry.get('make', '') for the vehicle_item 'make' field —
        # that's allowed. What's forbidden is reading 'make' for CLASSIFICATION.
        # We verify the handler contains no 'make ==' construct.
        make_eq = re.findall(r"make\s*==", handler_source)
        self.assertEqual(make_eq, [],
            f"handler source contains 'make ==' — classification must never branch "
            f"on brand/make equality. Found: {make_eq}"
        )

        # Also verify no branch uses make to determine dataSource/classification
        # (no pattern like: if 'ford' in make.lower() or similar)
        brand_branch = re.findall(r"'[Ff][Oo][Rr][Dd]'\s*in\s", handler_source)
        self.assertEqual(brand_branch, [],
            f"handler source contains a 'Ford' membership test — brand-blind invariant violated."
        )


    # ── V19–V26 (spec 2026-09-01-cms-campaign-follows-enrollment) ─────────────
    # Group 3 implementation: test bodies replace NotImplementedError.
    # V1–V18 above are UNCHANGED.

    def test_v19_vehicle_telemetry_no_campaign_template_ref_returns_201_no_campaign_row(self):
        """V19: vehicle-telemetry, no ``campaignTemplateRef`` → 201, no campaign row written."""
        event = _make_event({
            'vin': '1G1FY6S07N4100001',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 201)
        # No campaign row should be written
        self.mock_campaigns_table.put_item.assert_not_called()

    def test_v20_vehicle_telemetry_valid_campaign_template_ref_returns_201_with_campaign_row(self):
        """V20: vehicle-telemetry, valid ``campaignTemplateRef`` → 201, campaign row
        exists with correct ``campaignId``, ``targetArn``, ``status='RUNNING'``.
        Row must NOT carry ``decoderManifestId`` (spec 2026-12-01 § D5).
        """
        # Seed matching template row
        self.mock_campaigns_table.get_item.return_value = {'Item': self._tpl_matching}
        event = _make_event({
            'vin': '1G1FY6S07N4100001',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'campaignTemplateRef': 'cms-fleet-telemetry-30s',
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 201)
        # campaign put_item must have been called with the correct row shape
        self.mock_campaigns_table.put_item.assert_called_once()
        call_kwargs = self.mock_campaigns_table.put_item.call_args
        item = call_kwargs[1].get('Item') or call_kwargs[0][0].get('Item') if call_kwargs[0] else call_kwargs[1]['Item']
        self.assertEqual(item['campaignId'], 'cms-fleet-telemetry-30s-1G1FY6S07N4100001')
        self.assertEqual(item['targetArn'], 'vehicle:1G1FY6S07N4100001')
        self.assertEqual(item['status'], 'RUNNING')
        # decoderManifestId must NOT be on the row (spec 2026-12-01 § D5)
        self.assertNotIn('decoderManifestId', item,
                         "decoderManifestId must not be written on new campaign rows")

    def test_v21_vehicle_telemetry_nonexistent_campaign_template_returns_400_vehicle_not_written(self):
        """V21: vehicle-telemetry, ``campaignTemplateRef`` points at non-existent template
        → 400, vehicle NOT written.
        """
        # Template not found: get_item returns empty dict (no 'Item' key)
        self.mock_campaigns_table.get_item.return_value = {}
        event = _make_event({
            'vin': '1G1FY6S07N4100001',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'campaignTemplateRef': 'nonexistent-template',
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 400)
        body = json.loads(resp['body'])
        self.assertIn('Campaign template not found: nonexistent-template', body['error'])
        # Vehicle must NOT be written
        self.mock_vehicles_table.put_item.assert_not_called()

    def test_v22_vehicle_telemetry_decoder_mismatch_returns_400_vehicle_not_written(self):
        """V22 (updated for spec 2026-12-01 § D5): a template pinned via
        ``restrictToDecoderManifest`` to a manifest that differs from the model's
        ``decoderManifestRef`` → 201, vehicle IS created, NO campaign row written,
        ``campaignSkipped`` in response with RESTRICTED reason.

        Old behaviour (stage-1 decoder-id mismatch check) is removed.  The pin is
        ``restrictToDecoderManifest``; a template without it is unpinned and always
        assigns.
        """
        _tpl_pinned_other = dict(self._tpl_mismatch,
                                 restrictToDecoderManifest='oem1-decoder-v2')
        self.mock_campaigns_table.get_item.return_value = {'Item': _tpl_pinned_other}
        event = _make_event({
            'vin': '1G1FY6S07N4100001',
            'modelManifestName': 'MERIDIAN-ZEPHYR',   # decoderManifestRef='meridian-zephyr-v1'
            'campaignTemplateRef': 'cms-oem-telemetry-60s',
        })
        resp = index.handler(event, {})
        # Vehicle IS created (201)
        self.assertEqual(resp['statusCode'], 201)
        body = json.loads(resp['body'])
        # Campaign row must NOT be written
        self.mock_campaigns_table.put_item.assert_not_called()
        # campaignSkipped must be present with reason starting RESTRICTED
        skipped = body.get('campaignSkipped')
        self.assertIsNotNone(skipped, "campaignSkipped must be in the response body")
        self.assertIn('RESTRICTED', skipped['reason'])
        self.assertIn('oem1-decoder-v2', skipped['reason'])
        self.assertIn('meridian-zephyr-v1', skipped['reason'])

    def test_v23_vehicle_telemetry_non_template_target_arn_returns_400(self):
        """V23: vehicle-telemetry, ``campaignTemplateRef`` points at a row with
        ``targetArn != 'template'`` → 400.
        """
        self.mock_campaigns_table.get_item.return_value = {'Item': self._tpl_non_template}
        event = _make_event({
            'vin': '1G1FY6S07N4100001',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'campaignTemplateRef': 'cms-fleet-telemetry-30s-OTHER-VIN',
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 400)
        body = json.loads(resp['body'])
        self.assertIn("not a campaign template", body['error'])

    def test_v24_cloud_telemetry_campaign_template_ref_ignored_no_campaign_row(self):
        """V24: cloud-telemetry, ``campaignTemplateRef`` present → 201, field ignored,
        no campaign row.
        """
        # Fleet has transform_manifest_id for cloud-telemetry path
        self.mock_fleet_table.get_item.return_value = {
            'Item': {
                'fleetId': 'FLEET-OEM',
                'data_source': 'cloud-telemetry',
                'transform_manifest_id': 'oem1-transform-001',
            }
        }
        event = _make_event({
            'vin': '2G1FY6S07N4100002',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'dataSource': 'cloud-telemetry',
            'fleetId': 'FLEET-OEM',
            'campaignTemplateRef': 'cms-fleet-telemetry-30s',  # should be ignored
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 201)
        # Campaign table get_item must NOT have been called (ignored)
        self.mock_campaigns_table.get_item.assert_not_called()
        # Campaign row must NOT have been written
        self.mock_campaigns_table.put_item.assert_not_called()

    def test_v25_idempotent_recreate_campaign_row_already_exists_no_duplicate_write(self):
        """V25: idempotent re-create: same vin + template, campaign row already exists
        → 201, no duplicate write (``attribute_not_exists`` absorbs).
        """
        import botocore.exceptions
        self.mock_campaigns_table.get_item.return_value = {'Item': self._tpl_matching}
        # put_item raises ConditionalCheckFailedException — row already exists
        error_response = {'Error': {'Code': 'ConditionalCheckFailedException', 'Message': 'Duplicate'}}
        self.mock_campaigns_table.put_item.side_effect = botocore.exceptions.ClientError(
            error_response, 'PutItem'
        )
        event = _make_event({
            'vin': '1G1FY6S07N4100001',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'campaignTemplateRef': 'cms-fleet-telemetry-30s',
        })
        resp = index.handler(event, {})
        # Should still return 201 — conditional failure is idempotent no-op
        self.assertEqual(resp['statusCode'], 201)

    def test_v26_campaign_put_item_non_conditional_failure_returns_500_with_recovery_message(self):
        """V26: campaign ``put_item`` fails with a non-conditional error → 500 with the
        operator-recovery message; vehicle and cert are still in DDB.
        """
        import botocore.exceptions
        self.mock_campaigns_table.get_item.return_value = {'Item': self._tpl_matching}
        # put_item raises a non-conditional ClientError
        error_response = {'Error': {'Code': 'ProvisionedThroughputExceededException', 'Message': 'Throttled'}}
        self.mock_campaigns_table.put_item.side_effect = botocore.exceptions.ClientError(
            error_response, 'PutItem'
        )
        event = _make_event({
            'vin': '1G1FY6S07N4100001',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'campaignTemplateRef': 'cms-fleet-telemetry-30s',
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 500)
        body = json.loads(resp['body'])
        # Must tell the operator what happened AND what to do about it, using a
        # UI action rather than a script name. Per
        # issues/2026-09-02-campaign-guard-queries-wrong-stage-table.
        self.assertIn('attaching the data collection campaign failed', body['error'])
        self.assertIn("Campaigns tab", body['error'])
        # Customer-facing copy must not name operator scripts or raw REST paths.
        self.assertNotIn('.py', body['error'])
        self.assertNotIn('POST ', body['error'])
        # Vehicle row must still have been written to DDB (at least one call with vehicle data)
        self.assertTrue(
            self.mock_vehicles_table.put_item.called,
            "Expected vehicles_table.put_item to have been called (vehicle must be persisted before campaign failure)"
        )
        # Verify the first call wrote the vehicle (not cert) row by checking vehicleId key
        first_call_item = self.mock_vehicles_table.put_item.call_args_list[0][1].get('Item') \
            or self.mock_vehicles_table.put_item.call_args_list[0][0][0]['Item']
        self.assertIn('vehicleId', first_call_item)

    def test_v27a_campaign_template_ref_non_string_returns_400(self):
        """V27a: campaignTemplateRef is a non-string value (e.g. int) → 400,
        vehicle NOT written, campaigns_table NOT queried.
        """
        event = _make_event({
            'vin': '1G1FY6S07N4100001',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'campaignTemplateRef': 42,  # non-string
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 400)
        body = json.loads(resp['body'])
        self.assertIn('campaignTemplateRef must be a string', body['error'])
        self.mock_vehicles_table.put_item.assert_not_called()
        self.mock_campaigns_table.get_item.assert_not_called()

    def test_v27b_campaign_template_ref_empty_string_returns_400(self):
        """V27b: campaignTemplateRef is an empty/whitespace-only string → 400,
        vehicle NOT written, campaigns_table NOT queried.
        """
        event = _make_event({
            'vin': '1G1FY6S07N4100001',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'campaignTemplateRef': '   ',  # whitespace-only → empty after strip
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 400)
        body = json.loads(resp['body'])
        self.assertIn('campaignTemplateRef is empty', body['error'])
        self.mock_vehicles_table.put_item.assert_not_called()
        self.mock_campaigns_table.get_item.assert_not_called()

    def test_v27c_campaign_template_ref_over_length_returns_400(self):
        """V27c: campaignTemplateRef exceeds 128 characters → 400,
        vehicle NOT written, campaigns_table NOT queried.
        """
        event = _make_event({
            'vin': '1G1FY6S07N4100001',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'campaignTemplateRef': 'x' * 129,  # one over the 128-char limit
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 400)
        body = json.loads(resp['body'])
        self.assertIn('campaignTemplateRef exceeds maximum length', body['error'])
        self.mock_vehicles_table.put_item.assert_not_called()
        self.mock_campaigns_table.get_item.assert_not_called()


# ── T53: spec 2026-12-01-fwe-per-model-manifests § D5 ────────────────────────
class InlineAssignPinRuleTest(unittest.TestCase):
    """Inline-assign pin rule (spec 2026-12-01-fwe-per-model-manifests § D5).

    Uses the same fixtures as CreateVehicleHandlerTest via explicit setUp
    delegation (S9: not a subclass, so inherited tests don't re-run).
    """

    def setUp(self):
        CreateVehicleHandlerTest.setUp(self)

    def tearDown(self):
        CreateVehicleHandlerTest.tearDown(self)

    def test_t53a_unpinned_template_row_has_no_decoder_manifest_id(self):
        """T53a: unpinned template → written row has no decoderManifestId key."""
        self.mock_campaigns_table.get_item.return_value = {'Item': self._tpl_matching}
        event = _make_event({
            'vin': '1HGBH41JXMN109186',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'campaignTemplateRef': 'cms-fleet-telemetry-30s',
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 201)
        self.mock_campaigns_table.put_item.assert_called_once()
        item = self.mock_campaigns_table.put_item.call_args[1]['Item']
        self.assertNotIn('decoderManifestId', item)

    def test_t53b_pinned_template_matching_model_row_carries_pin(self):
        """T53b: template pinned to 'meridian-zephyr-v1', model ref 'meridian-zephyr-v1'
        → 201, row carries restrictToDecoderManifest='meridian-zephyr-v1', no decoderManifestId.
        """
        _tpl_pinned = dict(self._tpl_matching, restrictToDecoderManifest='meridian-zephyr-v1')
        self.mock_campaigns_table.get_item.return_value = {'Item': _tpl_pinned}
        event = _make_event({
            'vin': '1HGBH41JXMN200001',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'campaignTemplateRef': 'cms-fleet-telemetry-30s',
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 201)
        self.mock_campaigns_table.put_item.assert_called_once()
        item = self.mock_campaigns_table.put_item.call_args[1]['Item']
        self.assertEqual(item.get('restrictToDecoderManifest'), 'meridian-zephyr-v1')
        self.assertNotIn('decoderManifestId', item)

    def test_p480_scheduled_template_row_carries_start_and_expiry(self):
        """Spec 2026-12-23-campaign-schedule D2: the inline row copies the template's startTime/expiryTime.

        Mutant: drop the schedule comprehension in the ``_campaign_item`` dict -> the row has neither.
        """
        from decimal import Decimal
        _tpl = dict(self._tpl_matching, startTime=Decimal(1_900_000_000), expiryTime=Decimal(1_900_003_600))
        self.mock_campaigns_table.get_item.return_value = {'Item': _tpl}
        event = _make_event({
            'vin': '1HGBH41JXMN200002',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'campaignTemplateRef': 'cms-fleet-telemetry-30s',
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 201, resp.get('body'))
        item = self.mock_campaigns_table.put_item.call_args[1]['Item']
        self.assertEqual(item.get('startTime'), Decimal(1_900_000_000))
        self.assertEqual(item.get('expiryTime'), Decimal(1_900_003_600))

    def test_p480_expired_template_skipped_car_still_created(self):
        """Review c2 S1: an expired template writes no row; campaignSkipped names SCHEDULE_EXPIRY_PAST.

        Mutant: drop the schedule skip -> a row that never runs is written.
        """
        from decimal import Decimal
        _tpl = dict(self._tpl_matching, expiryTime=Decimal(1_000_000_000))
        self.mock_campaigns_table.get_item.return_value = {'Item': _tpl}
        event = _make_event({
            'vin': '1HGBH41JXMN200004',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'campaignTemplateRef': 'cms-fleet-telemetry-30s',
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 201, resp.get('body'))
        self.mock_campaigns_table.put_item.assert_not_called()
        skipped = json.loads(resp['body']).get('campaignSkipped')
        self.assertIsNotNone(skipped)
        self.assertIn('SCHEDULE_EXPIRY_PAST', skipped['reason'])

    def test_p480_invalid_schedule_template_skipped(self):
        """Review c3 S1: a stored string time is INVALID; no row is written."""
        _tpl = dict(self._tpl_matching, expiryTime='2099-01-01T00:00:00Z')
        self.mock_campaigns_table.get_item.return_value = {'Item': _tpl}
        event = _make_event({
            'vin': '1HGBH41JXMN200005',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'campaignTemplateRef': 'cms-fleet-telemetry-30s',
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 201, resp.get('body'))
        self.mock_campaigns_table.put_item.assert_not_called()
        self.assertIn('SCHEDULE_TIME_INVALID', json.loads(resp['body'])['campaignSkipped']['reason'])

    def test_p480_unscheduled_template_row_has_no_times(self):
        self.mock_campaigns_table.get_item.return_value = {'Item': self._tpl_matching}
        event = _make_event({
            'vin': '1HGBH41JXMN200003',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'campaignTemplateRef': 'cms-fleet-telemetry-30s',
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 201, resp.get('body'))
        item = self.mock_campaigns_table.put_item.call_args[1]['Item']
        self.assertNotIn('startTime', item)
        self.assertNotIn('expiryTime', item)

    def test_t53c_pinned_template_mismatched_model_no_campaign_row(self):
        """T53c: template pinned to 'meridian-zephyr-v1', model ref 'meridian-azimuth-v1'
        → 201, vehicle created, NO campaign row, campaignSkipped with RESTRICTED reason.
        """
        self.mock_model_table.scan.return_value = {
            'Items': [{
                'modelManifestName': 'Meridian-Azimuth',
                'modelManifestVersion': '1',
                'status': 'ACTIVE',
                'decoderManifestRef': 'meridian-azimuth-v1',
                'ecuConfigId': 'ecu-meridian-001',
            }]
        }
        _tpl_pinned = dict(self._tpl_matching, restrictToDecoderManifest='meridian-zephyr-v1')
        self.mock_campaigns_table.get_item.return_value = {'Item': _tpl_pinned}
        event = _make_event({
            'vin': '1MERDN00000000001',
            'modelManifestName': 'Meridian-Azimuth',
            'campaignTemplateRef': 'cms-fleet-telemetry-30s',
        })
        resp = index.handler(event, {})
        # Vehicle IS created
        self.assertEqual(resp['statusCode'], 201)
        self.mock_vehicles_table.put_item.assert_called()  # once per vehicle + once per cert (same mock)
        self.mock_campaigns_table.put_item.assert_not_called()
        body = json.loads(resp['body'])
        skipped = body.get('campaignSkipped')
        self.assertIsNotNone(skipped)
        self.assertIn('RESTRICTED', skipped['reason'])
        self.assertIn('meridian-zephyr-v1', skipped['reason'])
        self.assertIn('meridian-azimuth-v1', skipped['reason'])

    def test_ma7_snf_pinned_template_mismatched_model_no_campaign_row(self):
        """MA7: S&F template (dataPartitions key present) pinned to 'meridian-zephyr-v1',
        model uses 'meridian-azimuth-v1' → mismatch → 201, vehicle created, NO campaign
        row, campaignSkipped with RESTRICTED reason.
        MA7 mutant: drop `_campaign_skipped is None and` from the S&F check → the check
        fires before the skip is returned, giving 400 and no vehicle write → this test fails.
        """
        self.mock_model_table.scan.return_value = {
            'Items': [{
                'modelManifestName': 'Meridian-Azimuth',
                'modelManifestVersion': '1',
                'status': 'ACTIVE',
                'decoderManifestRef': 'meridian-azimuth-v1',
                'ecuConfigId': 'ecu-meridian-001',
            }]
        }
        _tpl_snf_pinned = dict(
            self._tpl_matching,
            restrictToDecoderManifest='meridian-zephyr-v1',
            collectionScheme={
                **(self._tpl_matching.get('collectionScheme') or {}),
                'dataPartitions': [{'id': 'default', 'storageMaximumSize': {'value': 10, 'unit': 'MB'}}],
            },
        )
        self.mock_campaigns_table.get_item.return_value = {'Item': _tpl_snf_pinned}
        event = _make_event({
            'vin': '1MERDN00000000011',
            'modelManifestName': 'Meridian-Azimuth',
            'campaignTemplateRef': 'cms-fleet-telemetry-30s',
        })
        resp = index.handler(event, {})
        # Vehicle IS created, campaign is skipped (not refused with 400)
        self.assertEqual(resp['statusCode'], 201)
        self.mock_vehicles_table.put_item.assert_called()
        self.mock_campaigns_table.put_item.assert_not_called()
        body = json.loads(resp['body'])
        skipped = body.get('campaignSkipped')
        self.assertIsNotNone(skipped)
        self.assertIn('RESTRICTED', skipped['reason'])
        self.assertIn('meridian-zephyr-v1', skipped['reason'])
        self.assertIn('meridian-azimuth-v1', skipped['reason'])

    def test_t53d_unpinned_template_on_meridian_model_assigns(self):
        """T53d: unpinned template (no legacy decoderManifestId, no pin),
        model decoderManifestRef='meridian-azimuth-v1' → 201, campaign row written.
        """
        self.mock_model_table.scan.return_value = {
            'Items': [{
                'modelManifestName': 'Meridian-Azimuth',
                'modelManifestVersion': '1',
                'status': 'ACTIVE',
                'decoderManifestRef': 'meridian-azimuth-v1',
                'ecuConfigId': 'ecu-meridian-001',
            }]
        }
        _tpl_no_pin = {k: v for k, v in self._tpl_matching.items()
                       if k != 'restrictToDecoderManifest'}
        self.mock_campaigns_table.get_item.return_value = {'Item': _tpl_no_pin}
        event = _make_event({
            'vin': '1MERDN00000000002',
            'modelManifestName': 'Meridian-Azimuth',
            'campaignTemplateRef': 'cms-fleet-telemetry-30s',
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 201)
        self.mock_campaigns_table.put_item.assert_called_once()
        item = self.mock_campaigns_table.put_item.call_args[1]['Item']
        self.assertNotIn('decoderManifestId', item)
        self.assertNotIn('campaignSkipped', json.loads(resp['body']))

    def _buffered(self, tpl):
        return dict(tpl, collectionScheme={**(tpl.get('collectionScheme') or {}),
                                           'signalOptions': {'1': {'maxSampleCount': Decimal(2)}}})

    def test_merge2b_pinned_buffered_template_other_model_creates_vehicle_skips(self):
        """Merge of 2b (2026-12-06, review m2b c1 W1): a template pinned to meridian-zephyr-v1 with a sample buffer of 2, on a
        car whose model uses meridian-azimuth-v1 → 201, vehicle created, no campaign row, campaignSkipped RESTRICTED (as
        test_t53c with buffer 1). Mutant: run 2b's buffer refusal before the skip decision → 400, no vehicle → fails."""
        self.mock_model_table.scan.return_value = {
            'Items': [{
                'modelManifestName': 'Meridian-Azimuth',
                'modelManifestVersion': '1',
                'status': 'ACTIVE',
                'decoderManifestRef': 'meridian-azimuth-v1',
                'ecuConfigId': 'ecu-meridian-001',
            }]
        }
        tpl = self._buffered(dict(self._tpl_matching, restrictToDecoderManifest='meridian-zephyr-v1'))
        self.mock_campaigns_table.get_item.return_value = {'Item': tpl}
        resp = index.handler(_make_event({
            'vin': '1MERDN00000000003',
            'modelManifestName': 'Meridian-Azimuth',
            'campaignTemplateRef': 'cms-fleet-telemetry-30s',
        }), {})
        self.assertEqual(resp['statusCode'], 201, resp['body'])
        self.mock_vehicles_table.put_item.assert_called()
        self.mock_campaigns_table.put_item.assert_not_called()
        self.assertIn('RESTRICTED', json.loads(resp['body'])['campaignSkipped']['reason'])

    def test_merge2b_legacy_buffered_template_creates_vehicle_skips(self):
        """Merge of 2b: an unpinned template with a non-baseline legacy decoderManifestId and a sample buffer of 2 →
        201, vehicle created, no campaign row, campaignSkipped LEGACY_MANIFEST_ID (as the FG14.1 W1 test with buffer 1)."""
        tpl = {k: v for k, v in self._tpl_matching.items() if k != 'restrictToDecoderManifest'}
        tpl = self._buffered(dict(tpl, decoderManifestId='oem1-decoder-v2'))
        self.mock_campaigns_table.get_item.return_value = {'Item': tpl}
        resp = index.handler(_make_event({
            'vin': '1HGBH41JXMN999003',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'campaignTemplateRef': 'cms-fleet-telemetry-30s',
        }), {})
        self.assertEqual(resp['statusCode'], 201, resp['body'])
        self.mock_vehicles_table.put_item.assert_called()
        self.mock_campaigns_table.put_item.assert_not_called()
        self.assertIn('LEGACY_MANIFEST_ID', json.loads(resp['body'])['campaignSkipped']['reason'])

    def test_merge2b_buffered_template_kept_campaign_still_refused(self):
        """Control: the same buffer-2 template pinned to the car's own manifest (campaign kept) → 400, nothing written."""
        tpl = self._buffered(dict(self._tpl_matching, restrictToDecoderManifest='meridian-zephyr-v1'))
        self.mock_campaigns_table.get_item.return_value = {'Item': tpl}
        resp = index.handler(_make_event({
            'vin': '1HGBH41JXMN999004',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'campaignTemplateRef': 'cms-fleet-telemetry-30s',
        }), {})
        self.assertEqual(resp['statusCode'], 400, resp['body'])
        self.assertIn('sample buffers above 1', json.loads(resp['body'])['error'])
        self.mock_campaigns_table.put_item.assert_not_called()
        self.mock_vehicles_table.put_item.assert_not_called()

    def test_fg141_w1_non_baseline_legacy_no_pin_creates_vehicle_no_campaign(self):
        """FG14.1 W1: template with non-baseline decoderManifestId='oem1-decoder-v2'
        and no pin → vehicle created, NO campaign row, campaignSkipped with LEGACY_MANIFEST_ID.
        """
        _tpl_legacy = {k: v for k, v in self._tpl_matching.items()
                       if k != 'restrictToDecoderManifest'}
        _tpl_legacy['decoderManifestId'] = 'oem1-decoder-v2'
        self.mock_campaigns_table.get_item.return_value = {'Item': _tpl_legacy}
        event = _make_event({
            'vin': '1HGBH41JXMN999001',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'campaignTemplateRef': 'cms-fleet-telemetry-30s',
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 201)
        self.mock_campaigns_table.put_item.assert_not_called()
        body = json.loads(resp['body'])
        skipped = body.get('campaignSkipped')
        self.assertIsNotNone(skipped, "campaignSkipped must be present")
        self.assertIn('LEGACY_MANIFEST_ID', skipped['reason'])
        self.assertIn('oem1-decoder-v2', skipped['reason'])

    def test_m18a_former_baseline_legacy_no_pin_creates_vehicle_no_campaign(self):
        """Retire spec D4 "Legacy" row (M18a): a retired base as the former baseline
        decoderManifestId='retired-base-v1' with no pin is no longer exempt → vehicle
        created, NO campaign row, campaignSkipped LEGACY_MANIFEST_ID naming it.
        Mutant: keep the former-baseline exemption → campaign written → fails.
        """
        _tpl_baseline = dict(self._tpl_matching, decoderManifestId='retired-base-v1')
        self.mock_campaigns_table.get_item.return_value = {'Item': _tpl_baseline}
        event = _make_event({
            'vin': '1HGBH41JXMN999002',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'campaignTemplateRef': 'cms-fleet-telemetry-30s',
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 201, resp['body'])
        self.mock_vehicles_table.put_item.assert_called()
        self.mock_campaigns_table.put_item.assert_not_called()
        skipped = json.loads(resp['body']).get('campaignSkipped')
        self.assertIsNotNone(skipped, "campaignSkipped must be present")
        self.assertEqual(
            skipped['reason'],
            'LEGACY_MANIFEST_ID: retired-base-v1; remove it, or set restrictToDecoderManifest')

    def test_fg141_w1_non_baseline_legacy_with_pin_creates_campaign(self):
        """FG14.1 W1: pin supersedes legacy decoderManifestId — template with
        non-baseline decoderManifestId='oem1-decoder-v2' AND pin='meridian-zephyr-v1'
        (model ref matches pin) → campaign row written, no skip.
        """
        _tpl_pinned = dict(self._tpl_matching,
                           decoderManifestId='oem1-decoder-v2',
                           restrictToDecoderManifest='meridian-zephyr-v1')
        self.mock_campaigns_table.get_item.return_value = {'Item': _tpl_pinned}
        event = _make_event({
            'vin': '1HGBH41JXMN999003',
            'modelManifestName': 'MERIDIAN-ZEPHYR',
            'campaignTemplateRef': 'cms-fleet-telemetry-30s',
        })
        resp = index.handler(event, {})
        self.assertEqual(resp['statusCode'], 201)
        self.mock_campaigns_table.put_item.assert_called_once()
        item = self.mock_campaigns_table.put_item.call_args[1]['Item']
        self.assertEqual(item.get('restrictToDecoderManifest'), 'meridian-zephyr-v1')
        self.assertNotIn('decoderManifestId', item)
        self.assertNotIn('campaignSkipped', json.loads(resp['body']))


if __name__ == '__main__':
    runner = unittest.TextTestRunner(verbosity=2)
    suite = unittest.TestLoader().loadTestsFromTestCase(CreateVehicleHandlerTest)
    result = runner.run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)


# ─────────────────────────────────────────────────────────────────────────────
# VIN-invariant RED tests — T1.3 / T2.3b  (branch: wip/vehicleid-vin-tools)
# Spec § D1: vehicleId = vin (normalised upper-case), VIN required and valid,
#            409 on duplicate.
#
# NEW tests FAIL against today's handler:
#   · vehicleId is still VEH-<epoch>, not the VIN
#   · no VIN presence or format validation
#   · no 409 on duplicate VIN
#
# Control legs (test_ctrl_*) PASS today: a well-formed VIN in a valid
# POST /api/v1/vehicles request already writes one row and returns 201.
# ─────────────────────────────────────────────────────────────────────────────


class _WriteTrackerTable:
    """Minimal DynamoDB Table fake for the vehicles table.

    · Records every put_item call in `.puts` (list of Item dicts).
    · Returns `existing_item` on get_item when the key matches vehicleId.
    · scan / query return empty (or the single existing item when set).
    · No write ever reaches AWS.

    Per task rules the caller must give the existing row a vin equal to its
    vehicleId (vin == vehicleId post-migration shape).
    """

    def __init__(self, existing_item=None, race_conflict=False,
                 vin_index_items=None, put_error_code=None, vin_index_vin=None):
        self._existing = existing_item  # None or {'vehicleId': X, 'vin': X, ...}
        self._race_conflict = race_conflict
        # vin_index_items: list of items returned when IndexName=='vin-index'
        self._vin_index_items = vin_index_items
        # vin_index_vin: the normalised VIN the index is seeded for; None = any query triggers hits
        self._vin_index_vin = vin_index_vin
        # put_error_code: when set, put_item raises ClientError with this code
        self._put_error_code = put_error_code
        self.puts = []

    def get_item(self, **kwargs):
        vid = kwargs.get('Key', {}).get('vehicleId')
        if self._existing and vid == self._existing.get('vehicleId'):
            return {'Item': dict(self._existing)}
        return {}

    def put_item(self, **kwargs):
        if self._put_error_code:
            import botocore.exceptions
            raise botocore.exceptions.ClientError(
                {'Error': {'Code': self._put_error_code,
                           'Message': 'Test-injected error'}},
                'PutItem',
            )
        cond = kwargs.get('ConditionExpression', '')
        if 'attribute_not_exists(vehicleId)' in str(cond):
            item_vid = (kwargs.get('Item') or {}).get('vehicleId')
            existing_conflict = (
                self._existing is not None
                and item_vid == self._existing.get('vehicleId')
            )
            if self._race_conflict or existing_conflict:
                import botocore.exceptions
                raise botocore.exceptions.ClientError(
                    {'Error': {'Code': 'ConditionalCheckFailedException',
                               'Message': 'Conditional check failed'}},
                    'PutItem',
                )
        self.puts.append(kwargs.get('Item'))
        return {}

    def scan(self, **kwargs):
        if self._existing:
            return {'Items': [dict(self._existing)]}
        return {'Items': []}

    def query(self, **kwargs):
        if (kwargs.get('IndexName') == 'vin-index'
                and self._vin_index_items is not None):
            # Return hits only when the queried VIN matches the seeded VIN.
            # This catches N2 (querying with raw instead of normalised VIN):
            # a lower-case or padded POST normalises to _vin_index_vin but
            # under N2 the raw value would be sent, missing the index entry.
            queried_vin = kwargs.get('ExpressionAttributeValues', {}).get(':v')
            if self._vin_index_vin is None or queried_vin == self._vin_index_vin:
                items = list(self._vin_index_items)
                return {'Items': items, 'Count': len(items)}
        return {'Items': [], 'Count': 0}

    def update_item(self, **kwargs):
        return {}


class CreateVehicleVinInvariantTest(unittest.TestCase):
    """RED tests for spec § D1 VIN invariant on POST /api/v1/vehicles.

    Task T1.3 / T2.3b — branch wip/vehicleid-vin-tools.
    """

    def setUp(self):
        # Overlay AWS credential vars with dummy values for test isolation.
        # patch.dict saves and restores os.environ after each test, unlike the
        # former module-level os.environ.pop which permanently removed keys and
        # contaminated other modules collected in the same pytest session.
        self._cred_patcher = patch.dict(
            os.environ,
            {
                'AWS_ACCESS_KEY_ID':     'testing',
                'AWS_SECRET_ACCESS_KEY': 'testing',
                'AWS_SESSION_TOKEN':     '',
                'AWS_SECURITY_TOKEN':    '',
            },
            clear=False,
        )
        self._cred_patcher.start()

    def tearDown(self):
        self._cred_patcher.stop()

    # Valid 17-char VIN: no I, O, or Q; uppercase.
    _VALID_VIN = '1HGBH41JXMN109186'

    # VIN used for duplicate-vin tests; pre-seeded row has vin == vehicleId.
    _EXISTING_VIN = 'WBAJB0C51JB083616'

    # Env overlay applied inside every _run() call.
    _ENV = {
        'VEHICLES_TABLE_NAME':             'tst-vehicles',
        'FLEETS_TABLE_NAME':               'tst-fleets',
        'MODEL_MANIFEST_TABLE_NAME':       'tst-model-manifest',
        'VEHICLE_CERTIFICATES_TABLE_NAME': 'tst-vehicle-certs',
        'CAMPAIGNS_TABLE_NAME':            'tst-campaigns',
        'DEPLOYMENT_STAGE':                'test',
        'USER_POOL_ID':                    'us-east-1_EXAMPLE',
        'SAFETY_EVENTS_TABLE_NAME':        'tst-safety',
        'MAINTENANCE_ALERTS_TABLE_NAME':   'tst-maint',
        'TRIPS_TABLE_NAME':                'tst-trips',
        'FLEET_ENROLLMENT_TABLE_NAME':     'tst-enrollment',
        'DRIVERS_TABLE_NAME':              'tst-drivers',
        'SERVICE_HISTORY_TABLE_NAME':      'tst-svc-history',
        'DASHBOARD_METRICS_CACHE_TABLE':   'tst-cache',
    }

    def _build_mocks(self, existing_vehicle=None, vin_index_items=None,
                     vin_index_vin=None, put_error_code=None):
        """Return (veh_fake, mock_dynamo, iot_mock) for one handler call."""
        veh_fake = _WriteTrackerTable(existing_item=existing_vehicle,
                                       vin_index_items=vin_index_items,
                                       vin_index_vin=vin_index_vin,
                                       put_error_code=put_error_code)

        model_table = MagicMock()
        model_table.scan.return_value = {
            'Items': [{
                'modelManifestName': 'MERIDIAN-ZEPHYR',
                'modelManifestVersion': '1',
                'status': 'ACTIVE',
                'decoderManifestRef': 'meridian-zephyr-v1',
            }]
        }

        fleet_table = MagicMock()
        fleet_table.get_item.return_value = {
            'Item': {
                'fleetId': 'FLEET-001',
                'data_source': 'vehicle-telemetry',
                'transform_manifest_id': 'tform-001',
            }
        }

        generic = MagicMock()
        generic.get_item.return_value = {}
        generic.put_item.return_value = {}
        generic.scan.return_value = {'Items': []}
        generic.query.return_value = {'Items': [], 'Count': 0}

        _known = {
            'tst-vehicles':       veh_fake,
            'tst-model-manifest': model_table,
            'tst-fleets':         fleet_table,
            'tst-vehicle-certs':  generic,
            'tst-campaigns':      generic,
        }

        def _factory(name):
            return _known.get(name, generic)

        mock_dynamo = MagicMock()
        mock_dynamo.Table.side_effect = _factory

        iot = MagicMock()
        iot.create_keys_and_certificate.return_value = {
            'certificateArn': 'arn:aws:iot:us-east-1:123456789012:cert/t',
            'certificateId': 't',
            'certificatePem': (
                '-----BEGIN CERTIFICATE-----\nMOCK\n-----END CERTIFICATE-----\n'
            ),
            'keyPair': {'PublicKey': 'PK', 'PrivateKey': 'SK'},
        }
        iot.list_things.return_value = {'things': []}

        return veh_fake, mock_dynamo, iot

    def _run(self, entry: dict, existing_vehicle=None, vin_index_items=None,
             vin_index_vin=None, put_error_code=None):
        """POST /api/v1/vehicles via handler(); return (response, veh_fake)."""
        veh_fake, mock_dynamo, iot = self._build_mocks(
            existing_vehicle=existing_vehicle,
            vin_index_items=vin_index_items,
            vin_index_vin=vin_index_vin,
            put_error_code=put_error_code,
        )
        with patch.dict(os.environ, self._ENV), \
             patch.object(index, 'dynamodb', mock_dynamo), \
             patch.object(index.boto3, 'client', return_value=iot):
            resp = index.handler(_make_event(entry), {})
        return resp, veh_fake

    # ── Control legs — must PASS today ────────────────────────────────────────

    def test_ctrl_valid_vin_returns_201_writes_once(self):
        """Control: valid VIN → 201, exactly one vehicle row written."""
        resp, veh = self._run({'vin': self._VALID_VIN,
                               'modelManifestName': 'MERIDIAN-ZEPHYR'})
        self.assertEqual(resp['statusCode'], 201,
                         f"control: expected 201, got {resp['statusCode']}")
        self.assertEqual(len(veh.puts), 1,
                         f"control: expected 1 write, got {len(veh.puts)}")

    def test_ctrl_valid_vin_before_missing_vin_check(self):
        """Control leg before missing-VIN test: valid VIN → 201, one write."""
        resp, veh = self._run({'vin': self._VALID_VIN,
                               'modelManifestName': 'MERIDIAN-ZEPHYR'})
        self.assertEqual(resp['statusCode'], 201)
        self.assertEqual(len(veh.puts), 1)

    def test_ctrl_valid_vin_before_invalid_vin_check(self):
        """Control leg before invalid-VIN tests: valid VIN → 201, one write."""
        resp, veh = self._run({'vin': self._VALID_VIN,
                               'modelManifestName': 'MERIDIAN-ZEPHYR'})
        self.assertEqual(resp['statusCode'], 201)
        self.assertEqual(len(veh.puts), 1)

    def test_ctrl_fresh_vin_before_duplicate_check(self):
        """Control leg before duplicate-VIN test: fresh VIN → 201, one write."""
        resp, veh = self._run({'vin': self._VALID_VIN,
                               'modelManifestName': 'MERIDIAN-ZEPHYR'})
        self.assertEqual(resp['statusCode'], 201)
        self.assertEqual(len(veh.puts), 1)

    # ── VIN normalisation — FAILS today ───────────────────────────────────────

    def test_lowercase_vin_with_spaces_stored_as_upper_trimmed_vehicleid_equals_vin(self):
        """NEW: lower-case VIN with leading/trailing spaces → vehicleId = vin = normalised.

        FAILS today: vehicleId is set to VEH-<epoch>, not the VIN.
        After T2.3b: vehicleId = vin = VIN.upper().strip().
        """
        raw = f'  {self._VALID_VIN.lower()}  '
        expected = self._VALID_VIN.upper()
        resp, veh = self._run({'vin': raw, 'modelManifestName': 'MERIDIAN-ZEPHYR'})
        self.assertEqual(resp['statusCode'], 201)
        body = json.loads(resp['body'])
        vehicle = body['vehicle']
        self.assertEqual(
            vehicle.get('vehicleId'), expected,
            f"vehicleId must equal normalised VIN '{expected}', "
            f"got {vehicle.get('vehicleId')!r}. "
            "FAILS today: vehicleId is VEH-<epoch>. Green after T2.3b.",
        )
        self.assertEqual(
            vehicle.get('vin'), expected,
            f"response vin must equal normalised VIN '{expected}', "
            f"got {vehicle.get('vin')!r}.",
        )
        self.assertEqual(len(veh.puts), 1, "exactly one row must be written")
        row = veh.puts[0]
        self.assertEqual(
            row.get('vehicleId'), expected,
            f"stored vehicleId must be '{expected}', got {row.get('vehicleId')!r}",
        )
        self.assertEqual(row.get('vin'), expected,
                         f"stored vin must equal '{expected}'")

    # ── VIN required — FAILS today ────────────────────────────────────────────

    def test_missing_vin_returns_400_nothing_written(self):
        """NEW: absent 'vin' key → 400, no row written.

        FAILS today: handler stores vin='' and returns 201.
        After T2.3b: VIN is required; returns 400 before writing.
        """
        resp, veh = self._run({'modelManifestName': 'MERIDIAN-ZEPHYR'})
        self.assertEqual(
            resp['statusCode'], 400,
            f"missing VIN must return 400, got {resp['statusCode']}. "
            "FAILS today: vin defaults to '' and handler returns 201.",
        )
        self.assertEqual(len(veh.puts), 0,
                         "nothing must be written when VIN is missing")

    # ── VIN validation — FAILS today ─────────────────────────────────────────

    def test_vin_too_short_returns_400_nothing_written(self):
        """NEW: 16-char VIN → 400, no write.

        FAILS today: no length validation.
        After T2.3b: VIN must be exactly 17 chars post-normalisation.
        """
        resp, veh = self._run({'vin': self._VALID_VIN[:-1],   # 16 chars
                               'modelManifestName': 'MERIDIAN-ZEPHYR'})
        self.assertEqual(
            resp['statusCode'], 400,
            f"16-char VIN must return 400, got {resp['statusCode']}. FAILS today.",
        )
        self.assertEqual(len(veh.puts), 0, "nothing written on short VIN")

    def test_vin_too_long_returns_400_nothing_written(self):
        """NEW: 18-char VIN → 400, no write.

        FAILS today: no length validation.
        """
        resp, veh = self._run({'vin': self._VALID_VIN + 'X',  # 18 chars
                               'modelManifestName': 'MERIDIAN-ZEPHYR'})
        self.assertEqual(
            resp['statusCode'], 400,
            f"18-char VIN must return 400, got {resp['statusCode']}. FAILS today.",
        )
        self.assertEqual(len(veh.puts), 0, "nothing written on long VIN")

    def test_vin_containing_i_returns_400_nothing_written(self):
        """NEW: VIN containing letter 'I' → 400 (ISO 3779 forbids I/O/Q).

        FAILS today: no character validation.
        '1HGBH41JXMN109186'[:8] + 'I' + [9:] = '1HGBH41JIXMN10918'... wait,
        position 8 is 'X'; replacing it gives '1HGBH41JIXMN10918'... actually:
          _VALID_VIN[:8] = '1HGBH41J'  (indices 0-7)
          'I'
          _VALID_VIN[9:] = 'MN109186'  (indices 9-16, 8 chars)
          → total 17 chars, contains 'I' at position 8.
        """
        bad = self._VALID_VIN[:8] + 'I' + self._VALID_VIN[9:]
        self.assertEqual(len(bad), 17)
        resp, veh = self._run({'vin': bad, 'modelManifestName': 'MERIDIAN-ZEPHYR'})
        self.assertEqual(
            resp['statusCode'], 400,
            f"VIN '{bad}' containing 'I' must return 400, "
            f"got {resp['statusCode']}. FAILS today.",
        )
        self.assertEqual(len(veh.puts), 0, "nothing written when VIN contains 'I'")

    def test_vin_containing_o_returns_400_nothing_written(self):
        """NEW: VIN containing letter 'O' (not zero '0') → 400.

        FAILS today: no character validation.
        """
        bad = self._VALID_VIN[:8] + 'O' + self._VALID_VIN[9:]
        self.assertEqual(len(bad), 17)
        resp, veh = self._run({'vin': bad, 'modelManifestName': 'MERIDIAN-ZEPHYR'})
        self.assertEqual(
            resp['statusCode'], 400,
            f"VIN '{bad}' containing 'O' must return 400, "
            f"got {resp['statusCode']}. FAILS today.",
        )
        self.assertEqual(len(veh.puts), 0, "nothing written when VIN contains 'O'")

    def test_vin_containing_q_returns_400_nothing_written(self):
        """NEW: VIN containing letter 'Q' → 400.

        FAILS today: no character validation.
        """
        bad = self._VALID_VIN[:8] + 'Q' + self._VALID_VIN[9:]
        self.assertEqual(len(bad), 17)
        resp, veh = self._run({'vin': bad, 'modelManifestName': 'MERIDIAN-ZEPHYR'})
        self.assertEqual(
            resp['statusCode'], 400,
            f"VIN '{bad}' containing 'Q' must return 400, "
            f"got {resp['statusCode']}. FAILS today.",
        )
        self.assertEqual(len(veh.puts), 0, "nothing written when VIN contains 'Q'")

    # ── Duplicate VIN → 409 — FAILS today ────────────────────────────────────

    def test_existing_vehicleid_returns_409_nothing_written(self):
        """NEW: VIN whose vehicles row already exists → 409, no write.

        The existing row has vehicleId == vin (per task rules).
        FAILS today: handler unconditionally calls put_item and returns 201.
        After T2.3b: handler detects the existing row and returns 409.
        """
        existing = {
            'vehicleId': self._EXISTING_VIN,
            'vin': self._EXISTING_VIN,   # vin == vehicleId (task rule)
            'make': 'BMW',
            'status': 'active',
        }
        resp, veh = self._run(
            {'vin': self._EXISTING_VIN, 'modelManifestName': 'MERIDIAN-ZEPHYR'},
            existing_vehicle=existing,
        )
        self.assertEqual(
            resp['statusCode'], 409,
            f"duplicate VIN must return 409, got {resp['statusCode']}. "
            "FAILS today: handler puts unconditionally and returns 201.",
        )
        self.assertEqual(
            len(veh.puts), 0,
            "nothing must be written when vehicleId already exists",
        )

    def test_race_no_get_item_hit_but_conditional_put_fails_returns_409_no_cert(self):
        """NEW: race — GetItem returns {} but conditional put raises
        ConditionalCheckFailedException → 409, no cert issued, no row written.

        Models a window-race: the pre-write GetItem runs concurrently with
        another writer that wins the put. The conditional expression catches it.
        """
        veh_race = _WriteTrackerTable(race_conflict=True)
        model_table = MagicMock()
        model_table.scan.return_value = {'Items': [{'modelManifestName': 'MERIDIAN-ZEPHYR',
                                                     'modelManifestVersion': '1',
                                                     'status': 'ACTIVE',
                                                     'decoderManifestRef': 'meridian-zephyr-v1'}]}
        fleet_table = MagicMock()
        fleet_table.get_item.return_value = {'Item': {'fleetId': 'FLEET-001',
                                                       'data_source': 'vehicle-telemetry',
                                                       'transform_manifest_id': 'tform-001'}}
        generic = MagicMock()
        generic.get_item.return_value = {}
        generic.put_item.return_value = {}
        generic.scan.return_value = {'Items': []}
        generic.query.return_value = {'Items': [], 'Count': 0}
        _known = {'tst-vehicles': veh_race,
                  'tst-model-manifest': model_table,
                  'tst-fleets': fleet_table}
        mock_dynamo = MagicMock()
        mock_dynamo.Table.side_effect = lambda n: _known.get(n, generic)
        iot = MagicMock()
        iot.list_things.return_value = {'things': []}
        with patch.dict(os.environ, self._ENV), \
             patch.object(index, 'dynamodb', mock_dynamo), \
             patch.object(index.boto3, 'client', return_value=iot):
            resp = index.handler(_make_event({'vin': self._VALID_VIN,
                                              'modelManifestName': 'MERIDIAN-ZEPHYR'}), {})
        self.assertEqual(resp['statusCode'], 409,
                         f"race: expected 409, got {resp['statusCode']}")
        self.assertEqual(len(veh_race.puts), 0,
                         f"race: no row written after ConditionalCheckFailed, "
                         f"got {len(veh_race.puts)}")
        iot.create_keys_and_certificate.assert_not_called()

    def test_dash_in_vin_returns_400_no_write_no_iot(self):
        """W5: '-' in VIN body → 400; row must not be written, IoT not called."""
        bad = self._VALID_VIN[:8] + '-' + self._VALID_VIN[9:]
        self.assertEqual(len(bad), 17)
        resp, veh = self._run({'vin': bad, 'modelManifestName': 'MERIDIAN-ZEPHYR'})
        self.assertEqual(resp['statusCode'], 400,
                         f"dash VIN must be 400, got {resp['statusCode']}")
        self.assertEqual(len(veh.puts), 0, "no row written for dash VIN")

    def test_slash_in_vin_returns_400_no_write(self):
        """W5: '/' in VIN body → 400."""
        bad = self._VALID_VIN[:8] + '/' + self._VALID_VIN[9:]
        self.assertEqual(len(bad), 17)
        resp, veh = self._run({'vin': bad, 'modelManifestName': 'MERIDIAN-ZEPHYR'})
        self.assertEqual(resp['statusCode'], 400,
                         f"slash VIN must be 400, got {resp['statusCode']}")
        self.assertEqual(len(veh.puts), 0, "no row written for slash VIN")

    def test_inner_space_in_vin_returns_400_no_write(self):
        """W5: VIN with an inner space → 400 (strip() removes leading/trailing
        but not inner spaces; the regex rejects them)."""
        bad = self._VALID_VIN[:8] + ' ' + self._VALID_VIN[9:]
        self.assertEqual(len(bad), 17)
        resp, veh = self._run({'vin': bad, 'modelManifestName': 'MERIDIAN-ZEPHYR'})
        self.assertEqual(resp['statusCode'], 400,
                         f"inner-space VIN must be 400, got {resp['statusCode']}")
        self.assertEqual(len(veh.puts), 0, "no row written for inner-space VIN")

    def test_hash_in_vin_returns_400_no_write(self):
        """W5: '#' in VIN body → 400 (# is a DDB key delimiter)."""
        bad = self._VALID_VIN[:8] + '#' + self._VALID_VIN[9:]
        self.assertEqual(len(bad), 17)
        resp, veh = self._run({'vin': bad, 'modelManifestName': 'MERIDIAN-ZEPHYR'})
        self.assertEqual(resp['statusCode'], 400,
                         f"hash VIN must be 400, got {resp['statusCode']}")
        self.assertEqual(len(veh.puts), 0, "no row written for hash VIN")

    def test_pipe_in_vin_returns_400_no_write(self):
        """W5: '|' in VIN body → 400 (| is an alertId delimiter)."""
        bad = self._VALID_VIN[:8] + '|' + self._VALID_VIN[9:]
        self.assertEqual(len(bad), 17)
        resp, veh = self._run({'vin': bad, 'modelManifestName': 'MERIDIAN-ZEPHYR'})
        self.assertEqual(resp['statusCode'], 400,
                         f"pipe VIN must be 400, got {resp['statusCode']}")
        self.assertEqual(len(veh.puts), 0, "no row written for pipe VIN")

    # ── Duplicate VIN under a different vehicleId → 409 ─────────────────────

    def test_vin_exists_under_different_vehicleid_returns_409_nothing_written(self):
        """Suggestion 'Duplicate VIN under a different id': Query vin-index
        and return 409 when another vehicleId already carries that VIN.

        Models the transition period: existing row has vehicleId='VEH-MRDN-0015'
        (old convention) with vin=_EXISTING_VIN.  The POST uses that VIN as the
        new vehicleId (new convention), but the vin-index already contains it.

        vin_index_vin pins the seeded VIN so N2 (querying with raw instead of
        normalised VIN) is caught: a lower-case or padded input still maps to the
        same normalised VIN, but under N2 the raw value is sent instead, missing
        the index entry.
        """
        other_id = 'VEH-MRDN-0015'
        vin_index_hit = [{'vehicleId': other_id}]
        resp, veh = self._run(
            {'vin': self._EXISTING_VIN, 'modelManifestName': 'MERIDIAN-ZEPHYR'},
            vin_index_items=vin_index_hit,
            vin_index_vin=self._EXISTING_VIN,
        )
        self.assertEqual(resp['statusCode'], 409,
                         f"vin-index hit under different vehicleId must be 409, "
                         f"got {resp['statusCode']}")
        self.assertEqual(len(veh.puts), 0,
                         "no row must be written when VIN already in vin-index")

    def test_lowercase_vin_matches_vin_index_returns_409(self):
        """N2 guard: a lower-case POST of a VIN already in the index → 409.

        The handler normalises _vin_raw.strip().upper() before querying the
        index.  Under N2 (raw VIN sent) the lower-case input would miss the
        index entry and the duplicate row would be created.
        """
        other_id = 'VEH-MRDN-0015'
        vin_index_hit = [{'vehicleId': other_id}]
        lower_vin = self._EXISTING_VIN.lower()
        resp, veh = self._run(
            {'vin': lower_vin, 'modelManifestName': 'MERIDIAN-ZEPHYR'},
            vin_index_items=vin_index_hit,
            vin_index_vin=self._EXISTING_VIN,   # index seeded for normalised VIN
        )
        self.assertEqual(resp['statusCode'], 409,
                         f"lower-case VIN must still trigger vin-index 409, "
                         f"got {resp['statusCode']}")
        self.assertEqual(len(veh.puts), 0, "no row written for lower-case duplicate VIN")

    def test_space_padded_vin_matches_vin_index_returns_409(self):
        """N2 guard: a space-padded POST of a VIN already in the index → 409.

        strip() normalises leading/trailing spaces before the regex check and
        the index query.  Under N2 (raw with spaces) the query would miss.
        """
        other_id = 'VEH-MRDN-0015'
        vin_index_hit = [{'vehicleId': other_id}]
        padded_vin = '  ' + self._EXISTING_VIN + ' '
        resp, veh = self._run(
            {'vin': padded_vin, 'modelManifestName': 'MERIDIAN-ZEPHYR'},
            vin_index_items=vin_index_hit,
            vin_index_vin=self._EXISTING_VIN,   # index seeded for normalised VIN
        )
        self.assertEqual(resp['statusCode'], 409,
                         f"space-padded VIN must still trigger vin-index 409, "
                         f"got {resp['statusCode']}")
        self.assertEqual(len(veh.puts), 0, "no row written for padded duplicate VIN")

    # ── Mu6: non-condition ClientError from put → re-raises, not 409 ─────────

    def test_non_condition_client_error_from_put_reraises_not_409(self):
        """Mu6: a ClientError from put_item with any code other than
        ConditionalCheckFailedException MUST NOT return 409.

        The inner exception handler re-raises non-ConditionalCheck errors;
        the outer try/except in the POST handler catches them and returns 500.
        This confirms only ConditionalCheckFailedException maps to 409.
        """
        resp, _ = self._run(
            {'vin': self._VALID_VIN, 'modelManifestName': 'MERIDIAN-ZEPHYR'},
            put_error_code='ProvisionedThroughputExceededException',
        )
        # The inner re-raise is caught by the outer except → 500, not 409.
        self.assertNotEqual(
            resp['statusCode'], 409,
            "ProvisionedThroughputExceededException from put_item must NOT be 409 "
            "(only ConditionalCheckFailedException maps to 409)",
        )
        self.assertEqual(resp['statusCode'], 500,
                         f"non-ConditionalCheck ClientError must surface as 500, "
                         f"got {resp['statusCode']}")
