"""T4.3: signalsToFetch accepted on create/edit/validate/assign; ACTIVE_DTCS_NEEDS_LAKE gate.

MUSTs:
  1. create, edit (PUT), dry-run validate, and assign accept signalsToFetch that passes
     validate_campaign_content; FETCH_SEED_ONLY is gone.
     Edit replaces the whole list (absent key keeps stored, empty list clears, null refused).
     Validation errors → 400 with validator codes; FETCH_ALWAYS_INTERVAL warning appears
     in validate's warnings list.
  2. Normalized signalsToFetch is what gets written (template row and assignment row).
  3. diagnosticsMode SEND_ACTIVE_DTCS refused with ACTIVE_DTCS_NEEDS_LAKE when lake is
     off (create, edit, validate, assign); accepted when lake is on and feature is on.
  4. A refused request writes nothing (put_item/update_item not called).

Mutants (each confirmed to fail a named test):
  MUTANT-EDIT-APPENDS: edit appends to stored list instead of replacing
      => test_edit_signalstofetch_replaces_stored
  MUTANT-FETCH-DROPPED: signalsToFetch dropped from written row (create / assign)
      => test_create_writes_normalized_fetch, test_assign_propagates_fetch
  MUTANT-LAKE-SKIP-ASSIGN: lake check skipped on assign
      => test_active_dtcs_refused_on_assign_lake_off
  MUTANT-FETCH-SEED-ONLY-KEPT: FETCH_SEED_ONLY refusal kept on PUT
      => test_edit_signalstofetch_replaces_stored
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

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

from tests.manifest_fakes import fake_manifest_tables, model, RaisingVehiclesTable  # noqa: E402

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

CAMPAIGN_NAME = 'cms-fleet-telemetry-s4'
_SCHEME = {'type': 'TIME_BASED', 'periodMs': 60000}
# Signal 10 is both a collected signal and a string (DTC_INFO) signal in the manifest.
_SIG_ID = 10
_SIGNALS = [_SIG_ID]

# A minimal valid DTC_QUERY signalsToFetch entry for signalId 10.
_VALID_FETCH = [
    {
        'signalId': _SIG_ID,
        'functionName': 'DTC_QUERY',
        'params': [-1, 2, -1],
        'executionFrequencyMs': 10000,
    }
]

# A second valid fetch entry for replacement tests.
_VALID_FETCH_2 = [
    {
        'signalId': _SIG_ID,
        'functionName': 'DTC_QUERY',
        'params': [-1, 4, -1],
        'executionFrequencyMs': 20000,
    }
]

# ACTIVE_DTCS campaign scheme
_ACTIVE_DTCS_SCHEME = {**_SCHEME, 'diagnosticsMode': 'SEND_ACTIVE_DTCS'}

# Agent config with uds_dtc_fetch=true and include_active_dtcs=true (for lake-on tests).
_FETCH_FEATURES = {'features': {'uds_dtc_fetch': True, 'include_active_dtcs': True}}
# Agent config with include_active_dtcs=false (default for lake-off active_dtcs tests).
_ACTIVE_DTCS_OFF_FEATURES = {'features': {'uds_dtc_fetch': True, 'include_active_dtcs': False}}
# Agent config with include_active_dtcs=true (feature on; lake gate still applies).
_ACTIVE_DTCS_ON_FEATURES = {'features': {'uds_dtc_fetch': True, 'include_active_dtcs': True}}


# ---------------------------------------------------------------------------
# Event builders
# ---------------------------------------------------------------------------

def _cs_event(method, path, body=None):
    return {
        'httpMethod': method,
        'path': path,
        'body': json.dumps(body) if body is not None else None,
        'requestContext': {
            'authorizer': {
                'claims': {
                    'cognito:groups': 'connected-services',
                    'sub': 'test-sub',
                    'aud': _CS_PORTAL_CLIENT,   # prompt 302: connected-services needs a CS-portal ID token
                    'token_use': 'id',
                }
            }
        },
    }


_CS_PORTAL_CLIENT = 'cs-portal-client-test'
_ENV_PATCH = patch.dict(os.environ, {'CS_PORTAL_CLIENT_ID': _CS_PORTAL_CLIENT})


def setUpModule():
    _ENV_PATCH.start()


def tearDownModule():
    _ENV_PATCH.stop()


def _post_create(body):
    return _cs_event('POST', '/campaigns', body)


def _post_validate(body):
    return _cs_event('POST', '/campaigns/validate', body)


def _post_assign(body):
    return _cs_event('POST', '/campaigns/assign', body)


def _put(body):
    return _cs_event('PUT', '/campaigns', body)


# ---------------------------------------------------------------------------
# Table mock helpers
# ---------------------------------------------------------------------------

def _campaigns_mock():
    t = MagicMock()
    t.meta.client.exceptions.ConditionalCheckFailedException = type(
        'ConditionalCheckFailedException', (Exception,), {}
    )
    return t


def _catalog_mock(signal_ids=None):
    if signal_ids is None:
        signal_ids = [_SIG_ID]
    m = MagicMock()
    m.scan.return_value = {'Items': [{'signal_id': sid} for sid in signal_ids]}
    return m


def _manifest_tables():
    """Fake manifest tables: meridian-azimuth-v1 with signalId 10 as both a numeric and string signal.

    Retire spec D3 (no baseline): the test car's model MERIDIAN-AZIMUTH is ACTIVE and its decoderManifestRef is published.
    """
    return fake_manifest_tables(
        {'meridian-azimuth-v1': [_SIG_ID]},
        models=[model('MERIDIAN-AZIMUTH', 'meridian-azimuth-v1')],
        string_ids={'meridian-azimuth-v1': [_SIG_ID]},
    )


def _body(resp):
    return json.loads(resp['body'])


# ---------------------------------------------------------------------------
# Base test class (create + validate)
# ---------------------------------------------------------------------------

class _BaseCreateValidate(unittest.TestCase):
    def setUp(self):
        self.campaigns = _campaigns_mock()
        self.cat = _catalog_mock()
        self.tbls = _manifest_tables()
        self.p_c = patch.object(api, 'campaigns_table', self.campaigns)
        self.p_cat = patch.object(api, 'signal_catalog_table', self.cat)
        self.p_dec = patch.object(api, 'decoder_table', self.tbls.decoder)
        self.p_mdl = patch.object(api, 'model_manifest_table', self.tbls.models)
        self.p_c.start()
        self.p_cat.start()
        self.p_dec.start()
        self.p_mdl.start()

    def tearDown(self):
        self.p_c.stop()
        self.p_cat.stop()
        self.p_dec.stop()
        self.p_mdl.stop()

    def _create(self, body):
        return api.handler(_post_create(body), {})

    def _validate(self, body):
        return api.handler(_post_validate(body), {})

    def _base_body(self, **overrides):
        base = {
            'campaignName': CAMPAIGN_NAME,
            'collectionScheme': _SCHEME,
            'signalsToCollect': _SIGNALS,
        }
        base.update(overrides)
        return base


# ---------------------------------------------------------------------------
# MUST 1 / MUST 2: create accepts signalsToFetch, writes normalized value
# ---------------------------------------------------------------------------

class TestCreateAcceptsSignalsToFetch(_BaseCreateValidate):
    """MUST 1: create accepts valid signalsToFetch; MUST 2: normalized value is written."""

    def test_create_writes_normalized_fetch(self):
        """Mutant MUTANT-FETCH-DROPPED: drop signalsToFetch from put_item Item → this test fails."""
        import campaign_validation as cv
        body = self._base_body(signalsToFetch=_VALID_FETCH)
        with patch.object(cv, '_agent_config', return_value=_FETCH_FEATURES):
            resp = self._create(body)
        self.assertEqual(resp['statusCode'], 201, _body(resp))
        self.campaigns.put_item.assert_called_once()
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertIn('signalsToFetch', item)
        self.assertEqual(item['signalsToFetch'][0]['functionName'], 'DTC_QUERY')

    def test_create_no_signalstofetch_in_body_writes_no_fetch(self):
        """Absent signalsToFetch → no fetch on the written row."""
        resp = self._create(self._base_body())
        self.assertEqual(resp['statusCode'], 201, _body(resp))
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertNotIn('signalsToFetch', item)

    def test_create_invalid_fetch_refused_400(self):
        """Validation error from invalid fetch entry → 400, nothing written.  MUST 1 + 4."""
        body = self._base_body(
            signalsToFetch=[{'signalId': _SIG_ID, 'functionName': 'DTC_QUERY', 'params': [-1, 2, -1]}]
            # missing executionFrequencyMs or conditionBased → FETCH_TRIGGER_EXCLUSIVE
        )
        import campaign_validation as cv
        with patch.object(cv, '_agent_config', return_value=_FETCH_FEATURES):
            resp = self._create(body)
        self.assertEqual(resp['statusCode'], 400, _body(resp))
        codes = [e['code'] for e in _body(resp).get('errors', [])]
        self.assertIn('FETCH_TRIGGER_EXCLUSIVE', codes)
        self.campaigns.put_item.assert_not_called()  # MUST 4: nothing written

    def test_create_null_fetch_refused_400(self):
        """null signalsToFetch → validator refuses FETCH_ENTRY_INVALID; nothing written.  MUST 4."""
        body = self._base_body(signalsToFetch=None)
        import campaign_validation as cv
        with patch.object(cv, '_agent_config', return_value=_FETCH_FEATURES):
            resp = self._create(body)
        self.assertEqual(resp['statusCode'], 400, _body(resp))
        self.campaigns.put_item.assert_not_called()

    def test_fetch_seed_only_code_absent_on_create(self):
        """FETCH_SEED_ONLY must not appear — it is gone (T4.3).  Control: a valid create returns 201."""
        import campaign_validation as cv
        body = self._base_body(signalsToFetch=_VALID_FETCH)
        with patch.object(cv, '_agent_config', return_value=_FETCH_FEATURES):
            resp = self._create(body)
        self.assertEqual(resp['statusCode'], 201, _body(resp))
        # Mutant MUTANT-FETCH-SEED-ONLY-KEPT: add FETCH_SEED_ONLY refusal back → 400 → test fails
        self.assertNotEqual(resp['statusCode'], 400)


# ---------------------------------------------------------------------------
# MUST 1 / MUST 2: validate accepts signalsToFetch; FETCH_ALWAYS_INTERVAL in warnings
# ---------------------------------------------------------------------------

class TestValidateAcceptsSignalsToFetch(_BaseCreateValidate):
    """MUST 1: validate accepts valid signalsToFetch; warnings appear in response."""

    def test_validate_accepts_valid_fetch(self):
        """signalsToFetch passes validate; FETCH_SEED_ONLY/FETCH_ON_CREATE must not appear."""
        import campaign_validation as cv
        body = self._base_body(signalsToFetch=_VALID_FETCH)
        with patch.object(cv, '_agent_config', return_value=_FETCH_FEATURES):
            resp = self._validate(body)
        b = _body(resp)
        self.assertEqual(resp['statusCode'], 200, b)
        self.assertTrue(b['ok'], b)
        # FETCH_SEED_ONLY must be gone
        codes = [e['code'] for e in b.get('errors', [])]
        self.assertNotIn('FETCH_SEED_ONLY', codes)
        self.assertNotIn('FETCH_ON_CREATE', codes)

    def test_validate_fetch_always_interval_warning(self):
        """FETCH_ALWAYS_INTERVAL warning from validator appears in validate response's warnings list."""
        import campaign_validation as cv
        # conditionBased + triggerMode ALWAYS → non-fatal warning FETCH_ALWAYS_INTERVAL
        fetch_always = [{
            'signalId': _SIG_ID,
            'functionName': 'DTC_QUERY',
            'params': [-1, 2, -1],
            'conditionBased': {
                'conditionExpression': f'signal({_SIG_ID}) > 0',
                'triggerMode': 'ALWAYS',
            },
        }]
        agent_cfg = {
            'features': {
                'uds_dtc_fetch': True,
                'include_active_dtcs': True,
                'condition_based_fetch': True,
            },
            'fetch': {
                'min_trigger_interval_ms': 5000,
            },
        }
        body = self._base_body(signalsToFetch=fetch_always)
        with patch.object(cv, '_agent_config', return_value=agent_cfg):
            resp = self._validate(body)
        b = _body(resp)
        self.assertEqual(resp['statusCode'], 200, b)
        warn_codes = [w['code'] for w in b.get('warnings', [])]
        self.assertIn('FETCH_ALWAYS_INTERVAL', warn_codes,
                      f'FETCH_ALWAYS_INTERVAL must appear in warnings; got {warn_codes}')

    def test_validate_invalid_fetch_errors_in_response(self):
        """Invalid fetch entry → ok=false, errors contain FETCH_ENTRY_INVALID.  MUST 1."""
        import campaign_validation as cv
        body = self._base_body(signalsToFetch=[{'bad': 'entry'}])
        with patch.object(cv, '_agent_config', return_value=_FETCH_FEATURES):
            resp = self._validate(body)
        b = _body(resp)
        self.assertEqual(resp['statusCode'], 200)
        self.assertFalse(b['ok'])
        codes = [e['code'] for e in b.get('errors', [])]
        self.assertIn('FETCH_ENTRY_INVALID', codes)


# ---------------------------------------------------------------------------
# MUST 1 / MUST 2: edit accepts signalsToFetch; replaces stored list
# ---------------------------------------------------------------------------

class _BaseEdit(unittest.TestCase):
    def setUp(self):
        self.campaigns = _campaigns_mock()
        self.cat = _catalog_mock()
        self.tbls = _manifest_tables()
        self.p_c = patch.object(api, 'campaigns_table', self.campaigns)
        self.p_cat = patch.object(api, 'signal_catalog_table', self.cat)
        self.p_dec = patch.object(api, 'decoder_table', self.tbls.decoder)
        self.p_mdl = patch.object(api, 'model_manifest_table', self.tbls.models)
        self.p_c.start()
        self.p_cat.start()
        self.p_dec.start()
        self.p_mdl.start()

    def tearDown(self):
        self.p_c.stop()
        self.p_cat.stop()
        self.p_dec.stop()
        self.p_mdl.stop()

    def _update(self, body):
        return api.handler(_put(body), {})

    def _template_row(self, **overrides):
        base = {
            'campaignId': CAMPAIGN_NAME,
            'campaignName': CAMPAIGN_NAME,
            'targetArn': 'template',
            'status': 'ACTIVE',
            'owner': 'oem',
            'collectionScheme': _SCHEME,
            'signalsToCollect': _SIGNALS,
        }
        base.update(overrides)
        return base

    def _assignment_row(self, vin='VIN001', **overrides):
        base = {
            'campaignId': f'{CAMPAIGN_NAME}-{vin}',
            'campaignName': CAMPAIGN_NAME,
            'targetArn': f'vehicle:{vin}',
            'status': 'RUNNING',
            'owner': 'oem',
            'collectionScheme': _SCHEME,
            'signalsToCollect': _SIGNALS,
        }
        base.update(overrides)
        return base

    def _set_rows(self, rows_by_key):
        def _gi(Key):
            return {'Item': rows_by_key[Key['campaignId']]} if Key['campaignId'] in rows_by_key else {}
        self.campaigns.get_item.side_effect = _gi

    def _set_scan(self, items):
        def _scan(**kw):
            return {'Items': items}
        self.campaigns.scan.side_effect = _scan


class TestEditSignalsToFetch(_BaseEdit):
    """MUST 1 + 2: edit replaces the whole signalsToFetch list; absent keeps stored; empty clears."""

    def test_edit_signalstofetch_replaces_stored(self):
        """Body signalsToFetch replaces the stored list (not appends).

        Mutant MUTANT-EDIT-APPENDS: append body fetch to stored fetch → list length 2 → test fails.
        Mutant MUTANT-FETCH-SEED-ONLY-KEPT: refuse with FETCH_SEED_ONLY → 400 → test fails.
        """
        import campaign_validation as cv
        stored_fetch = _VALID_FETCH
        tmpl = self._template_row(signalsToFetch=stored_fetch)
        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([])

        body = {
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': _SCHEME,
            'signalsToCollect': _SIGNALS,
            'signalsToFetch': _VALID_FETCH_2,  # replacement, not append
        }
        with patch.object(cv, '_agent_config', return_value=_FETCH_FEATURES):
            resp = self._update(body)
        self.assertEqual(resp['statusCode'], 200, _body(resp))
        self.campaigns.update_item.assert_called()
        tmpl_call = self.campaigns.update_item.call_args_list[0][1]
        # Written fetch must match the body's new fetch (replacement)
        written = tmpl_call['ExpressionAttributeValues'][':sf']
        self.assertEqual(len(written), 1)
        # Must be the replacement entry (executionFrequencyMs=20000), not the original (10000)
        self.assertEqual(written[0].get('executionFrequencyMs'), 20000)

    def test_edit_absent_fetch_keeps_stored(self):
        """Absent signalsToFetch key → stored value preserved on the row."""
        import campaign_validation as cv
        tmpl = self._template_row(signalsToFetch=_VALID_FETCH)
        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([])

        body = {
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': _SCHEME,
            'signalsToCollect': _SIGNALS,
            # no signalsToFetch in body
        }
        with patch.object(cv, '_agent_config', return_value=_FETCH_FEATURES):
            resp = self._update(body)
        self.assertEqual(resp['statusCode'], 200, _body(resp))
        tmpl_call = self.campaigns.update_item.call_args_list[0][1]
        # Stored fetch was non-empty → must SET it (not REMOVE)
        self.assertIn('signalsToFetch = :sf', tmpl_call['UpdateExpression'])
        written = tmpl_call['ExpressionAttributeValues'][':sf']
        self.assertEqual(written[0].get('executionFrequencyMs'), 10000)  # original

    def test_edit_empty_list_clears_fetch(self):
        """signalsToFetch: [] → clears the fetch (REMOVE clause for template)."""
        import campaign_validation as cv
        tmpl = self._template_row(signalsToFetch=_VALID_FETCH)
        a1 = self._assignment_row(signalsToFetch=_VALID_FETCH)
        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([a1])

        body = {
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': _SCHEME,
            'signalsToCollect': _SIGNALS,
            'signalsToFetch': [],
        }
        with patch.object(cv, '_agent_config', return_value=_FETCH_FEATURES):
            resp = self._update(body)
        self.assertEqual(resp['statusCode'], 200, _body(resp))
        tmpl_call = self.campaigns.update_item.call_args_list[0][1]
        self.assertIn('REMOVE', tmpl_call['UpdateExpression'])
        self.assertIn('signalsToFetch', tmpl_call['UpdateExpression'])

    def test_edit_null_fetch_refused_by_validator(self):
        """signalsToFetch: null → validator refuses; nothing written (MUST 4).  FETCH_SEED_ONLY absent."""
        tmpl = self._template_row()
        self._set_rows({CAMPAIGN_NAME: tmpl})
        body = {'campaignId': CAMPAIGN_NAME, 'signalsToFetch': None}
        resp = self._update(body)
        self.assertEqual(resp['statusCode'], 400, _body(resp))
        codes = [e['code'] for e in _body(resp).get('errors', [])]
        self.assertNotIn('FETCH_SEED_ONLY', codes, 'FETCH_SEED_ONLY must not appear — gone in T4.3')
        self.assertIn('FETCH_ENTRY_INVALID', codes)
        self.campaigns.update_item.assert_not_called()  # MUST 4
        self.campaigns.put_item.assert_not_called()


# ---------------------------------------------------------------------------
# MUST 2: assign propagates normalized signalsToFetch to assignment rows
# ---------------------------------------------------------------------------

class _BaseAssign(unittest.TestCase):
    def setUp(self):
        self.campaigns = _campaigns_mock()
        self.cat = _catalog_mock()
        self.tbls = _manifest_tables()
        self.mock_vehicles = MagicMock()
        self.mock_vehicles.query.side_effect = lambda **kw: {
            'Items': [{'vehicleId': 'VIN001', 'vin': 'VIN001'}]
        } if kw.get('ExpressionAttributeValues', {}).get(':v') == 'VIN001' else {'Items': []}
        self.mock_vehicles.get_item.return_value = {'Item': {'vehicleId': 'VIN001', 'modelManifestName': 'MERIDIAN-AZIMUTH'}}

        self.p_c = patch.object(api, 'campaigns_table', self.campaigns)
        self.p_cat = patch.object(api, 'signal_catalog_table', self.cat)
        self.p_dec = patch.object(api, 'decoder_table', self.tbls.decoder)
        self.p_mdl = patch.object(api, 'model_manifest_table', self.tbls.models)
        self.p_veh = patch.object(api, '_vehicles_ddb', self.mock_vehicles)
        self.p_c.start()
        self.p_cat.start()
        self.p_dec.start()
        self.p_mdl.start()
        self.p_veh.start()

    def tearDown(self):
        self.p_c.stop()
        self.p_cat.stop()
        self.p_dec.stop()
        self.p_mdl.stop()
        self.p_veh.stop()

    def _assign(self, body):
        return api.handler(_post_assign(body), {})

    def _template(self, **overrides):
        base = {
            'campaignId': CAMPAIGN_NAME,
            'campaignName': CAMPAIGN_NAME,
            'targetArn': 'template',
            'status': 'ACTIVE',
            'owner': 'oem',
            'collectionScheme': _SCHEME,
            'signalsToCollect': _SIGNALS,
        }
        base.update(overrides)
        return base


class TestAssignPropagatesFetch(_BaseAssign):
    """MUST 2: normalized signalsToFetch is copied to the assignment row."""

    def test_assign_propagates_fetch(self):
        """Mutant MUTANT-FETCH-DROPPED: drop signalsToFetch from put_item Item → this test fails."""
        import campaign_validation as cv
        tmpl = self._template(signalsToFetch=_VALID_FETCH)
        self.campaigns.get_item.return_value = {'Item': tmpl}

        with patch.object(cv, '_agent_config', return_value=_FETCH_FEATURES):
            resp = self._assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN001']})
        self.assertEqual(resp['statusCode'], 200, _body(resp))
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertIn('signalsToFetch', item)
        self.assertEqual(item['signalsToFetch'][0]['functionName'], 'DTC_QUERY')


# ---------------------------------------------------------------------------
# MUST 3: ACTIVE_DTCS_NEEDS_LAKE refused when lake is off (create, edit, validate, assign)
# ---------------------------------------------------------------------------

class TestActiveDtcsLakeGate(_BaseCreateValidate):
    """MUST 3: diagnosticsMode SEND_ACTIVE_DTCS refused with ACTIVE_DTCS_NEEDS_LAKE when lake=off."""

    def test_active_dtcs_refused_on_create_lake_off(self):
        """MUST 3 create + MUST 4: nothing written.
        Mutant MUTANT-LAKE-SKIP-ASSIGN adapted here: skip lake check → 201 → test fails."""
        import campaign_validation as cv
        body = {
            'campaignName': CAMPAIGN_NAME,
            'collectionScheme': _ACTIVE_DTCS_SCHEME,
            'signalsToCollect': _SIGNALS,
        }
        with patch.object(cv, '_agent_config', return_value=_ACTIVE_DTCS_ON_FEATURES), \
             patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'false'):
            resp = self._create(body)
        self.assertEqual(resp['statusCode'], 400, _body(resp))
        codes = [e['code'] for e in _body(resp).get('errors', [])]
        self.assertIn('ACTIVE_DTCS_NEEDS_LAKE', codes)
        self.campaigns.put_item.assert_not_called()  # MUST 4

    def test_active_dtcs_accepted_on_create_lake_on(self):
        """Control: lake enabled → create succeeds.  Proves the lake check is the guard, not the feature."""
        import campaign_validation as cv
        body = {
            'campaignName': CAMPAIGN_NAME,
            'collectionScheme': _ACTIVE_DTCS_SCHEME,
            'signalsToCollect': _SIGNALS,
        }
        with patch.object(cv, '_agent_config', return_value=_ACTIVE_DTCS_ON_FEATURES), \
             patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'):
            resp = self._create(body)
        self.assertEqual(resp['statusCode'], 201, _body(resp))
        self.campaigns.put_item.assert_called_once()

    def test_active_dtcs_refused_on_validate_lake_off(self):
        """MUST 3 validate: errors list contains ACTIVE_DTCS_NEEDS_LAKE."""
        import campaign_validation as cv
        body = {
            'campaignName': CAMPAIGN_NAME,
            'collectionScheme': _ACTIVE_DTCS_SCHEME,
            'signalsToCollect': _SIGNALS,
        }
        with patch.object(cv, '_agent_config', return_value=_ACTIVE_DTCS_ON_FEATURES), \
             patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'false'):
            resp = self._validate(body)
        b = _body(resp)
        self.assertEqual(resp['statusCode'], 200)
        self.assertFalse(b['ok'])
        codes = [e['code'] for e in b.get('errors', [])]
        self.assertIn('ACTIVE_DTCS_NEEDS_LAKE', codes)

    def test_active_dtcs_accepted_on_validate_lake_on(self):
        """Control: lake on → validate ok."""
        import campaign_validation as cv
        body = {
            'campaignName': CAMPAIGN_NAME,
            'collectionScheme': _ACTIVE_DTCS_SCHEME,
            'signalsToCollect': _SIGNALS,
        }
        with patch.object(cv, '_agent_config', return_value=_ACTIVE_DTCS_ON_FEATURES), \
             patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'):
            resp = self._validate(body)
        b = _body(resp)
        self.assertEqual(resp['statusCode'], 200)
        self.assertTrue(b['ok'], b)


class TestActiveDtcsLakeGateEdit(_BaseEdit):
    """MUST 3 edit: ACTIVE_DTCS_NEEDS_LAKE on template edit."""

    def test_active_dtcs_refused_on_edit_lake_off(self):
        """MUST 3 edit + MUST 4: nothing written.

        Mutant MUTANT-LAKE-SKIP-ASSIGN adapted to edit: skip lake check → 200 → test fails."""
        import campaign_validation as cv
        tmpl = self._template_row()
        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([])
        body = {
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': _ACTIVE_DTCS_SCHEME,
            'signalsToCollect': _SIGNALS,
        }
        with patch.object(cv, '_agent_config', return_value=_ACTIVE_DTCS_ON_FEATURES), \
             patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'false'):
            resp = self._update(body)
        self.assertEqual(resp['statusCode'], 400, _body(resp))
        codes = [e['code'] for e in _body(resp).get('errors', [])]
        self.assertIn('ACTIVE_DTCS_NEEDS_LAKE', codes)
        self.campaigns.update_item.assert_not_called()  # MUST 4

    def test_active_dtcs_accepted_on_edit_lake_on(self):
        """Control: lake on → edit succeeds."""
        import campaign_validation as cv
        tmpl = self._template_row()
        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([])
        body = {
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': _ACTIVE_DTCS_SCHEME,
            'signalsToCollect': _SIGNALS,
        }
        with patch.object(cv, '_agent_config', return_value=_ACTIVE_DTCS_ON_FEATURES), \
             patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'):
            resp = self._update(body)
        self.assertEqual(resp['statusCode'], 200, _body(resp))
        self.campaigns.update_item.assert_called()

    def test_active_dtcs_refused_on_single_row_edit_lake_off(self):
        """W3: single-row (non-template) edit with SEND_ACTIVE_DTCS and lake off → ACTIVE_DTCS_NEEDS_LAKE.

        Mutant M1 (remove _active_dtcs_lake_check from single-row edit): 200 → test fails."""
        import campaign_validation as cv
        single = self._assignment_row(collectionScheme=_ACTIVE_DTCS_SCHEME)
        # Stored row is not owned by any template (get_item for campaign_name returns {})
        self._set_rows({f'{CAMPAIGN_NAME}-VIN001': single})
        body = {
            'campaignId': f'{CAMPAIGN_NAME}-VIN001',
            'collectionScheme': _ACTIVE_DTCS_SCHEME,
            'signalsToCollect': _SIGNALS,
        }
        with patch.object(cv, '_agent_config', return_value=_ACTIVE_DTCS_ON_FEATURES), \
             patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'false'):
            resp = self._update(body)
        self.assertEqual(resp['statusCode'], 400, _body(resp))
        codes = [e['code'] for e in _body(resp).get('errors', [])]
        self.assertIn('ACTIVE_DTCS_NEEDS_LAKE', codes)
        self.campaigns.update_item.assert_not_called()  # MUST 4: nothing written

    def test_active_dtcs_accepted_on_single_row_edit_lake_on(self):
        """Control: lake on → single-row edit with SEND_ACTIVE_DTCS succeeds."""
        import campaign_validation as cv
        single = self._assignment_row(collectionScheme=_ACTIVE_DTCS_SCHEME)
        self._set_rows({f'{CAMPAIGN_NAME}-VIN001': single})
        body = {
            'campaignId': f'{CAMPAIGN_NAME}-VIN001',
            'collectionScheme': _ACTIVE_DTCS_SCHEME,
            'signalsToCollect': _SIGNALS,
        }
        with patch.object(cv, '_agent_config', return_value=_ACTIVE_DTCS_ON_FEATURES), \
             patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'):
            resp = self._update(body)
        self.assertEqual(resp['statusCode'], 200, _body(resp))
        self.campaigns.update_item.assert_called()


class TestActiveDtcsLakeGateAssign(_BaseAssign):
    """MUST 3 assign: ACTIVE_DTCS_NEEDS_LAKE."""

    def test_active_dtcs_refused_on_assign_lake_off(self):
        """MUST 3 assign + MUST 4: nothing written.

        Mutant MUTANT-LAKE-SKIP-ASSIGN: skip lake check on assign → 200 → THIS test fails."""
        import campaign_validation as cv
        tmpl = self._template(collectionScheme=_ACTIVE_DTCS_SCHEME)
        self.campaigns.get_item.return_value = {'Item': tmpl}
        with patch.object(cv, '_agent_config', return_value=_ACTIVE_DTCS_ON_FEATURES), \
             patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'false'):
            resp = self._assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN001']})
        self.assertEqual(resp['statusCode'], 400, _body(resp))
        codes = [e['code'] for e in _body(resp).get('errors', [])]
        self.assertIn('ACTIVE_DTCS_NEEDS_LAKE', codes)
        self.campaigns.put_item.assert_not_called()  # MUST 4

    def test_active_dtcs_accepted_on_assign_lake_on(self):
        """Control: lake on + feature on → assign succeeds.  Proves lake check is the guard."""
        import campaign_validation as cv
        tmpl = self._template(collectionScheme=_ACTIVE_DTCS_SCHEME)
        self.campaigns.get_item.return_value = {'Item': tmpl}
        with patch.object(cv, '_agent_config', return_value=_ACTIVE_DTCS_ON_FEATURES), \
             patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'):
            resp = self._assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN001']})
        self.assertEqual(resp['statusCode'], 200, _body(resp))
        self.campaigns.put_item.assert_called_once()


# ---------------------------------------------------------------------------
# W3: ACTIVE_DTCS_NEEDS_LAKE on status-only resume (body has no content keys)
# ---------------------------------------------------------------------------

class TestActiveDtcsLakeGateResume(_BaseEdit):
    """W3: status-only resume of a stored SEND_ACTIVE_DTCS row is refused when lake is off."""

    def _suspended_dtcs_row(self):
        """A template row with SEND_ACTIVE_DTCS and status SUSPENDED (not S&F, so no S&F cap check)."""
        return {
            'campaignId': CAMPAIGN_NAME,
            'campaignName': CAMPAIGN_NAME,
            'targetArn': 'template',
            'status': 'SUSPENDED',
            'owner': 'oem',
            'collectionScheme': _ACTIVE_DTCS_SCHEME,
            'signalsToCollect': _SIGNALS,
        }

    def test_active_dtcs_refused_on_resume_lake_off(self):
        """W3: status-only resume of SEND_ACTIVE_DTCS row with lake off → 400 ACTIVE_DTCS_NEEDS_LAKE.

        Mutant: remove _active_dtcs_lake_check from resume path → 200 → this test fails."""
        import campaign_validation as cv
        row = self._suspended_dtcs_row()
        self._set_rows({CAMPAIGN_NAME: row})
        body = {'campaignId': CAMPAIGN_NAME, 'status': 'RUNNING'}
        with patch.object(cv, '_agent_config', return_value=_ACTIVE_DTCS_ON_FEATURES), \
             patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'false'):
            resp = self._update(body)
        self.assertEqual(resp['statusCode'], 400, _body(resp))
        codes = [e['code'] for e in _body(resp).get('errors', [])]
        self.assertIn('ACTIVE_DTCS_NEEDS_LAKE', codes)
        self.campaigns.update_item.assert_not_called()  # nothing written

    def test_active_dtcs_accepted_on_resume_lake_on(self):
        """Control: lake on → resume of SEND_ACTIVE_DTCS row succeeds."""
        import campaign_validation as cv
        row = self._suspended_dtcs_row()
        self._set_rows({CAMPAIGN_NAME: row})
        body = {'campaignId': CAMPAIGN_NAME, 'status': 'RUNNING'}
        with patch.object(cv, '_agent_config', return_value=_ACTIVE_DTCS_ON_FEATURES), \
             patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'):
            resp = self._update(body)
        self.assertEqual(resp['statusCode'], 200, _body(resp))
        self.campaigns.update_item.assert_called()


if __name__ == '__main__':
    unittest.main()
