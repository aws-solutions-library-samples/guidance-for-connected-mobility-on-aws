# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""2c Group 5 T5.2a: create_campaign and validate_campaign route tests.

Fakes: retired-base-v1 published (signals [1,2,3]) but referenced by no model (retire spec D3: not a baseline),
AZIMUTH=meridian-azimuth-v1 (signals [1,2,66]), WINDROSE=meridian-windrose-v1 (unpublished → MANIFEST_UNRESOLVED).
Catalog=[1,2,3].
Signal 66 is in AZIMUTH's snapshot but not the catalog → accepted via ctx.known_signal_ids().

MUSTs tested (spec D5):
  1. decoderManifestId absent → 201 / 200 ok, row has no decoderManifestId
  2. (retired) the deprecated note is gone: any decoderManifestId → 400 (TestRetireLegacyManifestIdRefused)
  3. decoderManifestId='retired-base-v0' → 400 MANIFEST_ID_UNSUPPORTED, nothing written
  4. restrictToDecoderManifest valid → pin on row; invalid/unpublished → 400
  5. coverageByModel in both responses
  6. CONDITION_SIGNAL_UNDECODABLE when condition in no in-use manifest
  7. Signal known only via snapshot accepted
  8. No vehicles Scan (RaisingVehiclesTable)
  9. Contract fixture comparison

Mutants (from brief; each has a named test that catches it):
  - other decoderManifestId accepted/ignored → test_other_manifest_id_refused (MUST 3)
  - pin dropped from row               → test_pin_on_row_when_pinned (MUST 4)
  - write before pin check             → test_invalid_pin_refused_nothing_written (MUST 4)
  - vehicles table scanned by coverage → test_no_vehicles_scan_on_create/validate (MUST 8)
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

LAMBDA_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..', 'lambda')
)
if LAMBDA_DIR not in sys.path:
    sys.path.insert(0, LAMBDA_DIR)

FIXTURES_DIR = pathlib.Path(__file__).parent / 'fixtures'

with patch.dict(os.environ, {
    'SIGNAL_CATALOG_TABLE': 'test-signal-catalog',
    'DATA_SOURCE_CONFIGS_TABLE': 'test-data-sources',
    'MANIFESTS_BUCKET': 'test-manifests',
    'CAMPAIGNS_TABLE': 'test-campaigns',
    'DEPLOYMENT_STAGE': 'test',
    'FWE_DECODER_MANIFEST_NAME': 'retired-base-v1',
    'AWS_DEFAULT_REGION': os.environ.get('AWS_DEFAULT_REGION', 'us-west-2'),
}):
    import data_processing_api as api

from tests.manifest_fakes import (  # noqa: E402
    RaisingVehiclesTable,
    fake_manifest_tables,
    model,
)

# ---------------------------------------------------------------------------
# Constants / helpers
# ---------------------------------------------------------------------------

BASELINE = 'retired-base-v1'
AZIMUTH_BASE = 'meridian-azimuth-v1'
WINDROSE_BASE = 'meridian-windrose-v1'  # unpublished

# retired-base-v1 is published but no model refers to it; WINDROSE not published → MANIFEST_UNRESOLVED.
_CTX_TABLES = fake_manifest_tables(
    {BASELINE: [1, 2, 3], AZIMUTH_BASE: [1, 2, 66]},
    models=[
        model('MERIDIAN-AZIMUTH', AZIMUTH_BASE),
        model('MERIDIAN-WINDROSE', WINDROSE_BASE),  # ref present but base not published
    ],
)
# Catalog does NOT include 66 (snapshot-only signal).
CATALOG_IDS = [1, 2, 3]

FIXED_TS = '2026-12-10T12:00:00+00:00'

CAMPAIGN_NAME = 'cms-fleet-telemetry-2c-test'


class _FixedDatetime(datetime):
    """Freeze datetime.now() to a fixed UTC instant for deterministic fixture writes."""
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)


def _catalog_mock():
    m = MagicMock()
    m.scan.return_value = {'Items': [{'signal_id': sid} for sid in CATALOG_IDS]}
    return m


def _campaigns_mock():
    t = MagicMock()
    t.meta.client.exceptions.ConditionalCheckFailedException = type('CCF', (Exception,), {})
    return t


def _cs_event(method, path, body, groups='connected-services'):
    return {
        'httpMethod': method,
        'path': path,
        'queryStringParameters': {},
        'body': json.dumps(body),
        'requestContext': {'authorizer': {'claims': {
            'cognito:groups': groups,
            'sub': 'test-sub',
            'aud': _CS_PORTAL_CLIENT,   # prompt 302: connected-services needs a CS-portal ID token
            'token_use': 'id',
        }}},
    }


_CS_PORTAL_CLIENT = 'cs-portal-client-test'
_ENV_PATCH = patch.dict(os.environ, {'CS_PORTAL_CLIENT_ID': _CS_PORTAL_CLIENT})


def setUpModule():
    _ENV_PATCH.start()


def tearDownModule():
    _ENV_PATCH.stop()


def _post_create(body, groups='connected-services'):
    return _cs_event('POST', '/campaigns', body, groups)


def _post_validate(body, groups='connected-services'):
    return _cs_event('POST', '/api/v1/campaigns/validate', body, groups)


# ---------------------------------------------------------------------------
# Shared base: patches all four DDB tables + vehicles
# ---------------------------------------------------------------------------

class _Base2c(unittest.TestCase):
    """Patches decoder_table, model_manifest_table, signal_catalog_table, campaigns_table, _vehicles_ddb."""

    def setUp(self):
        self.campaigns = _campaigns_mock()
        self._patches = [
            patch.object(api, 'campaigns_table', self.campaigns),
            patch.object(api, 'signal_catalog_table', _catalog_mock()),
            patch.object(api, 'decoder_table', _CTX_TABLES.decoder),
            patch.object(api, 'model_manifest_table', _CTX_TABLES.models),
            patch.object(api, '_vehicles_ddb', RaisingVehiclesTable()),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def _create(self, body):
        return api.handler(_post_create(body), {})

    def _validate(self, body):
        return api.handler(_post_validate(body), {})

    def _body(self, resp):
        return json.loads(resp['body'])


# ---------------------------------------------------------------------------
# MUST 1: decoderManifestId is optional
# ---------------------------------------------------------------------------

class TestNoDecoderManifestIdRequired(_Base2c):
    """2c D5: decoderManifestId absent → 201 / 200 ok; no decoderManifestId on row."""

    def test_create_without_decoder_manifest_id_succeeds(self):
        body = {'campaignName': CAMPAIGN_NAME,
                'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
                'signalsToCollect': [1]}
        resp = self._create(body)
        self.assertEqual(resp['statusCode'], 201, self._body(resp))
        self.campaigns.put_item.assert_called_once()
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertNotIn('decoderManifestId', item)

    def test_validate_without_decoder_manifest_id_ok(self):
        body = {'campaignName': CAMPAIGN_NAME,
                'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
                'signalsToCollect': [1]}
        resp = self._validate(body)
        self.assertEqual(resp['statusCode'], 200, self._body(resp))
        self.assertTrue(self._body(resp)['ok'])


# ---------------------------------------------------------------------------
# MUST 3: other decoderManifestId → 400 MANIFEST_ID_UNSUPPORTED, nothing written
# ---------------------------------------------------------------------------

class TestOtherManifestIdRefused(_Base2c):
    """Mutant: accept other decoderManifestId silently → test_other_manifest_id_refused MUST FAIL."""

    def test_other_manifest_id_refused_create(self):
        """decoderManifestId='retired-base-v0' → 400 MANIFEST_ID_UNSUPPORTED, nothing written."""
        body = {'campaignName': CAMPAIGN_NAME,
                'decoderManifestId': 'retired-base-v0',
                'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
                'signalsToCollect': [1]}
        resp = self._create(body)
        self.assertEqual(resp['statusCode'], 400, self._body(resp))
        b = self._body(resp)
        codes = [e.get('code') for e in b.get('errors', [])]
        self.assertIn('MANIFEST_ID_UNSUPPORTED', codes)
        self.campaigns.put_item.assert_not_called()

    def test_other_manifest_id_refused_validate(self):
        """decoderManifestId='retired-base-v0' → 400 MANIFEST_ID_UNSUPPORTED on validate."""
        body = {'campaignName': CAMPAIGN_NAME,
                'decoderManifestId': 'retired-base-v0',
                'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
                'signalsToCollect': [1]}
        resp = self._validate(body)
        self.assertEqual(resp['statusCode'], 400, self._body(resp))
        b = self._body(resp)
        codes = [e.get('code') for e in b.get('errors', [])]
        self.assertIn('MANIFEST_ID_UNSUPPORTED', codes)


# ---------------------------------------------------------------------------
# MUST 4: restrictToDecoderManifest pin
# ---------------------------------------------------------------------------

class TestPin(_Base2c):
    """
    Mutants:
      - drop pin from row       → test_pin_on_row_when_pinned MUST FAIL
      - write before pin check  → test_invalid_pin_refused_nothing_written MUST FAIL
    """

    def test_pin_on_row_when_pinned(self):
        """Valid pin → 201, restrictToDecoderManifest on written row."""
        body = {'campaignName': CAMPAIGN_NAME,
                'restrictToDecoderManifest': AZIMUTH_BASE,
                'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
                'signalsToCollect': [1]}
        resp = self._create(body)
        self.assertEqual(resp['statusCode'], 201, self._body(resp))
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertEqual(item.get('restrictToDecoderManifest'), AZIMUTH_BASE,
            'pin must be written to the row')

    def test_no_pin_on_row_when_unpinned(self):
        """No pin → restrictToDecoderManifest absent from written row."""
        body = {'campaignName': CAMPAIGN_NAME,
                'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
                'signalsToCollect': [1]}
        resp = self._create(body)
        self.assertEqual(resp['statusCode'], 201, self._body(resp))
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertNotIn('restrictToDecoderManifest', item,
            'pin key must be absent when no pin provided')

    def test_invalid_pin_refused_nothing_written(self):
        """Invalid pin (contains @) → 400 PIN_INVALID; nothing written.

        Mutant: write before pin check → put_item called → MUST FAIL.
        """
        body = {'campaignName': CAMPAIGN_NAME,
                'restrictToDecoderManifest': 'retired-base-v1@bad',
                'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
                'signalsToCollect': [1]}
        resp = self._create(body)
        self.assertEqual(resp['statusCode'], 400, self._body(resp))
        codes = [e.get('code') for e in self._body(resp).get('errors', [])]
        self.assertIn('PIN_INVALID', codes)
        self.campaigns.put_item.assert_not_called()

    def test_unpublished_pin_refused(self):
        """Pin naming an unpublished manifest → 400 PIN_NOT_PUBLISHED."""
        body = {'campaignName': CAMPAIGN_NAME,
                'restrictToDecoderManifest': WINDROSE_BASE,
                'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
                'signalsToCollect': [1]}
        resp = self._create(body)
        self.assertEqual(resp['statusCode'], 400, self._body(resp))
        codes = [e.get('code') for e in self._body(resp).get('errors', [])]
        self.assertIn('PIN_NOT_PUBLISHED', codes)
        self.campaigns.put_item.assert_not_called()


# ---------------------------------------------------------------------------
# MUST 5: coverageByModel in responses
# ---------------------------------------------------------------------------

class TestCoverageByModel(_Base2c):
    """coverageByModel present in create 201 and validate 200."""

    def test_create_has_coverage_by_model(self):
        body = {'campaignName': CAMPAIGN_NAME,
                'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
                'signalsToCollect': [1, 2]}
        resp = self._create(body)
        self.assertEqual(resp['statusCode'], 201, self._body(resp))
        b = self._body(resp)
        self.assertIn('coverageByModel', b)
        names = {e['modelManifestName'] for e in b['coverageByModel']}
        self.assertIn('MERIDIAN-AZIMUTH', names)
        self.assertIn('MERIDIAN-WINDROSE', names)

    def test_validate_has_coverage_by_model(self):
        body = {'campaignName': CAMPAIGN_NAME,
                'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
                'signalsToCollect': [1, 2]}
        resp = self._validate(body)
        self.assertEqual(resp['statusCode'], 200, self._body(resp))
        self.assertIn('coverageByModel', self._body(resp))

    def test_windrose_unpublished_is_unresolved(self):
        """WINDROSE is unpublished → MANIFEST_UNRESOLVED with its D3 reason; no fallback base (retire spec D3)."""
        body = {'campaignName': CAMPAIGN_NAME,
                'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
                'signalsToCollect': [1]}
        resp = self._create(body)
        b = self._body(resp)
        windrose = next(e for e in b['coverageByModel'] if e['modelManifestName'] == 'MERIDIAN-WINDROSE')
        self.assertIsNone(windrose['decoderManifest'])
        self.assertEqual(windrose['code'], 'MANIFEST_UNRESOLVED')
        self.assertEqual(windrose['unresolvedReason'], f'{WINDROSE_BASE} not published')
        self.assertNotIn('fallbackReason', windrose)


# ---------------------------------------------------------------------------
# MUST 6: CONDITION_SIGNAL_UNDECODABLE when condition in no in-use manifest
# ---------------------------------------------------------------------------

class TestConditionSignalUndecodable(unittest.TestCase):
    """A condition signal absent from every in-use manifest → 400 CONDITION_SIGNAL_UNDECODABLE.

    Signal 100: in catalog but NOT in any published base ([1,2,3], AZIMUTH [1,2,66]) → undecodable.
    """

    def setUp(self):
        self.campaigns = _campaigns_mock()
        # catalog includes 100; no snapshot has 100
        cat = MagicMock()
        cat.scan.return_value = {'Items': [{'signal_id': sid} for sid in CATALOG_IDS + [100]]}
        self._patches = [
            patch.object(api, 'campaigns_table', self.campaigns),
            patch.object(api, 'signal_catalog_table', cat),
            patch.object(api, 'decoder_table', _CTX_TABLES.decoder),
            patch.object(api, 'model_manifest_table', _CTX_TABLES.models),
            patch.object(api, '_vehicles_ddb', RaisingVehiclesTable()),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def _create(self, body):
        return api.handler(_post_create(body), {})

    def _validate(self, body):
        return api.handler(_post_validate(body), {})

    def _body(self, resp):
        return json.loads(resp['body'])

    def test_condition_undecodable_refused_create(self):
        """Signal 100 (in catalog, not in any snapshot) in condition → CONDITION_SIGNAL_UNDECODABLE."""
        body = {'campaignName': CAMPAIGN_NAME,
                'collectionScheme': {'type': 'CONDITION_BASED',
                                     'conditionExpression': 'signal(100) > 0',
                                     'triggerMode': 'RISING_EDGE'},
                'signalsToCollect': [1]}
        resp = self._create(body)
        self.assertEqual(resp['statusCode'], 400, self._body(resp))
        codes = [e.get('code') for e in self._body(resp).get('errors', [])]
        self.assertIn('CONDITION_SIGNAL_UNDECODABLE', codes)
        self.campaigns.put_item.assert_not_called()

    def test_condition_undecodable_refused_validate(self):
        """Same condition → validate returns ok=false with CONDITION_SIGNAL_UNDECODABLE."""
        body = {'campaignName': CAMPAIGN_NAME,
                'collectionScheme': {'type': 'CONDITION_BASED',
                                     'conditionExpression': 'signal(100) > 0',
                                     'triggerMode': 'RISING_EDGE'},
                'signalsToCollect': [1]}
        resp = self._validate(body)
        self.assertEqual(resp['statusCode'], 200, self._body(resp))
        b = self._body(resp)
        self.assertFalse(b['ok'])
        codes = [e.get('code') for e in b.get('errors', [])]
        self.assertIn('CONDITION_SIGNAL_UNDECODABLE', codes)


# ---------------------------------------------------------------------------
# MUST 7: Signal known via published snapshot (not in catalog) is accepted
# ---------------------------------------------------------------------------

class TestSnapshotSignalAccepted(_Base2c):
    """Signal 66: in AZIMUTH snapshot but NOT in catalog → accepted (not SIGNAL_UNKNOWN)."""

    def test_snapshot_only_signal_accepted_create(self):
        body = {'campaignName': CAMPAIGN_NAME,
                'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
                'signalsToCollect': [66]}
        resp = self._create(body)
        self.assertEqual(resp['statusCode'], 201, self._body(resp))

    def test_snapshot_only_signal_accepted_validate(self):
        body = {'campaignName': CAMPAIGN_NAME,
                'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
                'signalsToCollect': [66]}
        resp = self._validate(body)
        self.assertEqual(resp['statusCode'], 200, self._body(resp))
        # 66 is known only via the AZIMUTH snapshot (not in the catalog); accepted, not an error
        b = self._body(resp)
        self.assertTrue(b['ok'])


# ---------------------------------------------------------------------------
# MUST 8: No vehicles Scan (RaisingVehiclesTable in setUp)
# ---------------------------------------------------------------------------

class TestNoVehiclesScan(_Base2c):
    """Mutant: scan vehicles in coverage → RaisingVehiclesTable raises → MUST FAIL."""

    def test_no_vehicles_scan_on_create(self):
        """create_campaign must not scan the vehicles table (spec D5)."""
        body = {'campaignName': CAMPAIGN_NAME,
                'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
                'signalsToCollect': [1, 2]}
        # RaisingVehiclesTable is patched in setUp; any scan raises AssertionError
        resp = self._create(body)
        self.assertEqual(resp['statusCode'], 201, self._body(resp))

    def test_no_vehicles_scan_on_validate(self):
        body = {'campaignName': CAMPAIGN_NAME,
                'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
                'signalsToCollect': [1, 2]}
        resp = self._validate(body)
        self.assertEqual(resp['statusCode'], 200, self._body(resp))


# ---------------------------------------------------------------------------
# Contract fixture test
# ---------------------------------------------------------------------------

class TestContractFixture(_Base2c):
    """The create/validate responses must match the checked-in contract fixture."""

    _FIXTURE = json.loads((FIXTURES_DIR / 'contract_2c_create_validate.json').read_text())

    def test_create_contract(self):
        body = {'campaignName': CAMPAIGN_NAME,
                'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
                'signalsToCollect': [1, 2]}
        with patch('data_processing_api.datetime', _FixedDatetime):
            resp = self._create(body)
        self.assertEqual(resp['statusCode'], 201, self._body(resp))
        actual = json.loads(resp['body'])
        self.assertEqual(
            json.dumps(actual, sort_keys=True),
            json.dumps(self._FIXTURE['create'], sort_keys=True),
            'create response does not match contract fixture',
        )

    def test_validate_contract(self):
        body = {'campaignName': CAMPAIGN_NAME,
                'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
                'signalsToCollect': [1, 2]}
        resp = self._validate(body)
        self.assertEqual(resp['statusCode'], 200, self._body(resp))
        actual = json.loads(resp['body'])
        self.assertEqual(
            json.dumps(actual, sort_keys=True),
            json.dumps(self._FIXTURE['validate'], sort_keys=True),
            'validate response does not match contract fixture',
        )


# ---------------------------------------------------------------------------
# Retire spec T6.2c, mutant M4 (spec 2026-12-07-retire-cms-fleet-model D4 "Legacy decoderManifestId"):
# any non-blank decoderManifestId, a retired base included, is 400 MANIFEST_ID_UNSUPPORTED naming
# restrictToDecoderManifest, with no deprecated note and no write. RED until T7.4b.
# ---------------------------------------------------------------------------

_WRITE_METHODS = ('put_item', 'update_item', 'delete_item', 'batch_writer', 'transact_write_items')


class TestRetireLegacyManifestIdRefused(_Base2c):

    def _body_with(self, **kw):
        return {'campaignName': CAMPAIGN_NAME,
                'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
                'signalsToCollect': [1], **kw}

    def _assert_m4_refusal(self, resp):
        b = self._body(resp)
        self.assertEqual(resp['statusCode'], 400, b)
        errs = b.get('errors', [])
        self.assertIn('MANIFEST_ID_UNSUPPORTED', [e.get('code') for e in errs], b)
        self.assertTrue(any('restrictToDecoderManifest' in e.get('message', '') for e in errs), b)
        self.assertNotIn('deprecated', b)
        for m in _WRITE_METHODS:
            self.assertFalse(getattr(self.campaigns, m).called, f'{m} called on refusal')

    def test_retire_create_retired_base_refused(self):
        self._assert_m4_refusal(self._create(self._body_with(decoderManifestId='retired-base-v1')))

    def test_retire_create_control_without_field_succeeds(self):
        resp = self._create(self._body_with())
        self.assertEqual(resp['statusCode'], 201, self._body(resp))
        self.campaigns.put_item.assert_called_once()
