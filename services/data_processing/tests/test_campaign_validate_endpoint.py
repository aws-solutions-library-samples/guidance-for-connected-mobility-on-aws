"""Tests for POST /api/v1/campaigns/validate — dry-run validation endpoint.

Covers:
- Route dispatches correctly to validate_campaign (not create_campaign).
- Authorization uses create's groups (write groups: platform-admin,
  connected-services, fleet-operator); fleet-viewer is refused.
- stringSignalIds read from MANIFEST snapshot and passed to validation;
  a STRING condition signal is refused.
- Valid CONDITION_BASED campaigns return ok=true with tree, depth, display.
- Valid TIME_BASED campaigns return ok=true with tree=null, depth=null.
- Validation errors return ok=false with errors list.
- Nothing is written to DynamoDB.

Mutant tests:
  MUTANT M1: validate_campaign writes a row
    => test_validate_writes_nothing_on_valid_input  MUST FAIL (fake table raises on write)
  MUTANT M2: authorization skipped (fleet-viewer can reach validate_campaign)
    => test_fleet_viewer_refused  MUST FAIL (gets non-403)
  MUTANT M3: stringSignalIds ignored (string signal accepted)
    => test_string_signal_in_condition_refused  MUST FAIL (gets ok=true)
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


# ---------------------------------------------------------------------------
# Event / table helpers
# ---------------------------------------------------------------------------

VALID_MANIFEST_ID = 'meridian-azimuth-v1'
SYNC_ID = 'meridian-azimuth-v1@abc123def456'
# Retire spec D3: there is no baseline, so the fake context has one ACTIVE model whose ref is published.
_ACTIVE_MODELS = {'Items': [{'modelManifestName': 'MERIDIAN-AZIMUTH', 'modelManifestVersion': '1',
                             'status': 'ACTIVE', 'decoderManifestRef': VALID_MANIFEST_ID}]}
CATALOG_IDS = [1, 2, 3, 100]
MANIFEST_IDS = [1, 2, 3, 100]


def _event(method, path, body=None, groups='connected-services',
           fleet_ids: str = ''):
    claims: dict = {
        'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': groups,
        'sub': 'test-sub',
    }
    if fleet_ids:
        claims['custom:fleetIds'] = fleet_ids
    return {
        'httpMethod': method,
        'path': path,
        'queryStringParameters': {},
        'body': json.dumps(body) if body is not None else None,
        'requestContext': {'authorizer': {'claims': claims}},
    }


def _post_validate(body, groups='connected-services', fleet_ids=''):
    return _event('POST', '/api/v1/campaigns/validate', body, groups, fleet_ids)


def _catalog_mock(signal_ids, signal_names=None):
    """Return a MagicMock for signal_catalog_table with a paginated scan.

    signal_names is an optional dict {id: name}; if given, scan returns rows
    with both signal_id and signal_name so _catalog_signal_names can build
    the display dict.
    """
    m = MagicMock()
    if signal_names:
        items = [{'signal_id': sid, 'signal_name': signal_names.get(sid, f'sig_{sid}')}
                 for sid in signal_ids]
    else:
        items = [{'signal_id': sid} for sid in signal_ids]
    m.scan.return_value = {'Items': items}
    return m


def _decoder_mock(sync_id, manifest_signal_ids, string_signal_ids=None):
    """Return a MagicMock for decoder_table (CURRENT_BUILD + MANIFEST)."""
    m = MagicMock()

    def _get_item(Key):
        sk = Key.get('sk')
        if sk == 'CURRENT_BUILD':
            if sync_id:
                return {'Item': {'syncId': sync_id}}
            return {}
        if sk == 'MANIFEST':
            if manifest_signal_ids is not None:
                item = {'signalIds': list(manifest_signal_ids)}
                if string_signal_ids is not None:
                    item['stringSignalIds'] = list(string_signal_ids)
                return {'Item': item}
            return {}
        return {}

    m.get_item.side_effect = _get_item
    return m


def _write_raising_table():
    """A MagicMock campaigns_table whose put_item/update_item/delete_item raise.

    MUTANT M1: if validate_campaign accidentally writes, any write call raises
    RuntimeError so the test can detect it.
    """
    t = MagicMock()
    t.meta.client.exceptions.ConditionalCheckFailedException = type('CCF', (Exception,), {})

    def _raise(*a, **kw):
        raise RuntimeError("MUTANT M1 caught: validate_campaign must not write")

    t.put_item.side_effect = _raise
    t.update_item.side_effect = _raise
    t.delete_item.side_effect = _raise
    return t


# ---------------------------------------------------------------------------
# Base class with mocked tables
# ---------------------------------------------------------------------------

class _ValidateBase(unittest.TestCase):
    signal_names = {1: 'EngineSpeed', 2: 'VehicleSpeed', 3: 'FuelLevel', 100: 'TriggerName'}

    def _setup(self, string_signal_ids=None, catalog_ids=None, manifest_ids=None):
        cat_ids = catalog_ids if catalog_ids is not None else CATALOG_IDS
        mfst_ids = manifest_ids if manifest_ids is not None else MANIFEST_IDS
        self.campaigns = _write_raising_table()
        self.cat = _catalog_mock(cat_ids, self.signal_names)
        self.dec = _decoder_mock(SYNC_ID, mfst_ids, string_signal_ids)
        # 2c: validate_campaign uses _manifest_context() which scans model_manifest_table;
        # it returns one ACTIVE model whose ref is published (no baseline).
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

    def setUp(self):
        self._setup()

    def tearDown(self):
        self.p_c.stop()
        self.p_cat.stop()
        self.p_dec.stop()
        self.p_mdl.stop()


# ---------------------------------------------------------------------------
# M1: validate writes nothing
# ---------------------------------------------------------------------------

class TestValidateWritesNothing(_ValidateBase):
    """MUTANT M1: if validate_campaign calls put_item/update_item/delete_item,
    the fake table raises and the test fails with RuntimeError."""

    def test_validate_writes_nothing_on_valid_input(self):
        """A valid campaign must return 200 without any DynamoDB write."""
        body = {
            'campaignName': 'cms-fleet-telemetry-valid',
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1, 2],
        }
        resp = api.handler(_post_validate(body), {})
        self.assertEqual(resp['statusCode'], 200)
        out = json.loads(resp['body'])
        self.assertTrue(out['ok'])

    def test_validate_writes_nothing_on_invalid_input(self):
        """An invalid campaign must return 200 (ok=false) without any write."""
        body = {
            'campaignName': 'cms-fleet-telemetry-invalid',
            'collectionScheme': {'type': 'CONDITION_BASED', 'conditionExpression': 'signal(1) > '},
            'signalsToCollect': [1],
        }
        resp = api.handler(_post_validate(body), {})
        self.assertEqual(resp['statusCode'], 200)
        out = json.loads(resp['body'])
        self.assertFalse(out['ok'])
        self.assertTrue(len(out['errors']) > 0)


# ---------------------------------------------------------------------------
# M2: authorization — write groups admitted; fleet-viewer refused
# ---------------------------------------------------------------------------

class TestValidateAuthorization(unittest.TestCase):
    """MUTANT M2: if authorization is skipped, fleet-viewer would reach the
    handler and the 403 test would see a non-403 response."""

    def _setup_tables(self):
        self.campaigns = _write_raising_table()
        self.cat = _catalog_mock(CATALOG_IDS)
        self.dec = _decoder_mock(SYNC_ID, MANIFEST_IDS)
        self.p_c = patch.object(api, 'campaigns_table', self.campaigns)
        self.p_cat = patch.object(api, 'signal_catalog_table', self.cat)
        self.p_dec = patch.object(api, 'decoder_table', self.dec)
        self.p_c.start()
        self.p_cat.start()
        self.p_dec.start()

    def setUp(self):
        self._setup_tables()

    def tearDown(self):
        self.p_c.stop()
        self.p_cat.stop()
        self.p_dec.stop()

    def test_connected_services_admitted(self):
        """connected-services (write group) must be admitted."""
        body = {
            'campaignName': 'cms-fleet-telemetry-cs',
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 30000},
            'signalsToCollect': [1],
        }
        resp = api.handler(_post_validate(body, groups='connected-services'), {})
        self.assertNotEqual(resp['statusCode'], 403, 'connected-services should be admitted')

    def test_platform_admin_admitted(self):
        """platform-admin (write group) must be admitted."""
        body = {
            'campaignName': 'cms-fleet-telemetry-pa',
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 30000},
            'signalsToCollect': [1],
        }
        resp = api.handler(_post_validate(body, groups='platform-admin'), {})
        self.assertNotEqual(resp['statusCode'], 403, 'platform-admin should be admitted')

    def test_fleet_operator_admitted(self):
        """fleet-operator (write group) must be admitted."""
        body = {
            'campaignName': 'cms-fleet-telemetry-fo',
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 30000},
            'signalsToCollect': [1],
        }
        resp = api.handler(
            _post_validate(body, groups='fleet-operator', fleet_ids='fleet-a'),
            {},
        )
        self.assertNotEqual(resp['statusCode'], 403, 'fleet-operator should be admitted')

    def test_fleet_viewer_refused(self):
        """MUTANT M2 target: fleet-viewer must be refused with 403.

        If authorization is skipped, this test fails (gets non-403).
        """
        body = {
            'campaignName': 'cms-fleet-telemetry-fv',
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 30000},
            'signalsToCollect': [1],
        }
        resp = api.handler(_post_validate(body, groups='fleet-viewer'), {})
        self.assertEqual(
            resp['statusCode'], 403,
            'fleet-viewer must be refused; authorization must be enforced on /validate',
        )

    def test_no_claims_refused(self):
        """No credentials at all must be refused with 403."""
        ev = {
            'httpMethod': 'POST',
            'path': '/api/v1/campaigns/validate',
            'queryStringParameters': {},
            'body': json.dumps({'campaignName': 'cms-fleet-telemetry-x', 'decoderManifestId': 'y'}),
        }
        resp = api.handler(ev, {})
        self.assertEqual(resp['statusCode'], 403)

    def test_validate_uses_write_authorization_not_read(self):
        """fleet-viewer has read access but not write access.
        The /validate endpoint must require write-level auth (like POST /campaigns).
        """
        body = {
            'campaignName': 'cms-fleet-telemetry-fv2',
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1],
        }
        resp = api.handler(_post_validate(body, groups='fleet-viewer'), {})
        self.assertEqual(resp['statusCode'], 403, '/validate must enforce write-level auth')


# ---------------------------------------------------------------------------
# M3: stringSignalIds — string signals refused in condition expression
# ---------------------------------------------------------------------------

class TestStringSignalIds(_ValidateBase):
    """MUTANT M3: if stringSignalIds is not passed to validate_campaign_content,
    signal 100 (a STRING signal) would be accepted in a condition expression.
    With correct behavior, signal 100 must be refused."""

    def setUp(self):
        # signal 100 is a STRING signal in the manifest
        self._setup(string_signal_ids=[100])

    def test_string_signal_in_condition_refused(self):
        """MUTANT M3 target: signal 100 is STRING; must be refused in conditionExpression.

        If stringSignalIds is ignored, this test fails (ok=true returned).
        """
        body = {
            'campaignName': 'cms-fleet-telemetry-cond-str',
            'collectionScheme': {
                'type': 'CONDITION_BASED',
                'conditionExpression': 'signal(100) > 0',
                'minimumIntervalMs': 0,
            },
            'signalsToCollect': [1],
        }
        resp = api.handler(_post_validate(body), {})
        self.assertEqual(resp['statusCode'], 200)
        out = json.loads(resp['body'])
        self.assertFalse(
            out['ok'],
            'signal 100 is a STRING signal; condition expression must be refused',
        )
        codes = [e['code'] for e in out['errors']]
        self.assertIn('CONDITION_SIGNAL_STRING', codes,
                      'must report CONDITION_SIGNAL_STRING for signal 100')

    def test_non_string_signal_in_condition_accepted(self):
        """A numeric signal (not in stringSignalIds) is accepted in condition."""
        body = {
            'campaignName': 'cms-fleet-telemetry-cond-num',
            'collectionScheme': {
                'type': 'CONDITION_BASED',
                'conditionExpression': 'signal(1) > 50',
                'minimumIntervalMs': 0,
            },
            'signalsToCollect': [1],
        }
        resp = api.handler(_post_validate(body), {})
        self.assertEqual(resp['statusCode'], 200)
        out = json.loads(resp['body'])
        self.assertTrue(out['ok'])


# ---------------------------------------------------------------------------
# Response shape: tree, depth, display
# ---------------------------------------------------------------------------

class TestValidateResponseShape(_ValidateBase):
    signal_names = {1: 'EngineSpeed', 2: 'VehicleSpeed', 3: 'FuelLevel', 100: 'TriggerName'}

    def test_time_based_tree_null(self):
        """TIME_BASED campaigns have tree=null and depth=null."""
        body = {
            'campaignName': 'cms-fleet-telemetry-time',
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 30000},
            'signalsToCollect': [1, 2],
        }
        resp = api.handler(_post_validate(body), {})
        self.assertEqual(resp['statusCode'], 200)
        out = json.loads(resp['body'])
        self.assertTrue(out['ok'])
        self.assertIsNone(out['tree'])
        self.assertIsNone(out['depth'])

    def test_condition_based_has_tree_and_depth(self):
        """CONDITION_BASED campaigns have non-null tree and depth."""
        body = {
            'campaignName': 'cms-fleet-telemetry-cond',
            'collectionScheme': {
                'type': 'CONDITION_BASED',
                'conditionExpression': 'signal(1) > 50',
                'minimumIntervalMs': 0,
            },
            'signalsToCollect': [1],
        }
        resp = api.handler(_post_validate(body), {})
        self.assertEqual(resp['statusCode'], 200)
        out = json.loads(resp['body'])
        self.assertTrue(out['ok'])
        self.assertIsNotNone(out['tree'])
        self.assertIsNotNone(out['depth'])
        self.assertIsInstance(out['depth'], int)

    def test_display_replaces_signal_tokens(self):
        """display replaces signal(N) with 'Name (N)' using catalog names."""
        body = {
            'campaignName': 'cms-fleet-telemetry-display',
            'collectionScheme': {
                'type': 'CONDITION_BASED',
                'conditionExpression': 'signal(1) > 50',
                'minimumIntervalMs': 0,
            },
            'signalsToCollect': [1],
        }
        resp = api.handler(_post_validate(body), {})
        out = json.loads(resp['body'])
        # signal(1) should be replaced with 'EngineSpeed (1)'
        self.assertIn('EngineSpeed (1)', out['display'])
        self.assertNotIn('signal(1)', out['display'])

    def test_display_two_signals_and_grammar_whitespace(self):
        """Every signal token the grammar accepts is replaced, with whitespace inside and before the parentheses
        (review g4-5 cycle 1 W4)."""
        body = {
            'campaignName': 'cms-fleet-telemetry-display-ws',
            'collectionScheme': {
                'type': 'CONDITION_BASED',
                'conditionExpression': 'signal( 1 ) > 50 AND signal (2) < -4.5 OR signal(\t3\v) == 1',
                'minimumIntervalMs': 0,
            },
            'signalsToCollect': [1, 2, 3],
        }
        out = json.loads(api.handler(_post_validate(body), {})['body'])
        self.assertTrue(out['ok'], out)
        self.assertEqual(out['display'],
                         'EngineSpeed (1) > 50 AND VehicleSpeed (2) < -4.5 OR FuelLevel (3) == 1')

    def test_errors_list_shape(self):
        """errors list contains {code, message} dicts."""
        body = {
            'campaignName': 'cms-fleet-telemetry-err',
            'collectionScheme': {
                'type': 'CONDITION_BASED',
                'conditionExpression': 'signal(1) > ',
                'minimumIntervalMs': 0,
            },
            'signalsToCollect': [1],
        }
        resp = api.handler(_post_validate(body), {})
        self.assertEqual(resp['statusCode'], 200)
        out = json.loads(resp['body'])
        self.assertFalse(out['ok'])
        self.assertTrue(len(out['errors']) > 0)
        for err in out['errors']:
            self.assertIn('code', err)
            self.assertIn('message', err)

    def test_response_has_all_fields(self):
        """Response always has all required fields."""
        body = {
            'campaignName': 'cms-fleet-telemetry-fields',
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1],
        }
        resp = api.handler(_post_validate(body), {})
        out = json.loads(resp['body'])
        for key in ('ok', 'errors', 'warnings', 'tree', 'depth', 'display'):
            self.assertIn(key, out, f'response body must have field {key!r}')


# ---------------------------------------------------------------------------
# T7.0: /validate returns per-partition upload-condition trees
# ---------------------------------------------------------------------------

class TestValidatePartitionTrees(_ValidateBase):
    """T7.0: ``partitions`` field in the response carries each S&F partition's
    upload-condition tree, depth and display — so T7.1's builder renders them
    without parsing text in TypeScript (spec D5).

    Mutant guards:
      MUTANT T0-A: the endpoint omits the ``partitions`` field
        => test_partitions_field_always_present fails (KeyError)
      MUTANT T0-B: ``uploadTree`` returns the scheme's ``conditionExpression``
                    tree (wrong source) rather than the partition's own expression
        => test_two_partitions_different_trees fails (both trees equal)
      MUTANT T0-C: ``uploadDisplay`` is built from the collection expression
        => test_upload_display_names_upload_signal fails
      MUTANT T0-D: a partition whose uploadOptions.expression is unparsable
                    produces a non-null tree/depth (the UI then shows a broken
                    builder row rather than reading its reason from ``errors``)
        => test_unparsable_upload_expression_fields_null fails
      MUTANT T0-E: the endpoint drops partitions after the first
        => test_two_partitions_different_trees fails (second entry missing)
      MUTANT T0-F: TIME_BASED/non-S&F campaigns still carry a non-empty
                    ``partitions`` list (loop walks a missing field)
        => test_non_snf_campaign_partitions_empty fails
    """

    # The /validate endpoint reads dataPartitions from the body directly, so the
    # agent-features gate (store_and_forward off) does not stop the partitions
    # output — the UI needs the tree to render the builder regardless of whether
    # the campaign ultimately validates. These tests therefore do NOT require the
    # S&F gate to be on; they only check the shape of the ``partitions`` field.

    _S_AND_F_BODY_BASE = {
        'collectionScheme': {
            'type': 'CONDITION_BASED',
            'conditionExpression': 'signal(1) > 50',
            'minimumIntervalMs': 0,
            # dataPartitions / storeAndForwardConfiguration filled per test
        },
        'signalsToCollect': [1, 2, 3],
    }

    def _body_with_partitions(self, name, partitions):
        body = dict(self._S_AND_F_BODY_BASE)
        body['campaignName'] = name
        scheme = dict(self._S_AND_F_BODY_BASE['collectionScheme'])
        scheme['dataPartitions'] = partitions
        body['collectionScheme'] = scheme
        return body

    def test_partitions_field_always_present(self):
        """Every /validate response carries ``partitions`` (empty list for non-S&F)."""
        body = {
            'campaignName': 'cms-fleet-telemetry-f',
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1],
        }
        out = json.loads(api.handler(_post_validate(body), {})['body'])
        self.assertIn('partitions', out)
        self.assertIsInstance(out['partitions'], list)

    def test_non_snf_campaign_partitions_empty(self):
        """A scheme with no dataPartitions returns partitions=[] (mutant T0-F)."""
        body = {
            'campaignName': 'cms-fleet-telemetry-nosnf',
            'collectionScheme': {
                'type': 'CONDITION_BASED',
                'conditionExpression': 'signal(1) > 50',
                'minimumIntervalMs': 0,
            },
            'signalsToCollect': [1],
        }
        out = json.loads(api.handler(_post_validate(body), {})['body'])
        self.assertEqual(out['partitions'], [])

    def test_two_partitions_different_trees(self):
        """Each partition carries its OWN uploadTree — not the collection expression's,
        not the first partition's (mutants T0-B and T0-E)."""
        body = self._body_with_partitions('cms-fleet-telemetry-two-parts', [
            {
                'id': 'part-a',
                'storageOptions': {
                    'storageLocation': 'loc_a',
                    'maximumSize': {'unit': 'MB', 'value': 10},
                    'minimumTimeToLive': {'unit': 'HOURS', 'value': 1},
                },
                'uploadOptions': {'expression': 'signal(2) > 10'},
            },
            {
                'id': 'part-b',
                'storageOptions': {
                    'storageLocation': 'loc_b',
                    'maximumSize': {'unit': 'MB', 'value': 10},
                    'minimumTimeToLive': {'unit': 'HOURS', 'value': 1},
                },
                'uploadOptions': {'expression': 'signal(3) < -5 AND signal(2) > 10'},
            },
        ])
        out = json.loads(api.handler(_post_validate(body), {})['body'])
        self.assertEqual(len(out['partitions']), 2)
        parts = {p['id']: p for p in out['partitions']}
        self.assertIn('part-a', parts)
        self.assertIn('part-b', parts)
        self.assertIsNotNone(parts['part-a']['uploadTree'])
        self.assertIsNotNone(parts['part-b']['uploadTree'])
        # Mutant T0-B/T0-E: the two trees must differ structurally. Collection
        # tree is `signal(1) > 50`; neither partition tree must equal it.
        coll_tree = out['tree']
        self.assertNotEqual(parts['part-a']['uploadTree'], coll_tree)
        self.assertNotEqual(parts['part-b']['uploadTree'], coll_tree)
        self.assertNotEqual(parts['part-a']['uploadTree'],
                            parts['part-b']['uploadTree'])
        # Depths integer; part-b is deeper (AND of two comparisons).
        self.assertIsInstance(parts['part-a']['uploadDepth'], int)
        self.assertIsInstance(parts['part-b']['uploadDepth'], int)
        self.assertGreater(parts['part-b']['uploadDepth'],
                           parts['part-a']['uploadDepth'])

    def test_upload_display_names_upload_signal(self):
        """``uploadDisplay`` replaces each signal(N) in the UPLOAD expression with
        its catalog name — not the collection expression's signals (mutant T0-C)."""
        body = self._body_with_partitions('cms-fleet-telemetry-updisp', [
            {
                'id': 'part-a',
                'storageOptions': {
                    'storageLocation': 'loc_a',
                    'maximumSize': {'unit': 'MB', 'value': 10},
                    'minimumTimeToLive': {'unit': 'HOURS', 'value': 1},
                },
                'uploadOptions': {'expression': 'signal(2) > 10 AND signal(3) < -4.5'},
            },
        ])
        out = json.loads(api.handler(_post_validate(body), {})['body'])
        self.assertEqual(len(out['partitions']), 1)
        disp = out['partitions'][0]['uploadDisplay']
        # Upload signals (2,3) must appear named; collection signal (1) must NOT.
        self.assertIn('VehicleSpeed (2)', disp)
        self.assertIn('FuelLevel (3)', disp)
        self.assertNotIn('EngineSpeed (1)', disp)
        self.assertNotIn('signal(2)', disp)

    def test_unparsable_upload_expression_fields_null(self):
        """A syntactically invalid upload expression yields null tree/depth; the
        error already surfaces through the validator's ``errors`` list (mutant T0-D)."""
        body = self._body_with_partitions('cms-fleet-telemetry-badup', [
            {
                'id': 'part-a',
                'storageOptions': {
                    'storageLocation': 'loc_a',
                    'maximumSize': {'unit': 'MB', 'value': 10},
                    'minimumTimeToLive': {'unit': 'HOURS', 'value': 1},
                },
                'uploadOptions': {'expression': 'signal(2) > '},  # unparseable
            },
        ])
        out = json.loads(api.handler(_post_validate(body), {})['body'])
        self.assertEqual(len(out['partitions']), 1)
        self.assertIsNone(out['partitions'][0]['uploadTree'])
        self.assertIsNone(out['partitions'][0]['uploadDepth'])
        # ``uploadDisplay`` for an unparseable expression still exists (it's a
        # textual replacement, not a parse) — only tree/depth are null. The display
        # still names the signal it could spot.
        self.assertEqual(out['partitions'][0]['uploadDisplay'], 'VehicleSpeed (2) > ')

    def test_partition_without_upload_options(self):
        """A partition with no uploadOptions.expression returns null tree/depth/display
        — the UI reads the error from the ``errors`` list."""
        body = self._body_with_partitions('cms-fleet-telemetry-noup', [
            {
                'id': 'part-a',
                'storageOptions': {
                    'storageLocation': 'loc_a',
                    'maximumSize': {'unit': 'MB', 'value': 10},
                    'minimumTimeToLive': {'unit': 'HOURS', 'value': 1},
                },
                # no uploadOptions
            },
        ])
        out = json.loads(api.handler(_post_validate(body), {})['body'])
        self.assertEqual(len(out['partitions']), 1)
        self.assertEqual(out['partitions'][0]['id'], 'part-a')
        self.assertIsNone(out['partitions'][0]['uploadTree'])
        self.assertIsNone(out['partitions'][0]['uploadDepth'])
        self.assertIsNone(out['partitions'][0]['uploadDisplay'])


# ---------------------------------------------------------------------------
# Required field validation (pre-write gates — still return structured errors)
# ---------------------------------------------------------------------------

class TestValidateRequiredFields(_ValidateBase):

    def test_missing_campaign_name_returns_400(self):
        body = {
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
        }
        resp = api.handler(_post_validate(body), {})
        self.assertEqual(resp['statusCode'], 400)

    def test_missing_decoder_manifest_returns_200(self):
        """2c D5: decoderManifestId is no longer required; absent body succeeds (ok=true)."""
        body = {
            'campaignName': 'cms-fleet-telemetry-nodm',
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1],
        }
        resp = api.handler(_post_validate(body), {})
        self.assertEqual(resp['statusCode'], 200)
        self.assertTrue(json.loads(resp['body'])['ok'])

    def test_signals_to_fetch_invalid_refused(self):
        # FETCH_SEED_ONLY is gone: signalsToFetch is now accepted on validate.
        # An entry that is not a list (integer 1) is refused by the validator.
        body = {
            'campaignName': 'cms-fleet-telemetry-sf',
            'signalsToFetch': [1],
        }
        resp = api.handler(_post_validate(body), {})
        # [1] is a list of integers, not entry objects — validator refuses FETCH_ENTRY_INVALID
        self.assertEqual(resp['statusCode'], 200)  # validate always returns 200
        b = json.loads(resp['body'])
        codes = [e['code'] for e in b.get('errors', [])]
        self.assertIn('FETCH_ENTRY_INVALID', codes)


class TestValidateOwnerDerivation(_ValidateBase):
    """FB.2: /validate calls _derive_owner like create does (Cycle 2 Warning 5)."""

    def _setup(self, catalog_ids=None, manifest_ids=None):
        super()._setup(catalog_ids=catalog_ids, manifest_ids=manifest_ids)

    def test_fleet_operator_with_zero_fleet_ids_returns_400(self):
        """/validate refuses a fleet-operator with no custom:fleetIds (same as create)."""
        self._setup()
        body = {
            'campaignName': 'cms-fleet-telemetry-test',
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1],
        }
        # fleet-operator with zero fleet IDs (custom:fleetIds absent → '')
        resp = api.handler(
            _post_validate(body, groups='fleet-operator', fleet_ids=''),
            {},
        )
        self.assertEqual(resp['statusCode'], 400)
        body_out = json.loads(resp['body'])
        # Must carry ok: false (Cycle 2 Suggestion 1)
        self.assertIs(body_out.get('ok'), False)

    def test_fleet_operator_with_two_fleet_ids_returns_400(self):
        """/validate refuses a fleet-operator with more than one fleet ID (same as create).

        Mutant: _derive_owner not called → 200 ok instead of 400.
        """
        self._setup()
        body = {
            'campaignName': 'cms-fleet-telemetry-test',
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1],
        }
        # fleet-operator with two fleet IDs — _derive_owner should raise
        resp = api.handler(
            _post_validate(body, groups='fleet-operator', fleet_ids='fleet-a,fleet-b'),
            {},
        )
        self.assertEqual(resp['statusCode'], 400,
            "expected 400 (owner derivation failed); "
            "if 200, _derive_owner is not called in validate_campaign")
        body_out = json.loads(resp['body'])
        self.assertIs(body_out.get('ok'), False)

    def test_fleet_operator_with_one_fleet_id_admitted(self):
        """/validate admits a fleet-operator with exactly one fleet ID."""
        self._setup()
        body = {
            'campaignName': 'cms-fleet-telemetry-test',
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1],
        }
        resp = api.handler(
            _post_validate(body, groups='fleet-operator', fleet_ids='fleet-a'),
            {},
        )
        self.assertEqual(resp['statusCode'], 200)

    def test_pre_validation_400_carries_ok_false(self):
        """400 responses before validation (missing name, etc.) carry ok: false.

        Cycle 2 Suggestion 1.
        """
        # Missing campaignName
        body = {
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
        }
        resp = api.handler(_post_validate(body), {})
        self.assertEqual(resp['statusCode'], 400)
        body_out = json.loads(resp['body'])
        self.assertIs(body_out.get('ok'), False,
            "400 before validation must carry ok: false")


if __name__ == '__main__':
    unittest.main()


# ---------------------------------------------------------------------------
# Retire CMS-FLEET-MODEL T6.2c, mutant M4 (spec 2026-12-07-retire-cms-fleet-model D4 "Legacy decoderManifestId"):
# decoderManifestId cms-fleet-v3 → 400 MANIFEST_ID_UNSUPPORTED naming restrictToDecoderManifest, no deprecated note,
# no write (the campaigns table raises on any write). RED until T7.4b.
# ---------------------------------------------------------------------------

class TestRetireLegacyManifestIdRefused(_ValidateBase):

    def _body_with(self, **kw):
        return {'campaignName': 'cms-fleet-telemetry-retire',
                'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
                'signalsToCollect': [1, 2], **kw}

    def test_retire_validate_cms_fleet_v3_refused(self):
        resp = api.handler(_post_validate(self._body_with(decoderManifestId='cms-fleet-v3')), {})
        out = json.loads(resp['body'])
        self.assertEqual(resp['statusCode'], 400, out)
        errs = out.get('errors', [])
        self.assertIn('MANIFEST_ID_UNSUPPORTED', [e.get('code') for e in errs], out)
        self.assertTrue(any('restrictToDecoderManifest' in e.get('message', '') for e in errs), out)
        self.assertNotIn('deprecated', out)

    def test_retire_validate_control_without_field_ok(self):
        resp = api.handler(_post_validate(self._body_with()), {})
        out = json.loads(resp['body'])
        self.assertEqual(resp['statusCode'], 200, out)
        self.assertTrue(out['ok'], out)


# prompt 302: connected-services grants need a CS-portal ID token; claims above carry its aud.
import os as _p302_os  # noqa: E402
from unittest.mock import patch as _p302_patch  # noqa: E402

_CS_PORTAL_ENV = _p302_patch.dict(_p302_os.environ, {'CS_PORTAL_CLIENT_ID': 'cs-portal-client-test'})


def setUpModule():
    _CS_PORTAL_ENV.start()


def tearDownModule():
    _CS_PORTAL_ENV.stop()
