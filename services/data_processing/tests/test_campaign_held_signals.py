"""Held signals: campaigns can't collect or name signal 4464 (OBD PID 0x9A) until its sign is settled.

VSS 6.1 spec decisions "2026-12-15 13:29Z" and prompt 311 (PO answer Q2): fail closed in the API validator
(``/campaigns/validate``, create, edit, assign all call ``validate_campaign_content``) and the Flink
campaign-sync validator (``CampaignSchemeValidator``). The shared vectors in
``modules/flink/src/test/resources/campaign_validation_vectors.json`` (``held-4464-*``) run on both sides;
this file adds the API routes, the parity pins and the cases the vectors don't carry.

Mutants (each caught here and by the vectors):
  M1 drop ``errors.extend(_held_signal_errors(...))``      -> every refusal test fails
  M2 drop the condition walk (``_condition_ids_anywhere``) -> condition / upload / fetch tests fail
  M3 check only normalized IDs, not as written / options   -> test_signal_option_key_named_held
  M4 empty ``HELD_SIGNALS``                                 -> test_held_set_is_pid_9a + all refusals
  M5 drop the as-written IDs (``named.update(... raw ...)``) -> test_held_as_written_when_retired_converts_it_away
  M6 drop the LKS template hold (``state_templates_store``)  -> TestHeldLksTemplate
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import sys
import unittest
from unittest.mock import MagicMock, patch

LAMBDA_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'lambda'))
if LAMBDA_DIR not in sys.path:
    sys.path.insert(0, LAMBDA_DIR)

REPO = pathlib.Path(__file__).resolve().parents[3]
_SERVICES = str(REPO / 'services')
if _SERVICES not in sys.path:
    sys.path.insert(0, _SERVICES)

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
    import state_templates_store as sst

from tests.manifest_fakes import RaisingVehiclesTable, fake_manifest_tables, model  # noqa: E402

HELD = 4464
IDS = frozenset({1, 40, 901, 1013, HELD})
ALL_ON = {'obd_pids': True, 'store_and_forward': True, 'uds_dtc_fetch': True, 'condition_based_fetch': True}
TB = {'type': 'TIME_BASED', 'periodMs': 30000}


def _codes(content, features=ALL_ON):
    vr = cv.validate_campaign_content(
        content, catalog_signal_ids=IDS, manifest_signal_ids=IDS, string_signal_ids={901},
        features=features, campaign_name='held-test')
    return [c for c, _m in vr.errors]


class TestHeldSet(unittest.TestCase):
    def test_held_set_is_pid_9a(self):
        """The held set is exactly the OBD block's PID 0x9A current signal (unit A; 0x9A's state, support and
        voltage signals 4465-4467 have no sign question)."""
        block = json.loads((REPO / 'deployment/config/obd/obd_default_block.json').read_text())
        rows = [s for s in block['signals'] if s.get('obdSignal', {}).get('pid') == 0x9A and s.get('unit') == 'A']
        self.assertEqual({s['signalId'] for s in rows}, {HELD})
        self.assertEqual(set(cv.HELD_SIGNALS), {HELD})

    def test_java_held_set_matches(self):
        """CampaignSchemeValidator.HELD_SIGNALS names the same IDs."""
        src = (REPO / 'modules/flink/src/main/java/com/cms/telemetry/CampaignSchemeValidator.java').read_text()
        m = re.search(r'HELD_SIGNALS\s*=\s*(.*?);\n', src, re.S)
        self.assertIsNotNone(m)
        self.assertEqual({int(x) for x in re.findall(r'\b(\d{3,})\s*,\s*\n?\s*"', m.group(1))}, set(cv.HELD_SIGNALS))

    def test_lks_held_set_matches(self):
        """state_templates_store keeps its own copy (it imports only the shared modules); same IDs and reasons."""
        self.assertEqual(sst.HELD_SIGNALS, cv.HELD_SIGNALS)


class TestHeldRefusals(unittest.TestCase):
    def test_neighbour_obd_signal_ok(self):
        self.assertEqual(_codes({'collectionScheme': TB, 'signalsToCollect': [1013, 1]}), [])

    def test_collected(self):
        self.assertEqual(_codes({'collectionScheme': TB, 'signalsToCollect': [1, HELD]}), ['SIGNAL_HELD'])

    def test_reason_in_message(self):
        vr = cv.validate_campaign_content(
            {'collectionScheme': TB, 'signalsToCollect': [HELD]}, catalog_signal_ids=IDS,
            manifest_signal_ids=IDS, features=ALL_ON)
        self.assertIn('sign convention is not settled', vr.errors[0][1])
        self.assertIn('remove it from signalsToCollect', vr.errors[0][1])
        self.assertIn(str(HELD), vr.errors[0][1])

    def test_signal_option_key_named_held(self):
        """A signalOptions key alone names it (refused by its own check too; SIGNAL_HELD must still be listed)."""
        content = {'collectionScheme': {**TB, 'signalOptions': {str(HELD): {'maxSampleCount': 1}}},
                   'signalsToCollect': [1]}
        self.assertIn('SIGNAL_HELD', _codes(content))

    def test_fetch_signal_id_named_held(self):
        content = {'collectionScheme': TB, 'signalsToCollect': [901, 40], 'signalsToFetch': [{
            'signalId': HELD, 'functionName': 'DTC_QUERY', 'params': [1, 2, -1], 'executionFrequencyMs': 60000}]}
        self.assertIn('SIGNAL_HELD', _codes(content))

    def test_collection_condition(self):
        content = {'collectionScheme': {'type': 'CONDITION_BASED', 'conditionExpression': f'signal({HELD}) < -10'},
                   'signalsToCollect': [1]}
        self.assertEqual(_codes(content), ['SIGNAL_HELD'])

    def test_upload_condition(self):
        content = {'collectionScheme': {
            'type': 'CONDITION_BASED', 'conditionExpression': 'signal(40) > 0.3',
            'dataPartitions': [{'id': 'default', 'storageOptions': {
                'storageLocation': 'default_data', 'maximumSize': {'unit': 'MB', 'value': 50},
                'minimumTimeToLive': {'unit': 'DAYS', 'value': 7}},
                'uploadOptions': {'expression': f'signal({HELD}) > 10'}}]},
            'signalsToCollect': [40]}
        self.assertEqual(_codes(content), ['SIGNAL_HELD'])

    def test_fetch_condition(self):
        content = {'collectionScheme': TB, 'signalsToCollect': [901, 40], 'signalsToFetch': [{
            'signalId': 901, 'functionName': 'DTC_QUERY', 'params': [1, 2, -1],
            'conditionBased': {'conditionExpression': f'signal({HELD}) > 5', 'triggerMode': 'RISING_EDGE'}}]}
        self.assertEqual(_codes(content), ['SIGNAL_HELD'])

    def test_held_as_written_when_retired_converts_it_away(self):
        """If a retired-ID map ever converts 4464 to another ID, the ID as written still holds the gate."""
        vr = cv.validate_campaign_content(
            {'collectionScheme': TB, 'signalsToCollect': [HELD]}, catalog_signal_ids={1, HELD},
            manifest_signal_ids={1}, features=ALL_ON, retired_signal_ids={HELD: 1})
        self.assertEqual(vr.normalized['signalsToCollect'], [1])
        self.assertIn('SIGNAL_HELD', [c for c, _ in vr.errors])

    def test_retired_converting_to_held_is_held(self):
        vr = cv.validate_campaign_content(
            {'collectionScheme': TB, 'signalsToCollect': [7]}, catalog_signal_ids={HELD},
            manifest_signal_ids={HELD}, features=ALL_ON, retired_signal_ids={7: HELD})
        self.assertIn('SIGNAL_HELD', [c for c, _ in vr.errors])

    def test_held_even_when_undecodable(self):
        """Refused even when this manifest can't decode it (named is enough)."""
        vr = cv.validate_campaign_content(
            {'collectionScheme': TB, 'signalsToCollect': [1, HELD]}, catalog_signal_ids=IDS,
            manifest_signal_ids={1}, features=ALL_ON)
        self.assertIn('SIGNAL_HELD', [c for c, _ in vr.errors])


class TestHeldLksTemplate(unittest.TestCase):
    """FWE Last Known State templates refuse held signals too (review p311 c1 W2)."""
    CATALOG = {66: {'signal_id': 66, 'data_type': 'double'}, HELD: {'signal_id': HELD, 'data_type': 'float'}}
    SETTINGS = {'maxSignalsPerTemplate': 500, 'minPeriodMs': 1000, 'maxPeriodMs': 86400000, 'maxTemplatesPerCar': 20}

    def _validate(self, ids):
        return sst.validate_template({'name': 'held-tpl', 'signalIds': ids}, catalog=self.CATALOG,
                                     manifest_signal_ids={66, HELD}, settings=self.SETTINGS)

    def test_template_with_held_refused(self):
        r = self._validate([66, HELD])
        self.assertTrue(any('signal 4464 is on hold' in e for e in r.errors), r.errors)
        self.assertNotIn('signalIds', r.normalized)

    def test_template_without_held_ok(self):
        self.assertEqual(self._validate([66]).errors, [])


# --- API routes ---------------------------------------------------------------

_CS = 'cs-portal-client-test'
_TABLES = fake_manifest_tables({'meridian-azimuth-v1': [1, 2, 40, HELD]},
                               models=[model('MERIDIAN-AZIMUTH', 'meridian-azimuth-v1')])


def _event(path, body, method='POST'):
    return {'httpMethod': method, 'path': path, 'queryStringParameters': {}, 'body': json.dumps(body),
            'requestContext': {'authorizer': {'claims': {
                'cognito:groups': 'connected-services', 'sub': 'test-sub', 'aud': _CS, 'token_use': 'id'}}}}


class TestHeldApi(unittest.TestCase):
    def setUp(self):
        self.campaigns = MagicMock()
        self.campaigns.meta.client.exceptions.ConditionalCheckFailedException = type('CCF', (Exception,), {})
        cat = MagicMock()
        cat.scan.return_value = {'Items': [{'signal_id': s} for s in (1, 2, 40, HELD)]}
        self._p = [patch.dict(os.environ, {'CS_PORTAL_CLIENT_ID': _CS}),
                   patch.object(api, 'campaigns_table', self.campaigns),
                   patch.object(api, 'signal_catalog_table', cat),
                   patch.object(api, 'decoder_table', _TABLES.decoder),
                   patch.object(api, 'model_manifest_table', _TABLES.models),
                   patch.object(api, '_vehicles_ddb', RaisingVehiclesTable())]
        for p in self._p:
            p.start()

    def tearDown(self):
        for p in reversed(self._p):
            p.stop()

    def _body(self, signals):
        return {'campaignName': 'cms-fleet-telemetry-held', 'collectionScheme': TB, 'signalsToCollect': signals}

    def test_validate_refuses(self):
        resp = api.handler(_event('/api/v1/campaigns/validate', self._body([1, HELD])), {})
        out = json.loads(resp['body'])
        self.assertFalse(out.get('ok'), out)
        self.assertIn('SIGNAL_HELD', [e['code'] for e in out.get('errors', [])], out)

    def test_validate_accepts_without_held(self):
        resp = api.handler(_event('/api/v1/campaigns/validate', self._body([1, 40])), {})
        self.assertTrue(json.loads(resp['body']).get('ok'), resp['body'])

    def test_create_refuses_and_writes_nothing(self):
        resp = api.handler(_event('/campaigns', self._body([1, HELD])), {})
        self.assertEqual(resp['statusCode'], 400, resp['body'])
        self.assertIn('SIGNAL_HELD', [e['code'] for e in json.loads(resp['body'])['errors']])
        self.campaigns.put_item.assert_not_called()


if __name__ == '__main__':
    unittest.main()
