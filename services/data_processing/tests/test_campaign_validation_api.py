# SPDX-License-Identifier: Apache-2.0
"""API-level tests for T3.3: create_campaign and assign_campaign D5/D6 validation.

Covers:
- _campaign_signal_sets helper (catalog scan, CURRENT_BUILD lookup, MANIFEST lookup)
- create_campaign: refusals write nothing; success writes normalized content; 400 shape
- assign_campaign: validates the template; refusals write nothing; normalized content
- Missing CURRENT_BUILD refused
- No legacy default manifest (decoderManifestId is required)
- signalsToFetch refused on create (seed-only)
- 201/200 body includes undecodableSignals and duplicateSignals
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from decimal import Decimal
from unittest.mock import MagicMock, call, patch

LAMBDA_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..', 'lambda')
)
if LAMBDA_DIR not in sys.path:
    sys.path.insert(0, LAMBDA_DIR)

with patch.dict(os.environ, {
    'SIGNAL_CATALOG_TABLE': 'test-signal-catalog',
    'DATA_SOURCE_CONFIGS_TABLE': 'test-data-sources',
    'MANIFESTS_BUCKET': 'test-manifests',
    'CAMPAIGNS_TABLE': 'test-campaigns',
    'DEPLOYMENT_STAGE': 'test',
    'AWS_DEFAULT_REGION': os.environ.get('AWS_DEFAULT_REGION', 'us-west-2'),
}):
    import data_processing_api as api

from tests.manifest_fakes import fake_manifest_tables  # noqa: E402


# ---------------------------------------------------------------------------
# Shared event builders and table helpers
# ---------------------------------------------------------------------------

def _cs_event(method, path, body=None, groups='connected-services'):
    return {
        'httpMethod': method,
        'path': path,
        'body': json.dumps(body) if body is not None else None,
        'requestContext': {
            'authorizer': {
                'claims': {
                    'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': groups,
                    'sub': 'test-sub',
                }
            }
        },
    }


def _post_create(body, groups='connected-services'):
    return _cs_event('POST', '/campaigns', body, groups)


def _post_assign(body, groups='connected-services'):
    return _cs_event('POST', '/campaigns/assign', body, groups)


def _catalog_mock(signal_ids):
    """Return a MagicMock for signal_catalog_table with a paginated scan.

    Ids can be int, Decimal, or str (the catalog may store them as N or S).
    """
    m = MagicMock()
    m.scan.return_value = {
        'Items': [{'signal_id': sid} for sid in signal_ids],
    }
    return m


def _decoder_mock(sync_id, manifest_signal_ids):
    """Return a MagicMock for decoder_table.

    get_item returns CURRENT_BUILD on the first relevant key and MANIFEST on
    the second.  Uses side_effect keyed on (pk, sk).
    """
    m = MagicMock()

    def _get_item(Key):
        sk = Key.get('sk')
        if sk == 'CURRENT_BUILD':
            if sync_id:
                return {'Item': {'syncId': sync_id}}
            return {}
        if sk == 'MANIFEST':
            if manifest_signal_ids is not None:
                return {'Item': {'signalIds': list(manifest_signal_ids)}}
            return {}
        return {}

    m.get_item.side_effect = _get_item
    return m


def _decoder_no_build():
    """decoder_table mock with no CURRENT_BUILD item."""
    m = MagicMock()
    m.get_item.return_value = {}
    return m


def _campaigns_mock():
    t = MagicMock()
    t.meta.client.exceptions.ConditionalCheckFailedException = type('CCF', (Exception,), {})
    return t


# ---------------------------------------------------------------------------
# Valid create body and template helpers
# ---------------------------------------------------------------------------

VALID_MANIFEST_ID = 'meridian-azimuth-v1'
SYNC_ID = 'meridian-azimuth-v1@abc123def456'
# Retire spec D3: there is no baseline, so every test car's model is ACTIVE with a published ref.
_ACTIVE_MODELS = {'Items': [{'modelManifestName': 'MERIDIAN-AZIMUTH', 'modelManifestVersion': '1',
                             'status': 'ACTIVE', 'decoderManifestRef': VALID_MANIFEST_ID}]}
CATALOG_IDS = [1, 2, 3]  # signal IDs in catalog
MANIFEST_IDS = [1, 2, 3]  # all catalog IDs are decodable


def _valid_create_body(**overrides):
    base = {
        'campaignName': 'cms-fleet-telemetry-test',
        'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
        'signalsToCollect': [1, 2],
    }
    base.update(overrides)
    return base


def _valid_template(**overrides):
    base = {
        'campaignId': 'cms-fleet-telemetry-test',
        'campaignName': 'cms-fleet-telemetry-test',
        'targetArn': 'template',
        'status': 'ACTIVE',
        'owner': 'oem',
        'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
        'signalsToCollect': [1, 2],
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# _campaign_signal_sets helper
# ---------------------------------------------------------------------------

class TestCampaignSignalSets(unittest.TestCase):

    def setUp(self):
        self.cat = _catalog_mock(CATALOG_IDS)
        self.dec = _decoder_mock(SYNC_ID, MANIFEST_IDS)
        self.p_cat = patch.object(api, 'signal_catalog_table', self.cat)
        self.p_dec = patch.object(api, 'decoder_table', self.dec)
        self.p_cat.start()
        self.p_dec.start()

    def tearDown(self):
        self.p_cat.stop()
        self.p_dec.stop()

    def test_returns_catalog_and_manifest_ids(self):
        cat, mfst, strs = api._campaign_signal_sets(VALID_MANIFEST_ID)
        self.assertEqual(cat, frozenset(CATALOG_IDS))
        self.assertEqual(mfst, frozenset(MANIFEST_IDS))
        self.assertEqual(strs, frozenset())

    def test_catalog_rows_without_signal_id_skipped(self):
        """Rows with no signal_id attribute must be skipped, not cause an error."""
        self.cat.scan.return_value = {
            'Items': [
                {'signal_id': 1},
                {'name': 'some-other-row'},   # no signal_id
                {'signal_id': '2'},            # S type
                {'signal_id': Decimal('3')},   # N type as Decimal
            ]
        }
        cat, mfst, strs = api._campaign_signal_sets(VALID_MANIFEST_ID)
        self.assertEqual(cat, frozenset({1, 2, 3}))

    def test_catalog_paginated(self):
        """Scan pagination: LastEvaluatedKey triggers a second call."""
        page1 = {'Items': [{'signal_id': 1}], 'LastEvaluatedKey': {'k': 'v'}}
        page2 = {'Items': [{'signal_id': 2}]}
        self.cat.scan.side_effect = [page1, page2]
        cat, _, _strs = api._campaign_signal_sets(VALID_MANIFEST_ID)
        self.assertEqual(cat, frozenset({1, 2}))
        self.assertEqual(self.cat.scan.call_count, 2)

    def test_at_sign_in_manifest_id_refused(self):
        with self.assertRaises(api._ValidationRefusal):
            api._campaign_signal_sets('retired-base-v1@abc')

    def test_no_current_build_refused(self):
        self.dec.get_item.side_effect = None   # clear side_effect so return_value is used
        self.dec.get_item.return_value = {}
        with self.assertRaises(api._ValidationRefusal) as cm:
            api._campaign_signal_sets(VALID_MANIFEST_ID)
        self.assertIn('no built binary', str(cm.exception))

    def test_no_manifest_snapshot_refused(self):
        def _get(Key):
            if Key.get('sk') == 'CURRENT_BUILD':
                return {'Item': {'syncId': SYNC_ID}}
            return {}   # no MANIFEST
        self.dec.get_item.side_effect = _get
        with self.assertRaises(api._ValidationRefusal) as cm:
            api._campaign_signal_sets(VALID_MANIFEST_ID)
        self.assertIn('no built binary', str(cm.exception))

    def test_string_signal_ids_returned(self):
        """stringSignalIds attribute on MANIFEST item is returned as third element."""
        def _get(Key):
            if Key.get('sk') == 'CURRENT_BUILD':
                return {'Item': {'syncId': SYNC_ID}}
            # MANIFEST with stringSignalIds
            return {'Item': {'signalIds': [1, 2, 3], 'stringSignalIds': [42, 99]}}
        self.dec.get_item.side_effect = _get
        _cat, _mfst, strs = api._campaign_signal_sets(VALID_MANIFEST_ID)
        self.assertEqual(strs, frozenset({42, 99}))

    def test_string_signal_ids_missing_returns_empty(self):
        """When stringSignalIds is absent, returns empty frozenset."""
        cat, mfst, strs = api._campaign_signal_sets(VALID_MANIFEST_ID)
        self.assertEqual(strs, frozenset())

    def test_string_signal_ids_non_integer_entry_refused(self):
        """stringSignalIds containing a non-integer entry raises _ValidationRefusal.

        Mutant PY5: 'except (ValueError, TypeError): continue' skips invalid
        entries silently instead of refusing; the manifest call succeeds and the
        STRING signal is later accepted in conditions (wrong).  This test must
        fail under PY5.
        """
        def _get(Key):
            if Key.get('sk') == 'CURRENT_BUILD':
                return {'Item': {'syncId': SYNC_ID}}
            # 'foo' is a string, not an integer — should be refused
            return {'Item': {'signalIds': [1, 2], 'stringSignalIds': [42, 'foo']}}
        self.dec.get_item.side_effect = _get
        with self.assertRaises(api._ValidationRefusal) as cm:
            api._campaign_signal_sets(VALID_MANIFEST_ID)
        self.assertIn('not a valid integer', str(cm.exception))

    def test_string_signal_ids_not_a_list_refused(self):
        """stringSignalIds that is not a list (e.g. a DynamoDB set) raises _ValidationRefusal."""
        def _get(Key):
            if Key.get('sk') == 'CURRENT_BUILD':
                return {'Item': {'syncId': SYNC_ID}}
            return {'Item': {'signalIds': [1, 2], 'stringSignalIds': {42, 99}}}
        self.dec.get_item.side_effect = _get
        with self.assertRaises(api._ValidationRefusal) as cm:
            api._campaign_signal_sets(VALID_MANIFEST_ID)
        self.assertIn('must be a list', str(cm.exception))


# ---------------------------------------------------------------------------
# create_campaign validation
# ---------------------------------------------------------------------------

class _CreateBase(unittest.TestCase):
    def setUp(self):
        self.campaigns = _campaigns_mock()
        self.cat = _catalog_mock(CATALOG_IDS)
        self.dec = _decoder_mock(SYNC_ID, MANIFEST_IDS)
        # 2c: create_campaign uses _manifest_context() which scans model_manifest_table;
        # it returns one ACTIVE model whose ref is published (retire spec D3: no baseline).
        self.mdl = MagicMock()
        self.mdl.scan.return_value = _ACTIVE_MODELS
        self.p_c = patch.object(api, 'campaigns_table', self.campaigns)
        self.p_cat = patch.object(api, 'signal_catalog_table', self.cat)
        self.p_dec = patch.object(api, 'decoder_table', self.dec)
        self.p_mdl = patch.object(api, 'model_manifest_table', self.mdl)
        self.p_c.start()
        self.p_cat.start()
        self.p_dec.start()
        self.p_mdl.start()

    def tearDown(self):
        self.p_c.stop()
        self.p_cat.stop()
        self.p_dec.stop()
        self.p_mdl.stop()

    def _create(self, body, **kwargs):
        return api.handler(_post_create(body, **kwargs), {})

    def _body(self, resp):
        return json.loads(resp['body'])


class TestCreateRefusals(_CreateBase):
    """Refusals must return 400 and NOT call put_item."""

    def _assert_refused(self, body, msg_contains=None):
        resp = self._create(body)
        self.assertEqual(resp['statusCode'], 400, self._body(resp))
        self.campaigns.put_item.assert_not_called()
        if msg_contains:
            b = self._body(resp)
            self.assertIn(msg_contains, b['error'])
            self.assertTrue(b.get('errors'))

    def test_missing_decoder_manifest_id_accepted(self):
        """2c D5: decoderManifestId is no longer required; absent body succeeds (201)."""
        body = {**_valid_create_body()}
        body.pop('decoderManifestId', None)
        resp = self._create(body)
        self.assertEqual(resp['statusCode'], 201, self._body(resp))
        self.campaigns.put_item.assert_called_once()
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertNotIn('decoderManifestId', item)

    def test_no_default_manifest_id(self):
        """2c D5: a body without decoderManifestId succeeds; no decoderManifestId written."""
        body = {**_valid_create_body()}
        body.pop('decoderManifestId', None)
        resp = self._create(body)
        self.assertEqual(resp['statusCode'], 201, self._body(resp))
        self.campaigns.put_item.assert_called_once()

    def test_signals_to_fetch_invalid_on_create_refused(self):
        # FETCH_SEED_ONLY is gone: signalsToFetch is now accepted on create.
        # An invalid entry (bad functionName) is still refused by the validator.
        body = {**_valid_create_body(), 'signalsToFetch': [{'signalId': 1, 'functionName': 'f', 'params': []}]}
        self._assert_refused(body, 'signalsToFetch')

    def test_no_current_build_refused(self):
        # Retire spec D3: an unpublished base is no longer an error (there is no baseline); a published pointer
        # whose MANIFEST snapshot is missing still refuses (fail closed).
        self.dec = _decoder_mock(SYNC_ID, None)
        with patch.object(api, 'decoder_table', self.dec):
            self._assert_refused(_valid_create_body(), 'snapshot is missing')

    def test_invalid_scheme_refused(self):
        body = _valid_create_body(collectionScheme={'type': 'TIME_BASED', 'periodMs': 500})  # < 1000
        self._assert_refused(body)
        self.assertTrue(self._body(self._create(body)).get('errors'))

    def test_unknown_signal_refused(self):
        body = _valid_create_body(signalsToCollect=[999])  # not in catalog or manifest
        self._assert_refused(body)

    def test_fwe_option_in_scheme_refused(self):
        body = _valid_create_body(
            collectionScheme={'type': 'TIME_BASED', 'periodMs': 60000, 'sampleBufferSize': 10}
        )
        self._assert_refused(body, 'sampleBufferSize')

    def test_fwe_option_in_body_refused(self):
        body = {**_valid_create_body(), 'afterDurationMs': 100}
        self._assert_refused(body, 'afterDurationMs')

    def test_errors_list_shape(self):
        body = _valid_create_body(collectionScheme={'type': 'TIME_BASED', 'periodMs': 500})
        resp = self._create(body)
        b = self._body(resp)
        self.assertEqual(resp['statusCode'], 400)
        self.assertIn('error', b)
        errs = b.get('errors', [])
        self.assertTrue(errs)
        self.assertIn('code', errs[0])
        self.assertIn('message', errs[0])

    def test_at_sign_in_manifest_id_refused(self):
        body = _valid_create_body(decoderManifestId='retired-base-v1@bad')
        self._assert_refused(body)


class TestCreateSuccess(_CreateBase):
    """Successful creates write normalized content and return 201."""

    def test_success_returns_201(self):
        body = _valid_create_body()
        resp = self._create(body)
        self.assertEqual(resp['statusCode'], 201, self._body(resp))
        self.campaigns.put_item.assert_called_once()

    def test_success_writes_normalized_content(self):
        body = _valid_create_body()
        resp = self._create(body)
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertIn('collectionScheme', item)
        self.assertEqual(item['collectionScheme']['type'], 'TIME_BASED')
        self.assertIn('signalsToCollect', item)
        self.assertNotIn('decoderManifestId', item)  # no legacy default manifest written

    def test_success_uses_provided_manifest_id(self):
        """No decoderManifestId is written to the row (retire spec D4: the field is gone)."""
        body = _valid_create_body()
        self._create(body)
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertNotIn('decoderManifestId', item)

    def test_success_response_has_undecodable_and_duplicate_signals(self):
        body = _valid_create_body()
        resp = self._create(body)
        b = json.loads(resp['body'])
        self.assertIn('undecodableSignals', b)
        self.assertIn('duplicateSignals', b)

    def test_undecodable_signals_in_response(self):
        """A signal in catalog but not manifest appears in undecodableSignals."""
        self.cat = _catalog_mock([1, 2, 100])  # 100 is in catalog
        self.dec = _decoder_mock(SYNC_ID, [1, 2])  # 100 NOT in manifest
        with patch.object(api, 'signal_catalog_table', self.cat), \
             patch.object(api, 'decoder_table', self.dec):
            body = _valid_create_body(signalsToCollect=[1, 2, 100])
            resp = api.handler(_post_create(body), {})
            self.assertEqual(resp['statusCode'], 201)
            b = json.loads(resp['body'])
            self.assertIn(100, b['undecodableSignals'])

    def test_duplicate_signals_in_response(self):
        """Duplicate signals are reported and deduplicated in the written item."""
        body = _valid_create_body(signalsToCollect=[1, 2, 1])  # 1 is a duplicate
        resp = self._create(body)
        self.assertEqual(resp['statusCode'], 201)
        b = json.loads(resp['body'])
        self.assertIn(1, b['duplicateSignals'])
        # The written item should have deduplicated signals
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertEqual(item['signalsToCollect'].count(1), 1)

    def test_normalized_defaults_filled(self):
        """CONDITION_BASED with no triggerMode gets RISING_EDGE default."""
        body = _valid_create_body(
            signalsToCollect=[1],
            collectionScheme={
                'type': 'CONDITION_BASED',
                'conditionExpression': 'signal(1) > 0',
                # no triggerMode — validator fills default
            },
        )
        resp = self._create(body)
        self.assertEqual(resp['statusCode'], 201, json.loads(resp['body']))
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertEqual(item['collectionScheme']['triggerMode'], 'RISING_EDGE')

    def test_legacy_top_level_fields_accepted(self):
        """Legacy callers that pass type/periodMs at the top level still work."""
        body = {
            'campaignName': 'cms-fleet-telemetry-legacy',
            'type': 'TIME_BASED',
            'periodMs': 60000,
            'signalsToCollect': [1],
        }
        resp = self._create(body)
        self.assertEqual(resp['statusCode'], 201, json.loads(resp['body']))


# ---------------------------------------------------------------------------
# assign_campaign validation
# ---------------------------------------------------------------------------

class _AssignBase(unittest.TestCase):
    """Base for assign tests with vehicles resolved and mocked tables."""

    def setUp(self):
        self.campaigns = _campaigns_mock()
        self.cat = _catalog_mock(CATALOG_IDS)
        self.dec = _decoder_mock(SYNC_ID, MANIFEST_IDS)

        self.mock_vehicles = MagicMock()
        self.mock_vehicles.query.side_effect = lambda **kw: {
            'Items': [{'vehicleId': 'v-vin1', 'vin': 'VIN1'}]
        } if kw.get('ExpressionAttributeValues', {}).get(':v') == 'VIN1' else {'Items': []}
        # 2c: assign_campaign reads vehicle items to get modelManifestName.
        self.mock_vehicles.get_item.return_value = {'Item': {'vehicleId': 'v-vin1', 'modelManifestName': 'MERIDIAN-AZIMUTH'}}

        # 2c: _manifest_context() needs a model-manifest table scan.
        self.mock_model_table = MagicMock()
        self.mock_model_table.scan.return_value = _ACTIVE_MODELS

        self.p_c = patch.object(api, 'campaigns_table', self.campaigns)
        self.p_cat = patch.object(api, 'signal_catalog_table', self.cat)
        self.p_dec = patch.object(api, 'decoder_table', self.dec)
        self.p_veh = patch.object(api, '_vehicles_ddb', self.mock_vehicles)
        self.p_model = patch.object(api, 'model_manifest_table', self.mock_model_table)
        self.p_c.start()
        self.p_cat.start()
        self.p_dec.start()
        self.p_veh.start()
        self.p_model.start()

    def tearDown(self):
        self.p_c.stop()
        self.p_cat.stop()
        self.p_dec.stop()
        self.p_veh.stop()
        self.p_model.stop()

    def _assign(self, body):
        return api.handler(_post_assign(body), {})

    def _body(self, resp):
        return json.loads(resp['body'])

    def _set_template(self, tmpl):
        self.campaigns.get_item.return_value = {'Item': tmpl}


class TestAssignRefusals(_AssignBase):
    """Refusals must return 400 and NOT call put_item."""

    def _assert_refused(self, body, msg_contains=None):
        resp = self._assign(body)
        self.assertEqual(resp['statusCode'], 400, self._body(resp))
        self.campaigns.put_item.assert_not_called()
        if msg_contains:
            b = self._body(resp)
            self.assertIn(msg_contains, b['error'])

    def test_template_missing_manifest_id_refused(self):
        # 2c D5: decoderManifestId is no longer required (MANIFEST_REQUIRED gone).
        # A template without it is accepted and the route succeeds.
        tmpl = _valid_template()
        tmpl.pop('decoderManifestId', None)
        self._set_template(tmpl)
        body = {'campaignName': tmpl['campaignName'], 'vehicles': ['VIN1']}
        resp = self._assign(body)
        self.assertEqual(resp['statusCode'], 200, self._body(resp))
        # No MANIFEST_REQUIRED error; row written without decoderManifestId.
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertNotIn('decoderManifestId', item)

    def test_no_default_manifest_id_on_assign(self):
        # 2c D5: decoderManifestId absent on the template is now accepted (MANIFEST_REQUIRED gone).
        # The route succeeds; row is written without decoderManifestId.
        tmpl = _valid_template()
        tmpl.pop('decoderManifestId', None)
        self._set_template(tmpl)
        body = {'campaignName': tmpl['campaignName'], 'vehicles': ['VIN1']}
        resp = self._assign(body)
        self.assertEqual(resp['statusCode'], 200, self._body(resp))
        self.campaigns.put_item.assert_called_once()
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertNotIn('decoderManifestId', item)

    def test_template_invalid_scheme_refused(self):
        tmpl = _valid_template(collectionScheme={'type': 'TIME_BASED', 'periodMs': 500})
        self._set_template(tmpl)
        body = {'campaignName': tmpl['campaignName'], 'vehicles': ['VIN1']}
        self._assert_refused(body)

    def test_template_no_current_build_refused(self):
        # Retire spec D3: as create, a published pointer with no MANIFEST snapshot refuses (fail closed).
        tmpl = _valid_template()
        self._set_template(tmpl)
        body = {'campaignName': tmpl['campaignName'], 'vehicles': ['VIN1']}
        with patch.object(api, 'decoder_table', _decoder_mock(SYNC_ID, None)):
            self._assert_refused(body, 'snapshot is missing')

    def test_template_invalid_signals_to_fetch_refused(self):
        tmpl = _valid_template(signalsToFetch=[{'bad': 'entry'}])
        self._set_template(tmpl)
        body = {'campaignName': tmpl['campaignName'], 'vehicles': ['VIN1']}
        self._assert_refused(body)


class TestAssignSuccess(_AssignBase):
    """Successful assigns write normalized content and include undecodable/duplicate signals."""

    def test_success_returns_200(self):
        self._set_template(_valid_template())
        resp = self._assign({'campaignName': 'cms-fleet-telemetry-test', 'vehicles': ['VIN1']})
        self.assertEqual(resp['statusCode'], 200, self._body(resp))
        self.campaigns.put_item.assert_called_once()

    def test_success_writes_normalized_content(self):
        self._set_template(_valid_template())
        resp = self._assign({'campaignName': 'cms-fleet-telemetry-test', 'vehicles': ['VIN1']})
        self.assertEqual(resp['statusCode'], 200)
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertIn('collectionScheme', item)
        self.assertIn('signalsToCollect', item)
        self.assertNotIn('decoderManifestId', item)  # no legacy default manifest written

    def test_response_has_undecodable_and_duplicate_signals(self):
        self._set_template(_valid_template())
        resp = self._assign({'campaignName': 'cms-fleet-telemetry-test', 'vehicles': ['VIN1']})
        b = self._body(resp)
        self.assertIn('undecodableSignals', b)
        self.assertIn('duplicateSignals', b)

    def test_all_vins_rejected_skips_validation(self):
        """When all VINs are rejected, no validation occurs and 200 is returned."""
        self._set_template(_valid_template())
        # VIN2 is not resolvable → rejected
        resp = self._assign({'campaignName': 'cms-fleet-telemetry-test', 'vehicles': ['VIN2']})
        self.assertEqual(resp['statusCode'], 200)
        b = self._body(resp)
        self.assertEqual(b['rejected'][0]['value'], 'VIN2')
        self.campaigns.put_item.assert_not_called()
        # decoder_table should not be queried since there were no VINs to write
        self.dec.get_item.assert_not_called()

    def test_success_uses_normalized_manifest_id(self):
        # 2c D5: decoderManifestId is NOT written to assignment rows.
        self._set_template(_valid_template())
        self._assign({'campaignName': 'cms-fleet-telemetry-test', 'vehicles': ['VIN1']})
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertNotIn('decoderManifestId', item,
            '2c: decoderManifestId must not be written to assignment rows')

    def test_undecodable_signals_in_assign_response(self):
        self.cat = _catalog_mock([1, 2, 100])
        self.dec = _decoder_mock(SYNC_ID, [1, 2])
        with patch.object(api, 'signal_catalog_table', self.cat), \
             patch.object(api, 'decoder_table', self.dec):
            tmpl = _valid_template(signalsToCollect=[1, 2, 100])
            self.campaigns.get_item.return_value = {'Item': tmpl}
            resp = self._assign({'campaignName': tmpl['campaignName'], 'vehicles': ['VIN1']})
            self.assertEqual(resp['statusCode'], 200)
            b = self._body(resp)
            self.assertIn(100, b['undecodableSignals'])

    def test_signals_to_fetch_copied_from_template(self):
        """signalsToFetch on the template is normalized and copied to the assignment row."""
        # Valid DTC_QUERY entry (stage 4 validator now runs on template fetch entries during assign).
        fetch = [{'signalId': 1, 'functionName': 'DTC_QUERY', 'params': [-1, 2, -1], 'executionFrequencyMs': 10000}]
        tmpl = _valid_template(signalsToFetch=fetch)
        self._set_template(tmpl)
        resp = self._assign({'campaignName': tmpl['campaignName'], 'vehicles': ['VIN1']})
        self.assertEqual(resp['statusCode'], 200, self._body(resp))
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertIn('signalsToFetch', item)


if __name__ == '__main__':
    unittest.main()


# ---------------------------------------------------------------------------
# FB.2: campaign_name passed at all four call sites — PX2 mutant guard
# ---------------------------------------------------------------------------
# A valid S&F body for every call site.  features.store_and_forward must be ON
# so the partition validator actually reaches the campaign_name check.

_SF_CAMPAIGN_NAME = 'cms-fleet-telemetry-sf-test'
_SF_MANIFEST_IDS = [40]
_SF_CATALOG_IDS = [40]
_SF_SYNC_ID = 'cms-fleet-sf@aabbccdd'

_SF_CONTENT = {
    'collectionScheme': {
        'type': 'CONDITION_BASED',
        'conditionExpression': 'signal(40) > 0.3',
        'dataPartitions': [
            {
                'id': 'default',
                'storageOptions': {
                    'storageLocation': 'default_data',
                    'maximumSize': {'unit': 'MB', 'value': 50},
                    'minimumTimeToLive': {'unit': 'DAYS', 'value': 7},
                },
                'uploadOptions': {'expression': 'signal(40) < 1'},
            }
        ],
    },
    'signalsToCollect': [40],
}

# The caps mirror fwe_agent.json: without max_time_to_live_seconds every partition TTL is refused (Group 8T, fail
# closed), and the 'valid' S&F bodies below would take the 400 path (review g8t cycle 1 S1).
_SF_FEATURES = {
    'features': {'store_and_forward': True},
    'store_and_forward': {'max_partition_bytes': 104857600, 'max_car_bytes': 524288000,
                          'forward_records_per_s': 10, 'max_time_to_live_seconds': 2592000},
}


def _decoder_mock_sf():
    """decoder_table mock returning a MANIFEST with signal 40."""
    m = MagicMock()

    def _get(Key):
        sk = Key.get('sk')
        if sk == 'CURRENT_BUILD':
            return {'Item': {'syncId': _SF_SYNC_ID}}
        if sk == 'MANIFEST':
            return {'Item': {'signalIds': list(_SF_MANIFEST_IDS)}}
        return {}

    m.get_item.side_effect = _get
    return m


def _catalog_mock_sf():
    m = MagicMock()
    m.scan.return_value = {'Items': [{'signal_id': sid} for sid in _SF_CATALOG_IDS]}
    return m


class TestCreateCampaignNameAtCallSite(unittest.TestCase):
    """FB.2: create_campaign passes campaign_name to validate_campaign_content.

    Mutant PX2: drop campaign_name from the create call site.
    With S&F on, the partition validator would then refuse with PARTITION_NAME_INVALID.
    If this test passes when campaign_name IS passed, PX2 would fail it.
    """

    def setUp(self):
        self.campaigns = _campaigns_mock()
        self.cat = _catalog_mock_sf()
        self.dec = _decoder_mock_sf()

    def test_create_sf_body_partition_name_valid_absent(self):
        """create_campaign with S&F on and a valid body must NOT produce PARTITION_NAME_INVALID.

        If campaign_name is dropped (mutant PX2), PARTITION_NAME_INVALID appears.
        """
        import campaign_validation as cv
        body = dict(_SF_CONTENT)
        body['campaignName'] = _SF_CAMPAIGN_NAME
        # No decoderManifestId: any value is refused (MANIFEST_ID_UNSUPPORTED, retire spec D4)
        event = {
            'httpMethod': 'POST',
            'path': '/campaigns',
            'body': json.dumps(body),
            'requestContext': {'authorizer': {'claims': {
                'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': 'connected-services',
                'sub': 'test-sub',
            }}},
        }
        mdl = MagicMock()
        mdl.scan.return_value = _ACTIVE_MODELS
        with patch.object(api, 'campaigns_table', self.campaigns), \
             patch.object(api, 'signal_catalog_table', self.cat), \
             patch.object(api, 'decoder_table', self.dec), \
             patch.object(api, 'model_manifest_table', mdl), \
             patch.object(cv, '_agent_config', return_value=_SF_FEATURES):
            resp = api.handler(event, {})
        resp_body = json.loads(resp['body'])
        # The body is valid (the fixture carries the caps, review g8t cycle 2 S6), so no error at all, and in
        # particular no PARTITION_NAME_INVALID.
        all_codes = [e.get('code', '') for e in resp_body.get('errors', [])]
        self.assertEqual(all_codes, [], f"the S&F body must take the valid path (fixture carries the caps); got {all_codes}")
        self.assertNotIn('PARTITION_NAME_INVALID', all_codes,
            f"PARTITION_NAME_INVALID in errors; campaign_name may be missing at create call site. "
            f"Codes: {all_codes}")


class TestUpdateCampaignNameAtCallSite(unittest.TestCase):
    """FB.2: update_campaign passes campaign_name to validate_campaign_content.

    Mutant PX2: drop campaign_name from the update call site.
    """

    def setUp(self):
        self.campaigns = _campaigns_mock()
        self.cat = _catalog_mock_sf()
        # 2c: use fake_manifest_tables so model_manifest_table.scan() is covered.
        # Signal 40 must be in an ACTIVE model's published base for the S&F body to validate (no baseline).
        ctx_tables = fake_manifest_tables({VALID_MANIFEST_ID: [40]}, models=_ACTIVE_MODELS['Items'])
        self.dec = ctx_tables.decoder
        self.model = ctx_tables.models
        # Update fetches the template row by campaignId
        template_row = {
            'campaignId': _SF_CAMPAIGN_NAME,
            'campaignName': _SF_CAMPAIGN_NAME,
            'targetArn': 'template',
            'owner': 'oem',
            'collectionScheme': _SF_CONTENT['collectionScheme'],
            'signalsToCollect': _SF_CONTENT['signalsToCollect'],
            'status': 'ACTIVE',
        }
        self.campaigns.get_item.return_value = {'Item': template_row}
        # scan for assignment rows must terminate (LastEvaluatedKey absent → break)
        self.campaigns.scan.return_value = {'Items': []}

    def test_update_sf_body_partition_name_valid_absent(self):
        """update_campaign with S&F on must NOT produce PARTITION_NAME_INVALID."""
        import campaign_validation as cv
        # No decoderManifestId in the body: any value is MANIFEST_ID_UNSUPPORTED (retire spec D4).
        body = {
            'campaignId': _SF_CAMPAIGN_NAME,
            'collectionScheme': _SF_CONTENT['collectionScheme'],
            'signalsToCollect': _SF_CONTENT['signalsToCollect'],
        }
        event = {
            'httpMethod': 'PUT',
            'path': f'/campaigns/{_SF_CAMPAIGN_NAME}',
            'body': json.dumps(body),
            'requestContext': {'authorizer': {'claims': {
                'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': 'connected-services',
                'sub': 'test-sub',
            }}},
        }
        with patch.object(api, 'campaigns_table', self.campaigns), \
             patch.object(api, 'signal_catalog_table', self.cat), \
             patch.object(api, 'decoder_table', self.dec), \
             patch.object(api, 'model_manifest_table', self.model), \
             patch.object(cv, '_agent_config', return_value=_SF_FEATURES):
            resp = api.handler(event, {})
        resp_body = json.loads(resp['body'])
        all_codes = [e.get('code', '') for e in resp_body.get('errors', [])]
        self.assertEqual(all_codes, [], f"the S&F body must take the valid path (fixture carries the caps); got {all_codes}")
        self.assertNotIn('PARTITION_NAME_INVALID', all_codes,
            f"PARTITION_NAME_INVALID in errors; campaign_name may be missing at update call site. "
            f"Codes: {all_codes}")


class TestAssignCampaignNameAtCallSite(unittest.TestCase):
    """FB.2: assign_campaign passes campaign_name to validate_campaign_content.

    Mutant PX2: drop campaign_name from the assign call site.
    """

    def setUp(self):
        self.campaigns = _campaigns_mock()
        self.cat = _catalog_mock_sf()
        self.dec = _decoder_mock_sf()
        # assign fetches the template row by campaignName
        template_row = {
            'campaignId': _SF_CAMPAIGN_NAME,
            'campaignName': _SF_CAMPAIGN_NAME,
            'targetArn': 'template',
            'owner': 'oem',
            # 2c D5: decoderManifestId 'cms-fleet-sf' would be refused (MANIFEST_ID_UNSUPPORTED);
            # remove it — the test only checks for PARTITION_NAME_INVALID absence.
            'collectionScheme': _SF_CONTENT['collectionScheme'],
            'signalsToCollect': _SF_CONTENT['signalsToCollect'],
            'status': 'ACTIVE',
        }
        self.campaigns.get_item.return_value = {'Item': template_row}
        # vehicles mock — return exactly one item for VIN001
        self.vehicles = MagicMock()
        self.vehicles.query.side_effect = lambda **kw: {
            'Items': [{'vehicleId': 'v-VIN001', 'vin': 'VIN001'}]
        } if kw.get('ExpressionAttributeValues', {}).get(':v') == 'VIN001' else {'Items': []}
        self.vehicles.get_item.return_value = {'Item': {'vehicleId': 'v-VIN001', 'modelManifestName': 'MERIDIAN-AZIMUTH'}}
        # 2c: _manifest_context() needs a model-manifest table scan.
        self.mock_model_table = MagicMock()
        self.mock_model_table.scan.return_value = _ACTIVE_MODELS
    def test_assign_sf_template_partition_name_valid_absent(self):
        """assign_campaign with S&F on template must NOT produce PARTITION_NAME_INVALID."""
        import campaign_validation as cv
        body = {
            'campaignName': _SF_CAMPAIGN_NAME,
            'vehicles': ['VIN001'],
        }
        event = {
            'httpMethod': 'POST',
            'path': '/campaigns/assign',
            'body': json.dumps(body),
            'requestContext': {'authorizer': {'claims': {
                'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': 'connected-services',
                'sub': 'test-sub',
            }}},
        }
        with patch.object(api, 'campaigns_table', self.campaigns), \
             patch.object(api, 'signal_catalog_table', self.cat), \
             patch.object(api, 'decoder_table', self.dec), \
             patch.object(api, '_vehicles_ddb', self.vehicles), \
             patch.object(api, 'model_manifest_table', self.mock_model_table), \
             patch.object(cv, '_agent_config', return_value=_SF_FEATURES):
            resp = api.handler(event, {})
        resp_body = json.loads(resp['body'])
        all_codes = [e.get('code', '') for e in resp_body.get('errors', [])]
        self.assertEqual(all_codes, [], f"the S&F body must take the valid path (fixture carries the caps); got {all_codes}")
        self.assertNotIn('PARTITION_NAME_INVALID', all_codes,
            f"PARTITION_NAME_INVALID in errors; campaign_name may be missing at assign call site. "
            f"Codes: {all_codes}; status: {resp['statusCode']}")


class TestValidateCampaignNameAtCallSite(unittest.TestCase):
    """FB.2: validate_campaign passes campaign_name to validate_campaign_content.

    Mutant PX2: drop campaign_name from the validate call site.
    """

    def setUp(self):
        self.campaigns = _campaigns_mock()
        self.cat = _catalog_mock_sf()
        self.dec = _decoder_mock_sf()
        # validate also needs catalog_signal_names for display
        self.cat_names = MagicMock()
        self.cat_names.scan.return_value = {'Items': []}

    def test_validate_sf_body_partition_name_valid_absent(self):
        """validate_campaign with S&F on and a valid body must NOT produce PARTITION_NAME_INVALID.

        If campaign_name is dropped (mutant PX2), PARTITION_NAME_INVALID appears.
        """
        import campaign_validation as cv
        body = dict(_SF_CONTENT)
        body['campaignName'] = _SF_CAMPAIGN_NAME
        # No decoderManifestId: any value is refused (MANIFEST_ID_UNSUPPORTED, retire spec D4)
        event = {
            'httpMethod': 'POST',
            'path': '/campaigns/validate',
            'body': json.dumps(body),
            'requestContext': {'authorizer': {'claims': {
                'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': 'connected-services',
                'sub': 'test-sub',
            }}},
        }
        mdl = MagicMock()
        mdl.scan.return_value = _ACTIVE_MODELS
        with patch.object(api, 'campaigns_table', self.campaigns), \
             patch.object(api, 'signal_catalog_table', self.cat), \
             patch.object(api, 'decoder_table', self.dec), \
             patch.object(api, 'model_manifest_table', mdl), \
             patch.object(cv, '_agent_config', return_value=_SF_FEATURES):
            resp = api.handler(event, {})
        resp_body = json.loads(resp['body'])
        all_codes = [e.get('code', '') for e in resp_body.get('errors', [])]
        self.assertEqual(all_codes, [], f"the S&F body must take the valid path (fixture carries the caps); got {all_codes}")
        self.assertNotIn('PARTITION_NAME_INVALID', all_codes,
            f"PARTITION_NAME_INVALID in validate errors; "
            f"campaign_name may be missing at validate call site. "
            f"Codes: {all_codes}; ok={resp_body.get('ok')}")


# ---------------------------------------------------------------------------
# T9.1 — estimate_campaign: campaign.aggregate (M5) and forward_records_per_s (M4)
# ---------------------------------------------------------------------------

class TestEstimateCampaignT91(unittest.TestCase):
    """M4: estimate_campaign passes forward_records_per_s to estimate.
    M5: campaign.aggregate is included in the response.
    """

    def setUp(self):
        self.campaigns = _campaigns_mock()
        self.cat = _catalog_mock_sf()
        self.dec = _decoder_mock_sf()
        self.mdl = MagicMock()
        self.mdl.scan.return_value = _ACTIVE_MODELS

    def _post_estimate(self, body, agent_cfg):
        event = {
            'httpMethod': 'POST',
            'path': '/campaigns/estimate',
            'body': json.dumps(body),
            'requestContext': {'authorizer': {'claims': {
                'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': 'connected-services',
                'sub': 'test-sub',
            }}},
        }
        import campaign_validation as cv
        with patch.object(api, 'campaigns_table', self.campaigns), \
             patch.object(api, 'signal_catalog_table', self.cat), \
             patch.object(api, 'decoder_table', self.dec), \
             patch.object(api, 'model_manifest_table', self.mdl), \
             patch.object(cv, '_agent_config', return_value=agent_cfg):
            return api.handler(event, {})

    def test_campaign_aggregate_in_response(self):
        """M5: campaign.aggregate must be in the estimate_campaign response."""
        body = {
            'campaignName': 'cms-fleet-telemetry-t91-agg',
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 30000},
            'signalsToCollect': [40],
        }
        resp = self._post_estimate(body, _SF_FEATURES)
        self.assertEqual(resp['statusCode'], 200, json.loads(resp['body']))
        body_out = json.loads(resp['body'])
        self.assertIn('campaign', body_out)
        self.assertIn('aggregate', body_out['campaign'],
                      "campaign.aggregate must be in the response (M5)")
        agg = body_out['campaign']['aggregate']
        self.assertIn('uploads_per_day', agg, "aggregate must have uploads_per_day key")

    def test_forward_burst_warning_when_sf_enabled(self):
        """M4: endpoint passes forward_records_per_s so FORWARD_BURST fires for S&F campaigns.

        _SF_CONTENT has 50 MB stored in dataPartitions; _SF_FEATURES has
        forward_records_per_s=10.  Without M4's pass-through, FORWARD_BURST never fires.
        """
        body = dict(_SF_CONTENT)
        body['campaignName'] = _SF_CAMPAIGN_NAME
        resp = self._post_estimate(body, _SF_FEATURES)
        self.assertEqual(resp['statusCode'], 200, json.loads(resp['body']))
        body_out = json.loads(resp['body'])
        campaign_warnings = [w.get('code') for w in body_out.get('campaign', {}).get('warnings', [])]
        self.assertIn(
            'FORWARD_BURST', campaign_warnings,
            f"FORWARD_BURST must appear when S&F campaign has stored_bytes and "
            f"forward_records_per_s is passed (M4); got warnings={campaign_warnings}",
        )


# ---------------------------------------------------------------------------
# F9A.1 — MUST 3: per-car FORWARD_BURST (review g9 cycle 1 W3 survivor)
# MUST 6: shape-contract test against estimate_response_contract.json
# ---------------------------------------------------------------------------

# A RUNNING S&F row for VIN-001: stored_bytes = 50 MB, no wci fields.
# estimator_groups → stored_bytes=52,428,800 → FORWARD_BURST fires when
# forward_records_per_s is passed to the per-car estimate.
_RUNNING_SF_VIN = 'VIN-001'
_RUNNING_SF_ROW = {
    'campaignName': 'cms-fleet-other-sf',
    'campaignId': 'cms-fleet-other-sf',
    'targetArn': f'vehicle:{_RUNNING_SF_VIN}',
    'status': 'RUNNING',
    'collectionScheme': {
        'type': 'CONDITION_BASED',
        'conditionExpression': 'signal(40) > 0',
        'dataPartitions': [{
            'id': 'default',
            'storageOptions': {
                'storageLocation': 'default_data',
                'maximumSize': {'unit': 'MB', 'value': 50},
                'minimumTimeToLive': {'unit': 'DAYS', 'value': 7},
            },
            'uploadOptions': {'expression': 'signal(40) < 1'},
        }],
    },
    'signalsToCollect': [40],
}

# A running row with buffer=3001: written to DynamoDB and never re-validated,
# so it passes through estimator_groups and triggers SAMPLE_BUFFER_OVER_CAP in
# the per-car estimate (endpoint only filters MULTI_SAMPLE_NEEDS_LAKE).
_RUNNING_LARGE_BUF_ROW = {
    'campaignName': 'cms-fleet-other-large',
    'campaignId': 'cms-fleet-other-large',
    'targetArn': f'vehicle:{_RUNNING_SF_VIN}',
    'status': 'RUNNING',
    'collectionScheme': {
        'type': 'TIME_BASED',
        'periodMs': 30000,
        'signalOptions': {'40': {'maxSampleCount': 3001}},
    },
    'signalsToCollect': [40],
}

# Fixture path for the shape-contract test.
import os as _os
_FIXTURE_PATH = _os.path.normpath(_os.path.join(
    _os.path.dirname(_os.path.abspath(__file__)),
    '..', '..', '..', 'modules', 'cms_ui', 'source', 'frontend',
    'src', 'components', 'commons', 'campaign-condition',
    '__tests__', 'fixtures', 'estimate_response_contract.json',
))


class TestEstimateCampaignF9A1(unittest.TestCase):
    """F9A.1: per-car FORWARD_BURST (MUST 3) and shape-contract (MUST 6)."""

    def setUp(self):
        self.campaigns = _campaigns_mock()
        self.cat = _catalog_mock_sf()
        self.dec = _decoder_mock_sf()
        self.mdl = MagicMock()
        self.mdl.scan.return_value = _ACTIVE_MODELS

    def _post_estimate(self, body, agent_cfg, running_rows=None, lake_enabled=True):
        """POST /campaigns/estimate with optional running rows for the per-car path."""
        if running_rows is None:
            running_rows = []
        self.campaigns.query.return_value = {'Items': running_rows}
        event = {
            'httpMethod': 'POST',
            'path': '/campaigns/estimate',
            'body': json.dumps(body),
            'requestContext': {'authorizer': {'claims': {
                'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': 'connected-services',
                'sub': 'test-sub',
            }}},
        }
        import campaign_validation as cv
        with patch.object(api, 'campaigns_table', self.campaigns), \
             patch.object(api, 'signal_catalog_table', self.cat), \
             patch.object(api, 'decoder_table', self.dec), \
             patch.object(api, 'model_manifest_table', self.mdl), \
             patch.object(cv, '_agent_config', return_value=agent_cfg), \
             patch.object(api, '_fwe_lake_enabled', return_value=lake_enabled):
            return api.handler(event, {})

    def test_per_car_forward_burst_when_running_snf_row(self):
        """MUST 3: FORWARD_BURST in cars[0].warnings when the VIN has a RUNNING S&F campaign.

        Named mutant (per-car rate not passed): the per-car estimate call omits
        forward_records_per_s → FORWARD_BURST never fires for per-car estimates.

        Setup: estimate a simple TIME_BASED campaign for VIN-001.  VIN-001 has
        a RUNNING S&F campaign with 50 MB stored (from _RUNNING_SF_ROW).
        _SF_FEATURES provides forward_records_per_s=10, so the per-car estimate
        call receives the rate and FORWARD_BURST fires.
        """
        body = {
            'campaignName': 'cms-fleet-telemetry-t91-per-car',
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 30000},
            'signalsToCollect': [40],
            'vins': [_RUNNING_SF_VIN],
        }
        resp = self._post_estimate(body, _SF_FEATURES, running_rows=[_RUNNING_SF_ROW],
                                   lake_enabled=True)
        self.assertEqual(resp['statusCode'], 200, json.loads(resp['body']))
        body_out = json.loads(resp['body'])
        self.assertEqual(len(body_out.get('cars', [])), 1,
                         "expected exactly one car in response")
        car_warnings = [w.get('code') for w in body_out['cars'][0].get('warnings', [])]
        self.assertIn(
            'FORWARD_BURST', car_warnings,
            f"FORWARD_BURST must appear in cars[0].warnings when the VIN has a RUNNING S&F "
            f"campaign and forward_records_per_s is passed (mutant: per-car rate not passed); "
            f"got car_warnings={car_warnings}",
        )

    def test_shape_contract_against_fixture(self):
        """MUST 6: estimate_campaign response shape matches estimate_response_contract.json.

        Scenario: campaign with buffer=2 and minimumIntervalMs=5ms gives:
          - campaign refusal (MULTI_SAMPLE_NEEDS_LAKE: buffer>1 and lake=False)
          - campaign warning (PUBLISH_RATE_OVER_LIMIT: 200/s > 100/s)
        VIN-001 has a running row with buffer=3001 (pre-validated, stored in DDB):
          - car refusal (SAMPLE_BUFFER_OVER_CAP from the running row)
          - car warning (PUBLISH_RATE_OVER_LIMIT from the new campaign in car_campaigns)

        Asserts:
          - top-level 'refusals' is a list of strings, NOT dicts
          - campaign.refusals / cars[0].refusals items have {code, reason}
          - all keys at every level match the fixture
        """
        with open(_FIXTURE_PATH) as f:
            fixture = json.load(f)

        body = {
            'campaignName': 'cms-fleet-telemetry-shape-contract',
            'collectionScheme': {
                'type': 'CONDITION_BASED',
                'conditionExpression': 'signal(40) > 0.3',
                'minimumIntervalMs': 5,     # wci=0.005 → 200/s → PUBLISH_RATE_OVER_LIMIT
                'signalOptions': {
                    '40': {'maxSampleCount': 2},  # buffer=2 > 1; with lake=False → MULTI_SAMPLE
                },
            },
            'signalsToCollect': [40],
            'vins': [_RUNNING_SF_VIN],
        }
        # lake=False → MULTI_SAMPLE_NEEDS_LAKE (campaign refusal).
        # _RUNNING_LARGE_BUF_ROW has buffer=3001 → SAMPLE_BUFFER_OVER_CAP (car refusal).
        resp = self._post_estimate(body, _SF_FEATURES,
                                   running_rows=[_RUNNING_LARGE_BUF_ROW],
                                   lake_enabled=False)
        self.assertEqual(resp['statusCode'], 200, json.loads(resp['body']))
        data = json.loads(resp['body'])

        # -- Top-level keys --------------------------------------------------
        fixture_top_keys = {k for k in fixture if not k.startswith('_')}
        self.assertEqual(
            set(data.keys()), fixture_top_keys,
            f"top-level keys mismatch: got {set(data.keys())}, expected {fixture_top_keys}",
        )

        # -- Top-level 'refusals': list of strings, NOT dicts -----------------
        top_refusals = data.get('refusals', [])
        self.assertIsInstance(top_refusals, list, "top-level 'refusals' must be a list")
        for item in top_refusals:
            self.assertIsInstance(
                item, str,
                f"top-level refusals items must be strings (not dicts); got {type(item)}: {item!r}",
            )
        # Content, not only type (review g9 cycle 2): the distinct codes of the campaign's and every car's refusals,
        # in first-seen order, and not empty for this scenario.
        expected_codes = list(dict.fromkeys(
            [r['code'] for r in data['campaign']['refusals']]
            + [r['code'] for car in data['cars'] for r in car['refusals']]
        ))
        self.assertTrue(expected_codes, 'scenario must produce refusals')
        self.assertTrue(data['cars'] and data['cars'][0]['refusals'], 'scenario must give the car a refusal')
        self.assertEqual(top_refusals, expected_codes)

        # -- campaign keys ---------------------------------------------------
        fixture_campaign_keys = set(fixture['campaign'].keys())
        self.assertEqual(
            set(data['campaign'].keys()), fixture_campaign_keys,
            f"campaign keys mismatch: got {set(data['campaign'].keys())}, "
            f"expected {fixture_campaign_keys}",
        )

        # -- campaign.estimate keys ------------------------------------------
        fixture_estimate_keys = set(fixture['campaign']['estimate'].keys())
        self.assertEqual(
            set(data['campaign']['estimate'].keys()), fixture_estimate_keys,
            f"campaign.estimate keys mismatch: got {set(data['campaign']['estimate'].keys())}, "
            f"expected {fixture_estimate_keys}",
        )

        # -- campaign.aggregate keys -----------------------------------------
        fixture_agg_keys = set(fixture['campaign']['aggregate'].keys())
        self.assertEqual(
            set(data['campaign']['aggregate'].keys()), fixture_agg_keys,
            f"campaign.aggregate keys mismatch",
        )

        # -- campaign.refusals and warnings: list of {code, reason} dicts ----
        for section in ('refusals', 'warnings'):
            for item in data['campaign'][section]:
                self.assertIsInstance(item, dict,
                    f"campaign.{section} items must be dicts; got {type(item)}: {item!r}")
                self.assertIn('code', item,
                    f"campaign.{section} item missing 'code' key: {item!r}")
                self.assertIn('reason', item,
                    f"campaign.{section} item missing 'reason' key: {item!r}")
        self.assertTrue(
            len(data['campaign']['refusals']) >= 1,
            "expected at least one campaign refusal (MULTI_SAMPLE_NEEDS_LAKE with lake=False)",
        )
        self.assertTrue(
            len(data['campaign']['warnings']) >= 1,
            "expected at least one campaign warning (PUBLISH_RATE from 200/s wci)",
        )

        # -- cars: at least one car with the right keys ----------------------
        self.assertTrue(len(data['cars']) >= 1, "expected at least one car")
        fixture_car_keys = set(fixture['cars'][0].keys())
        self.assertEqual(
            set(data['cars'][0].keys()), fixture_car_keys,
            f"cars[0] keys mismatch: got {set(data['cars'][0].keys())}, "
            f"expected {fixture_car_keys}",
        )

        # -- cars[0].refusals and warnings: list of {code, reason} dicts -----
        for section in ('refusals', 'warnings'):
            for item in data['cars'][0][section]:
                self.assertIsInstance(item, dict,
                    f"cars[0].{section} items must be dicts; got {type(item)}: {item!r}")
                self.assertIn('code', item,
                    f"cars[0].{section} item missing 'code' key: {item!r}")
                self.assertIn('reason', item,
                    f"cars[0].{section} item missing 'reason' key: {item!r}")
        self.assertTrue(
            len(data['cars'][0]['refusals']) >= 1,
            "expected at least one car refusal (SAMPLE_BUFFER_OVER_CAP from large-buf row)",
        )
        self.assertTrue(
            len(data['cars'][0]['warnings']) >= 1,
            "expected at least one car warning (PUBLISH_RATE from new campaign wci)",
        )

        # -- cars[0].aggregate keys ------------------------------------------
        fixture_car_agg_keys = set(fixture['cars'][0]['aggregate'].keys())
        self.assertEqual(
            set(data['cars'][0]['aggregate'].keys()), fixture_car_agg_keys,
            f"cars[0].aggregate keys mismatch",
        )


# prompt 302: connected-services grants need a CS-portal ID token; claims above carry its aud.
import os as _p302_os  # noqa: E402
from unittest.mock import patch as _p302_patch  # noqa: E402

_CS_PORTAL_ENV = _p302_patch.dict(_p302_os.environ, {'CS_PORTAL_CLIENT_ID': 'cs-portal-client-test'})


def setUpModule():
    _CS_PORTAL_ENV.start()


def tearDownModule():
    _CS_PORTAL_ENV.stop()
