"""``GET /api/v1/campaigns/agent-features`` (spec D12, T7.2 API part).

The wizard disables the event-capture and store-and-forward sections from this response, so it must never say "on"
where the validators say "off". Tests patch the cached ``fwe_agent.json`` both read.

Mutants caught:
  AF-1 endpoint reports every feature on            -> test_reports_repo_config_all_off, test_matches_validator_gate
  AF-2 endpoint reads ``features`` with truthiness  -> test_quoted_string_is_not_on
  AF-3 bufferAboveOne reported True                 -> test_buffer_above_one_off_with_reason
  AF-4 route skips the campaign access check        -> test_no_claims_refused
  AF-5 stage 4 key missing from features            -> test_exact_feature_keys
  AF-6 fetch block missing                          -> test_fetch_min_trigger_interval_ms_default, test_fetch_min_trigger_interval_ms_custom
  AF-7 uds_dtc_fetch reason absent when off         -> test_exact_reasons_all_off
  AF-8 include_active_dtcs_lake reason added w/lake -> test_exact_reasons_all_on_lake_off, test_no_lake_reason_when_lake_on
  AF-9 fixture key renamed                          -> test_contract_fixture
"""
from __future__ import annotations

import copy
import json
import os
import sys
import unittest
from unittest.mock import patch

LAMBDA_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'lambda'))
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
    import campaign_validation as cv
    import data_processing_api as api

_REPO_CFG = json.load(open(os.path.join(LAMBDA_DIR, 'fwe_agent.json'), encoding='utf-8'))


def _get(groups='fleet-viewer'):
    claims = {'cognito:groups': groups, 'sub': 'test-sub'} if groups else {}
    return {
        'httpMethod': 'GET', 'path': '/api/v1/campaigns/agent-features', 'queryStringParameters': {},
        'body': None, 'requestContext': {'authorizer': {'claims': claims}},
    }


def _call(cfg, groups='fleet-viewer'):
    with patch.object(cv, '_AGENT_CFG', cfg):
        resp = api.handler(_get(groups), {})
    return resp['statusCode'], json.loads(resp['body'])


def _with(**features):
    cfg = copy.deepcopy(_REPO_CFG)
    cfg['features'].update(features)
    return cfg


_SNF_SCHEME = {
    'collectionScheme': {
        'type': 'TIME_BASED', 'periodMs': 10000,
        'dataPartitions': [{
            'id': 'p1',
            'storageOptions': {'storageLocation': 'p1', 'maximumSize': {'unit': 'MB', 'value': 10},
                               'minimumTimeToLive': {'unit': 'HOURS', 'value': 1}},
            'uploadOptions': {'expression': 'signal(1) > 0'},
        }],
    },
    'signalsToCollect': [1],
}


# Every switchable feature forced off (uds_dtc_fetch stays the repo's True), so the repo's own switch values
# (stage 4 step 6.1 turned obd_pids/include_active_dtcs on) don't change what this all-off case asserts.
_ALL_OFF = _with(custom_function_examples=False, named_signal_interface=False, store_and_forward=False,
                 obd_pids=False, include_active_dtcs=False, someip_collection=False,
                 condition_based_fetch=False, upload_on_request=False)


class TestAgentFeaturesEndpoint(unittest.TestCase):

    def test_reports_repo_config_all_off(self):
        status, body = _call(_ALL_OFF)
        self.assertEqual(status, 200)
        self.assertEqual(body['features'], {
            'custom_function_examples': False, 'named_signal_interface': False, 'store_and_forward': False,
            'obd_pids': False, 'someip_collection': False, 'uds_dtc_fetch': True,
            'condition_based_fetch': False, 'include_active_dtcs': False, 'upload_on_request': False})
        for key in ('custom_function_examples', 'named_signal_interface', 'store_and_forward',
                    'obd_pids', 'someip_collection', 'condition_based_fetch',
                    'include_active_dtcs', 'upload_on_request'):
            self.assertIn(key, body['reasons'])
        # uds_dtc_fetch is True in repo config — no reason for it
        self.assertNotIn('uds_dtc_fetch', body['reasons'])
        self.assertEqual(body['storeAndForward'], {
            'maxPartitionBytes': _REPO_CFG['store_and_forward']['max_partition_bytes'],
            'maxCarBytes': _REPO_CFG['store_and_forward']['max_car_bytes'],
            'maxTimeToLiveSeconds': _REPO_CFG['store_and_forward']['max_time_to_live_seconds']})

    def test_feature_on_has_no_reason(self):
        _, body = _call(_with(store_and_forward=True, custom_function_examples=False))
        self.assertTrue(body['features']['store_and_forward'])
        self.assertNotIn('store_and_forward', body['reasons'])
        self.assertFalse(body['features']['custom_function_examples'])

    def test_quoted_string_is_not_on(self):
        # The validators compare `is True`; a string "true" that slipped past the sync script must read as off here too.
        _, body = _call(_with(store_and_forward='true'))
        self.assertFalse(body['features']['store_and_forward'])
        self.assertIn('store_and_forward', body['reasons'])

    def test_buffer_above_one_off_with_reason(self):
        # AF-3: bufferAboveOne is False when the lake env is off, with the MULTI_SAMPLE_NEEDS_LAKE reason.
        # The env var FWE_LAKE_ENABLED is not set in setUp, so it defaults to 'false'.
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'false'):
            _, body = _call(copy.deepcopy(_REPO_CFG))
        self.assertIs(body['bufferAboveOne'], False)
        self.assertIn('bufferAboveOne', body['reasons'])
        self.assertIn('multi-sample', body['reasons']['bufferAboveOne'])

    def test_buffer_above_one_on_when_lake_enabled(self):
        # bufferAboveOne is True and no bufferAboveOne reason when FWE_LAKE_ENABLED='true'.
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'):
            _, body = _call(copy.deepcopy(_REPO_CFG))
        self.assertIs(body['bufferAboveOne'], True)
        self.assertNotIn('bufferAboveOne', body['reasons'])

    def test_sample_buffer_cap_in_response(self):
        # sampleBufferCap is present and equals campaign_validation.sample_buffer_cap().
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'false'):
            _, body = _call(copy.deepcopy(_REPO_CFG))
        import campaign_validation as cv2
        self.assertIn('sampleBufferCap', body)
        self.assertEqual(body['sampleBufferCap'], cv2.sample_buffer_cap())

    def test_matches_validator_gate(self):
        # For S&F off and on, the endpoint's flag equals "the validator accepts an S&F scheme".
        for on in (False, True):
            cfg = _with(store_and_forward=on)
            _, body = _call(cfg)
            with patch.object(cv, '_AGENT_CFG', cfg):
                vr = cv.validate_campaign_content(
                    _SNF_SCHEME, catalog_signal_ids=frozenset({1}), manifest_signal_ids=frozenset({1}),
                    string_signal_ids=frozenset(), campaign_name='snf-check')
            gated = any(code == 'FEATURE_STORE_AND_FORWARD' for code, _ in vr.errors)
            self.assertEqual(body['features']['store_and_forward'], not gated, f'store_and_forward={on}: {vr.errors}')

    def test_matches_validator_gate_custom_functions(self):
        # Review g7 W1: the wizard gates its alarms tab on this flag, so it must equal "the validator accepts a
        # multi_rising_edge_trigger condition" in both states.
        scheme = {
            'collectionScheme': {
                'type': 'CONDITION_BASED', 'minimumIntervalMs': 0, 'triggerMode': 'ALWAYS',
                'conditionExpression': "multi_rising_edge_trigger('a', signal(1) > 0)",
            },
            'signalsToCollect': [1],
        }
        for on in (False, True):
            cfg = _with(custom_function_examples=on)
            _, body = _call(cfg)
            with patch.object(cv, '_AGENT_CFG', cfg):
                vr = cv.validate_campaign_content(
                    scheme, catalog_signal_ids=frozenset({1}), manifest_signal_ids=frozenset({1}),
                    string_signal_ids=frozenset(), campaign_name='cf-check')
            gated = any(code == 'FEATURE_CUSTOM_FUNCTION' for code, _ in vr.errors)
            self.assertEqual(body['features']['custom_function_examples'], not gated,
                             f'custom_function_examples={on}: {vr.errors}')
            self.assertEqual('custom_function_examples' in body['reasons'], gated)

    def test_no_claims_refused(self):
        status, _ = _call(copy.deepcopy(_REPO_CFG), groups='')
        self.assertEqual(status, 403)

    def test_viewer_may_read(self):
        status, _ = _call(copy.deepcopy(_REPO_CFG), groups='fleet-viewer')
        self.assertEqual(status, 200)

    # ------------------------------------------------------------------
    # Stage 4 feature keys (MUST 1)
    # ------------------------------------------------------------------

    _STAGE4_KEYS = frozenset({
        'obd_pids', 'someip_collection', 'uds_dtc_fetch',
        'condition_based_fetch', 'include_active_dtcs', 'upload_on_request',
    })
    _ALL_FEATURE_KEYS = frozenset({
        'custom_function_examples', 'named_signal_interface', 'store_and_forward',
    }) | _STAGE4_KEYS

    def test_exact_feature_keys(self):
        # AF-5: exact key set — a missing stage 4 key fails here.
        _, body = _call(copy.deepcopy(_REPO_CFG))
        self.assertEqual(frozenset(body['features'].keys()), self._ALL_FEATURE_KEYS)

    def test_stage4_key_true_when_config_on(self):
        # Each stage 4 key: True when config says True, False when config says False.
        for key in self._STAGE4_KEYS:
            with self.subTest(key=key):
                _, body_on = _call(_with(**{key: True}))
                self.assertTrue(body_on['features'][key], f'{key} should be True')
                self.assertNotIn(key, body_on['reasons'], f'{key} should have no reason when on')
                _, body_off = _call(_with(**{key: False}))
                self.assertFalse(body_off['features'][key], f'{key} should be False')
                self.assertIn(key, body_off['reasons'], f'{key} should have a reason when off')

    # ------------------------------------------------------------------
    # reasons (MUST 2)
    # ------------------------------------------------------------------

    def _all_off_cfg(self):
        cfg = copy.deepcopy(_REPO_CFG)
        for k in cfg['features']:
            cfg['features'][k] = False
        return cfg

    def _all_on_cfg(self):
        cfg = copy.deepcopy(_REPO_CFG)
        for k in cfg['features']:
            cfg['features'][k] = True
        return cfg

    def test_exact_reasons_all_off(self):
        # AF-7: exact reasons keys when all features are off and lake is off.
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'false'):
            _, body = _call(self._all_off_cfg())
        expected = {
            'custom_function_examples', 'named_signal_interface', 'store_and_forward',
            'obd_pids', 'someip_collection', 'uds_dtc_fetch', 'condition_based_fetch',
            'include_active_dtcs', 'upload_on_request', 'bufferAboveOne',
        }
        self.assertEqual(frozenset(body['reasons'].keys()), expected)
        # include_active_dtcs is off so no _lake variant
        self.assertNotIn('include_active_dtcs_lake', body['reasons'])

    def test_exact_reasons_all_on_lake_off(self):
        # AF-8: when all features are on but lake is off: only bufferAboveOne + include_active_dtcs_lake.
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'false'):
            _, body = _call(self._all_on_cfg())
        self.assertEqual(frozenset(body['reasons'].keys()), {'bufferAboveOne', 'include_active_dtcs_lake'})
        # The lake-reason text is the same constant used by ACTIVE_DTCS_NEEDS_LAKE.
        self.assertEqual(body['reasons']['include_active_dtcs_lake'], api._ACTIVE_DTCS_NEEDS_LAKE_MSG)

    def test_no_lake_reason_when_lake_on(self):
        # AF-8 inverse: include_active_dtcs_lake is absent when lake is on.
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'):
            _, body = _call(self._all_on_cfg())
        self.assertNotIn('include_active_dtcs_lake', body['reasons'])
        self.assertNotIn('bufferAboveOne', body['reasons'])

    def test_include_active_dtcs_reason_message(self):
        # The reason references the feature key name.
        _, body = _call(_with(include_active_dtcs=False))
        self.assertIn('include_active_dtcs', body['reasons']['include_active_dtcs'])

    def test_uds_dtc_fetch_reason_message(self):
        _, body = _call(_with(uds_dtc_fetch=False))
        self.assertIn('uds_dtc_fetch', body['reasons']['uds_dtc_fetch'])

    # ------------------------------------------------------------------
    # fetch block (MUST 3)
    # ------------------------------------------------------------------

    def test_fetch_min_trigger_interval_ms_default(self):
        # AF-6: fetch block present; absent key → 5000 (same default as campaign_validation).
        cfg = copy.deepcopy(_REPO_CFG)
        cfg.pop('fetch', None)
        _, body = _call(cfg)
        self.assertIn('fetch', body)
        self.assertEqual(body['fetch']['min_trigger_interval_ms'], 5000)

    def test_fetch_min_trigger_interval_ms_custom(self):
        cfg = copy.deepcopy(_REPO_CFG)
        cfg['fetch'] = {'min_trigger_interval_ms': 7000}
        _, body = _call(cfg)
        self.assertEqual(body['fetch']['min_trigger_interval_ms'], 7000)

    # ------------------------------------------------------------------
    # Contract fixture (MUST 4)
    # ------------------------------------------------------------------

    _FIXTURE_PATH = os.path.abspath(os.path.join(
        os.path.dirname(__file__),
        '../../../modules/cms_ui/source/frontend/src/components/commons/__fixtures__/agentFeatures.contract.json',
    ))
    _REGEN_MSG = (
        'To regenerate: from services/data_processing run '
        'python -c "import json,sys,os; sys.path.insert(0,\'lambda\'); '
        'import campaign_validation as cv, data_processing_api as api; '
        'from unittest.mock import patch; '
        'r=api.get_agent_features({})[\'body\']; '
        'open(\'../modules/cms_ui/source/frontend/src/components/commons/__fixtures__/agentFeatures.contract.json\',\'w\').write(json.dumps(json.loads(r),indent=2,sort_keys=True)+\'\\\\n\')"'
    )

    def test_contract_fixture(self):
        # AF-9: fixture matches endpoint output from the real fwe_agent.json.
        # Uses _call which patches _AGENT_CFG, so run directly against the real file.
        import data_processing_api as _api
        import campaign_validation as _cv
        # Reset cached config to read from disk
        orig = _cv._AGENT_CFG
        _cv._AGENT_CFG = None
        try:
            with patch.object(_api, '_FWE_LAKE_ENABLED_ENV', 'false'):
                resp = _api.handler(
                    {'httpMethod': 'GET', 'path': '/api/v1/campaigns/agent-features',
                     'queryStringParameters': {},
                     'body': None,
                     'requestContext': {'authorizer': {'claims': {
                         'cognito:groups': 'fleet-viewer', 'sub': 'test-sub'}}}},
                    {}
                )
        finally:
            _cv._AGENT_CFG = orig
        actual = json.loads(resp['body'])
        # Verify UI-required keys are present.
        for ui_key in ('obd_pids', 'include_active_dtcs', 'uds_dtc_fetch',
                       'condition_based_fetch', 'upload_on_request'):
            self.assertIn(ui_key, actual['features'],
                          f'UI key features.{ui_key} missing from endpoint response')
        self.assertIn('min_trigger_interval_ms', actual.get('fetch', {}),
                      'fetch.min_trigger_interval_ms missing from endpoint response')
        # Compare with committed fixture.
        actual_text = json.dumps(actual, indent=2, sort_keys=True) + '\n'
        try:
            committed = open(self._FIXTURE_PATH, encoding='utf-8').read()
        except FileNotFoundError:
            self.fail(f'Fixture not found at {self._FIXTURE_PATH}. {self._REGEN_MSG}')
        self.assertEqual(actual_text, committed,
                         f'Fixture out of date. {self._REGEN_MSG}')


if __name__ == '__main__':
    unittest.main()
