# SPDX-License-Identifier: Apache-2.0
"""2c Group 5 T5.2c: assign_campaign per-car manifest routing (spec D5).

Fakes (retire spec D3, no baseline): AZIMUTH=meridian-azimuth-v1 (signals [1,2,66]),
WINDROSE=meridian-windrose-v1 (signals [1,2,3]). Catalog=[1,2,3].
Signal 66 is ONLY in AZIMUTH's snapshot.

VINs:
  VIN-A: model=MERIDIAN-AZIMUTH (routes on azimuth-v1)
  VIN-B: model=MERIDIAN-WINDROSE (routed on WINDROSE)
  VIN-C: no model (MANIFEST_UNRESOLVED "no model", no row; carCount in "(no model)")
  VIN-S: model=MERIDIAN-AZIMUTH in a PINNED campaign on wrong manifest → RESTRICTED → skipped
  VIN-NS: model=MERIDIAN-AZIMUTH only signal 66 → NO_DECODABLE_SIGNALS on WINDROSE → skipped when pinned wrong

MUSTs tested (spec D5):
  1. MANIFEST_REQUIRED gone: template without decoderManifestId succeeds
  2. 2c validation pattern: pin = template's restrictToDecoderManifest; legacy id refused
  3. Per-car routing via route_for_manifest: model → base → route
  4. Skip codes (RESTRICTED, CONDITION_SIGNAL_UNDECODABLE, FETCH_SIGNAL_UNDECODABLE,
     NO_DECODABLE_SIGNALS) → skipped[]; other codes → 400; authz all-or-nothing
  5. Response has skipped, coverageByModel (with carCount), carManifests

Mutants (each guarded by a named test):
  - skipped car written            → test_skipped_car_not_written
  - pin not copied                 → test_pin_copied_to_row
  - write before ownership check   → test_write_after_all_ownership_checks
  - LEGACY template accepted       → test_legacy_manifest_id_refused_on_assign
  - vehicles table scanned         → test_no_vehicles_scan (RaisingVehiclesTable)
  - car's model ignored (one base for all) → test_per_car_model_routing_not_baseline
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
    sync_id_for,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

AZIMUTH_BASE = 'meridian-azimuth-v1'
WINDROSE_BASE = 'meridian-windrose-v1'

CATALOG_IDS = [1, 2, 3]  # signal 66 is NOT in catalog (snapshot-only via AZIMUTH)

_CTX_TABLES = fake_manifest_tables(
    {WINDROSE_BASE: [1, 2, 3], AZIMUTH_BASE: [1, 2, 66]},
    models=[
        model('MERIDIAN-AZIMUTH', AZIMUTH_BASE),
        model('MERIDIAN-WINDROSE', WINDROSE_BASE),
    ],
)

CAMPAIGN_NAME = 'cms-fleet-assign-2c-test'
FIXED_TS = '2026-12-10T12:00:00+00:00'

# Vehicle items keyed by VIN (used by RaisingVehiclesTable and vehicles mock get_item).
_VEHICLE_ITEMS = {
    'VIN-A': {'vehicleId': 'VIN-A', 'modelManifestName': 'MERIDIAN-AZIMUTH'},
    'VIN-B': {'vehicleId': 'VIN-B', 'modelManifestName': 'MERIDIAN-WINDROSE'},
    'VIN-C': {'vehicleId': 'VIN-C'},   # no modelManifestName
}


class _FixedDatetime(datetime):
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


def _vehicles_mock(items=None):
    """A mock for _vehicles_ddb that supports both query (VIN guard) and get_item (model lookup)."""
    items = items or _VEHICLE_ITEMS
    m = MagicMock()

    def _query(**kw):
        vin = kw.get('ExpressionAttributeValues', {}).get(':v', '')
        if vin in items:
            return {'Items': [items[vin]]}
        return {'Items': []}

    def _get_item(Key, **_):
        vid = Key.get('vehicleId', '')
        item = items.get(vid)
        return {'Item': dict(item)} if item else {}

    m.query.side_effect = _query
    m.get_item.side_effect = _get_item
    return m


def _cs_event(method, path, body):
    return {
        'httpMethod': method,
        'path': path,
        'queryStringParameters': {},
        'body': json.dumps(body),
        'requestContext': {'authorizer': {'claims': {
            'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': 'connected-services',
            'sub': 'test-sub',
        }}},
    }


def _post_assign(body):
    return _cs_event('POST', '/campaigns/assign', body)


def _basic_template(**overrides):
    base = {
        'campaignId': CAMPAIGN_NAME,
        'campaignName': CAMPAIGN_NAME,
        'targetArn': 'template',
        'status': 'ACTIVE',
        'owner': 'oem',
        'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
        'signalsToCollect': [1],
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# Shared base: patches all DDB tables and vehicles
# ---------------------------------------------------------------------------

class _Base2cAssign(unittest.TestCase):
    def setUp(self):
        self.campaigns = _campaigns_mock()
        self._patches = [
            patch.object(api, 'campaigns_table', self.campaigns),
            patch.object(api, 'signal_catalog_table', _catalog_mock()),
            patch.object(api, 'decoder_table', _CTX_TABLES.decoder),
            patch.object(api, 'model_manifest_table', _CTX_TABLES.models),
            patch.object(api, '_vehicles_ddb', _vehicles_mock()),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def _assign(self, body):
        return api.handler(_post_assign(body), {})

    def _body(self, resp):
        return json.loads(resp['body'])

    def _set_template(self, tmpl):
        self.campaigns.get_item.return_value = {'Item': tmpl}


# ---------------------------------------------------------------------------
# MUST 1: MANIFEST_REQUIRED is gone
# ---------------------------------------------------------------------------

class TestManifestRequiredGone(_Base2cAssign):
    """2c D5: decoderManifestId absent → 200 / row written without it."""

    def test_no_decoder_manifest_id_succeeds(self):
        """Mutant: re-add MANIFEST_REQUIRED check → test MUST FAIL."""
        tmpl = _basic_template()
        self.assertNotIn('decoderManifestId', tmpl)
        self._set_template(tmpl)
        resp = self._assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN-A']})
        self.assertEqual(resp['statusCode'], 200, self._body(resp))
        self.campaigns.put_item.assert_called_once()
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertNotIn('decoderManifestId', item)


# ---------------------------------------------------------------------------
# MUST 2: 2c validation pattern — pin and legacy decoderManifestId
# ---------------------------------------------------------------------------

class TestLegacyManifestIdRefusedOnAssign(_Base2cAssign):
    """LEGACY template accepted mutant: template with any stored decoderManifestId
    should be refused with MANIFEST_ID_UNSUPPORTED; nothing written.

    Mutant: accept other decoderManifestId → 200 (or no error) → MUST FAIL.
    """

    def test_legacy_manifest_id_refused_on_assign(self):
        """Unpinned template with decoderManifestId='retired-base-v0' → 400 LEGACY_MANIFEST_ID (rule 2), nothing written.

        (Architect, T5.2c review: routing decides, as the processor would; a pin supersedes the legacy value.)
        """
        tmpl = _basic_template(decoderManifestId='retired-base-v0')
        self._set_template(tmpl)
        resp = self._assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN-A']})
        self.assertEqual(resp['statusCode'], 400, self._body(resp))
        codes = [e['code'] for e in self._body(resp).get('errors', [])]
        self.assertEqual(codes, ['LEGACY_MANIFEST_ID'])
        self.assertIn('remove it, or set restrictToDecoderManifest', self._body(resp)['error'])
        self.campaigns.put_item.assert_not_called()

    def test_legacy_value_with_matching_pin_is_assigned(self):
        """A pin supersedes a legacy value (routing vector 'pin supersedes it, sent')."""
        tmpl = _basic_template(decoderManifestId='retired-base-v0', restrictToDecoderManifest=WINDROSE_BASE)
        self._set_template(tmpl)
        # VIN-B's model (WINDROSE) is on the base the pin names.
        resp = self._assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN-B']})
        self.assertEqual(resp['statusCode'], 200, self._body(resp))
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertEqual(item.get('restrictToDecoderManifest'), WINDROSE_BASE)
        self.assertNotIn('decoderManifestId', item)

    def test_refusal_on_a_later_car_writes_nothing_for_earlier_cars(self):
        """Every car is routed before the first write: a non-skip code on the 2nd car leaves the 1st unwritten."""
        tmpl = _basic_template()
        self._set_template(tmpl)
        real = api.campaign_validation.route_for_manifest
        # Count how many times the WINDROSE snap has been seen across all calls (coverage + Phase 2).
        # Coverage for MERIDIAN-WINDROSE makes the first WINDROSE call.
        # VIN-B's Phase 2 routing (WINDROSE) makes the second; that is the one to fail.
        windrose_calls = [0]

        def fake_route(row, manifest):
            if manifest.get('baseName') == WINDROSE_BASE:
                windrose_calls[0] += 1
                if windrose_calls[0] >= 2:
                    # Second occurrence of the WINDROSE snap = VIN-B's Phase-2 routing.
                    return {'sent': False, 'code': 'SOME_CONTENT_ERROR', 'undecodableSignals': [], 'reason': 'x: y'}
            return real(row, manifest)

        with patch.object(api.campaign_validation, 'route_for_manifest', side_effect=fake_route):
            resp = self._assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN-A', 'VIN-B']})
        self.assertEqual(resp['statusCode'], 400, self._body(resp))
        self.assertEqual([e['code'] for e in self._body(resp)['errors']], ['SOME_CONTENT_ERROR'])
        self.campaigns.put_item.assert_not_called()

    def test_former_baseline_decoder_manifest_id_refused(self):
        """Retire spec D4: a stored retired base on an unpinned template has no exemption → 400 LEGACY_MANIFEST_ID."""
        tmpl = _basic_template(decoderManifestId='retired-base-v1')
        self._set_template(tmpl)
        resp = self._assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN-A']})
        self.assertEqual(resp['statusCode'], 400, self._body(resp))
        self.assertEqual([e['code'] for e in self._body(resp)['errors']], ['LEGACY_MANIFEST_ID'])
        self.campaigns.put_item.assert_not_called()


# ---------------------------------------------------------------------------
# MUST 3: Per-car routing via route_for_manifest
# MUST 5 (mutant): car's model ignored (every car routed on one base)
# ---------------------------------------------------------------------------

class TestPerCarModelRouting(_Base2cAssign):
    """Per-car model routing: each car uses its model's manifest, not one base for every car.

    Mutant — car's model ignored: replace per-car routing with WINDROSE for all cars.
    Signal 66 is only in AZIMUTH's snapshot; if every car routes on WINDROSE, a campaign
    collecting signal 66 would produce NO_DECODABLE_SIGNALS for a MERIDIAN-AZIMUTH car.
    With correct per-car routing, the AZIMUTH car decodes signal 66 and is written.
    """

    def test_per_car_model_routing_not_baseline(self):
        """VIN-A (MERIDIAN-AZIMUTH) with signal 66 (AZIMUTH-only) → written.

        Mutant: route all cars on WINDROSE → signal 66 undecodable → NO_DECODABLE_SIGNALS
        → skipped, not written → put_item NOT called → MUST FAIL.
        """
        # signal 66 is in AZIMUTH but not in catalog or WINDROSE; it is in snapshot only.
        tmpl = _basic_template(signalsToCollect=[66])
        self._set_template(tmpl)
        resp = self._assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN-A']})
        self.assertEqual(resp['statusCode'], 200, self._body(resp))
        b = self._body(resp)
        self.assertIn('VIN-A', b['assigned'],
            'AZIMUTH car collecting signal 66 must be written (routed on AZIMUTH, not WINDROSE)')
        self.campaigns.put_item.assert_called_once()

    def test_windrose_car_routed_on_its_own_base(self):
        """VIN-B (MERIDIAN-WINDROSE) is routed on WINDROSE → written; carManifests carries no fallback key."""
        tmpl = _basic_template(signalsToCollect=[1])
        self._set_template(tmpl)
        resp = self._assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN-B']})
        self.assertEqual(resp['statusCode'], 200, self._body(resp))
        b = self._body(resp)
        self.assertIn('VIN-B', b['assigned'])
        cm = {c['vehicleId']: c for c in b['carManifests']}
        self.assertEqual(cm['VIN-B']['decoderManifest'], WINDROSE_BASE)
        self.assertNotIn('fallbackReason', cm['VIN-B'])

    def test_car_manifests_carries_model_info(self):
        """carManifests in response has vehicleId, modelManifestName, decoderManifest."""
        tmpl = _basic_template(signalsToCollect=[1])
        self._set_template(tmpl)
        resp = self._assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN-A']})
        b = self._body(resp)
        self.assertIn('carManifests', b)
        cm = b['carManifests']
        self.assertEqual(len(cm), 1)
        self.assertEqual(cm[0]['vehicleId'], 'VIN-A')
        self.assertEqual(cm[0]['modelManifestName'], 'MERIDIAN-AZIMUTH')
        self.assertEqual(cm[0]['decoderManifest'], AZIMUTH_BASE)
        self.assertNotIn('fallbackReason', cm[0])


# ---------------------------------------------------------------------------
# MUST 4a: skip codes → skipped[]; skipped car NOT written
# (mutant: skipped car written)
# ---------------------------------------------------------------------------

class TestSkippedCarNotWritten(_Base2cAssign):
    """RESTRICTED car must appear in skipped[] and NOT be written.

    Mutant: write skipped car → put_item called for it → MUST FAIL.
    """

    def test_skipped_car_not_written(self):
        """Pin = AZIMUTH; VIN-B (WINDROSE) → RESTRICTED → skipped.

        Mutant: write skipped car → put_item called → test asserts skipped, not assigned → MUST FAIL.
        """
        tmpl = _basic_template(restrictToDecoderManifest=AZIMUTH_BASE, signalsToCollect=[1])
        self._set_template(tmpl)
        resp = self._assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN-A', 'VIN-B']})
        self.assertEqual(resp['statusCode'], 200, self._body(resp))
        b = self._body(resp)
        # VIN-A (AZIMUTH) → written; VIN-B (WINDROSE) → RESTRICTED → skipped
        self.assertIn('VIN-A', b['assigned'])
        self.assertNotIn('VIN-B', b['assigned'])
        skipped_vins = [s['vehicleId'] for s in b['skipped']]
        self.assertIn('VIN-B', skipped_vins, 'VIN-B must appear in skipped[]')
        skipped_codes = {s['vehicleId']: s['code'] for s in b['skipped']}
        self.assertEqual(skipped_codes['VIN-B'], 'RESTRICTED')
        # Only VIN-A's row was written
        self.assertEqual(self.campaigns.put_item.call_count, 1)
        written_key = self.campaigns.put_item.call_args.kwargs['Item']['campaignId']
        self.assertIn('VIN-A', written_key)
        self.assertNotIn('VIN-B', written_key)

    def test_no_decodable_signals_skipped(self):
        """Signal 66 (AZIMUTH only) on VIN-B (WINDROSE) → NO_DECODABLE_SIGNALS → skipped."""
        tmpl = _basic_template(signalsToCollect=[66])
        self._set_template(tmpl)
        resp = self._assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN-B']})
        self.assertEqual(resp['statusCode'], 200, self._body(resp))
        b = self._body(resp)
        skipped_codes = {s['vehicleId']: s['code'] for s in b['skipped']}
        self.assertEqual(skipped_codes.get('VIN-B'), 'NO_DECODABLE_SIGNALS')
        self.campaigns.put_item.assert_not_called()


# ---------------------------------------------------------------------------
# MUST 4b: pin copied to written rows
# (mutant: pin not copied)
# ---------------------------------------------------------------------------

class TestPinCopiedToRow(_Base2cAssign):
    """restrictToDecoderManifest is copied to every written assignment row.

    Mutant: drop pin from row → row has no restrictToDecoderManifest → MUST FAIL.
    """

    def test_pin_copied_to_row(self):
        """Valid pin → written row carries restrictToDecoderManifest.

        Mutant: drop pin from item → assertIn fails → MUST FAIL.
        """
        tmpl = _basic_template(restrictToDecoderManifest=AZIMUTH_BASE, signalsToCollect=[1])
        self._set_template(tmpl)
        resp = self._assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN-A']})
        self.assertEqual(resp['statusCode'], 200, self._body(resp))
        self.campaigns.put_item.assert_called_once()
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertEqual(item.get('restrictToDecoderManifest'), AZIMUTH_BASE,
            'pin must be copied to the written assignment row')

    def test_no_pin_no_field_on_row(self):
        """No pin → restrictToDecoderManifest absent from written row."""
        tmpl = _basic_template(signalsToCollect=[1])
        self._set_template(tmpl)
        resp = self._assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN-A']})
        self.assertEqual(resp['statusCode'], 200, self._body(resp))
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertNotIn('restrictToDecoderManifest', item)

    def test_no_decoder_manifest_id_on_row(self):
        """2c: decoderManifestId must NOT be written on new assignment rows."""
        tmpl = _basic_template(signalsToCollect=[1])
        self._set_template(tmpl)
        resp = self._assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN-A']})
        self.assertEqual(resp['statusCode'], 200, self._body(resp))
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertNotIn('decoderManifestId', item,
            '2c: decoderManifestId must not be written on assignment rows')


# ---------------------------------------------------------------------------
# MUST 4c: write AFTER all ownership checks (all-or-nothing authz)
# (mutant: write before an ownership check)
# ---------------------------------------------------------------------------

class TestWriteAfterAllOwnershipChecks(unittest.TestCase):
    """Fleet membership check is all-or-nothing: a cross-fleet VIN refuses the whole request.

    Mutant: write VIN1's row before checking VIN2's fleet → put_item called → MUST FAIL.
    """

    def setUp(self):
        self.campaigns = _campaigns_mock()
        # Template returned for the fleet-operator event
        self.campaigns.get_item.return_value = {'Item': {
            'campaignId': CAMPAIGN_NAME,
            'campaignName': CAMPAIGN_NAME,
            'targetArn': 'template',
            'status': 'ACTIVE',
            'owner': 'fleet:fo-fleet',
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1],
        }}
        self.patcher = patch.object(api, 'campaigns_table', self.campaigns)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()

    def test_write_after_all_ownership_checks(self):
        """VIN1 is in-fleet, VIN2 is cross-fleet → 403, no rows written.

        Mutant: write VIN1 before checking VIN2 → put_item called → MUST FAIL.
        """
        # VIN1 belongs to 'fo-fleet'; VIN2 belongs to 'other-fleet'.
        mock_veh = MagicMock()

        def _query(**kw):
            vin = kw.get('ExpressionAttributeValues', {}).get(':v', '')
            items = {
                'VIN1': {'vehicleId': 'v-VIN1', 'vin': 'VIN1', 'fleetId': 'fo-fleet'},
                'VIN2': {'vehicleId': 'v-VIN2', 'vin': 'VIN2', 'fleetId': 'other-fleet'},
            }
            return {'Items': [items[vin]]} if vin in items else {'Items': []}

        def _get_item_fleet(Key, **_):
            # Fleet lookup by vehicleId GSI (called by _lookup_vin_fleet_id)
            vid = Key.get('vehicleId', '')
            fleets = {'v-VIN1': 'fo-fleet', 'v-VIN2': 'other-fleet'}
            return {'Item': {'vehicleId': vid, 'fleetId': fleets[vid]}} if vid in fleets else {}

        mock_veh.query.side_effect = _query
        mock_veh.get_item.side_effect = _get_item_fleet

        event = {
            'httpMethod': 'POST',
            'path': '/campaigns/assign',
            'body': json.dumps({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN1', 'VIN2']}),
            'requestContext': {'authorizer': {'claims': {
                'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': 'fleet-operator',
                'sub': 'test-fleet-op',
                'custom:fleetIds': 'fo-fleet',
            }}},
        }
        with patch.object(api, '_vehicles_ddb', mock_veh):
            resp = api.handler(event, {})

        self.assertEqual(resp['statusCode'], 403, json.loads(resp['body']))
        self.campaigns.put_item.assert_not_called()


# ---------------------------------------------------------------------------
# MUST 4d: other codes → 400, nothing written
# ---------------------------------------------------------------------------

class TestOtherCodeRefusal(_Base2cAssign):
    """An unexpected code from route_for_manifest (not a skip code) → 400, nothing written."""

    def test_condition_signal_undecodable_skipped(self):
        """CONDITION_SIGNAL_UNDECODABLE from per-car routing → car skipped, not 400.

        Signal 66 is in AZIMUTH but NOT in WINDROSE.
        - VIN-A (MERIDIAN-AZIMUTH → azimuth-v1): signal 66 decodable → sent
        - VIN-B (MERIDIAN-WINDROSE): signal 66 NOT decodable → CONDITION_SIGNAL_UNDECODABLE → skipped

        Template validation passes because signal 66 IS in some in-use manifest (AZIMUTH).
        Per-car routing then rejects VIN-B specifically.
        """
        # signal 66 is snapshot-only (not in catalog); add it to catalog so SIGNAL_UNKNOWN
        # doesn't fire at template validation.
        cat_with_66 = MagicMock()
        cat_with_66.scan.return_value = {'Items': [{'signal_id': sid} for sid in CATALOG_IDS + [66]]}
        tmpl = _basic_template(collectionScheme={
            'type': 'CONDITION_BASED',
            'conditionExpression': 'signal(66) > 0',
        }, signalsToCollect=[1])
        self._set_template(tmpl)
        with patch.object(api, 'signal_catalog_table', cat_with_66):
            resp = self._assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN-A', 'VIN-B']})
        self.assertEqual(resp['statusCode'], 200, self._body(resp))
        b = self._body(resp)
        # VIN-A (AZIMUTH): signal 66 decodable → sent
        self.assertIn('VIN-A', b['assigned'])
        # VIN-B (WINDROSE): signal 66 not in WINDROSE → CONDITION_SIGNAL_UNDECODABLE → skipped
        skipped_codes = {s['vehicleId']: s['code'] for s in b['skipped']}
        self.assertEqual(skipped_codes.get('VIN-B'), 'CONDITION_SIGNAL_UNDECODABLE',
            'VIN-B on WINDROSE must be CONDITION_SIGNAL_UNDECODABLE when condition signal absent')
        self.assertEqual(self.campaigns.put_item.call_count, 1)


# ---------------------------------------------------------------------------
# MUST 5: response has skipped, coverageByModel, carManifests; coverageByModel has carCount
# ---------------------------------------------------------------------------

class TestResponseFields(_Base2cAssign):
    """Response has required 2c fields: skipped, coverageByModel, carManifests."""

    def test_coverage_by_model_in_response(self):
        tmpl = _basic_template(signalsToCollect=[1])
        self._set_template(tmpl)
        resp = self._assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN-A', 'VIN-B']})
        self.assertEqual(resp['statusCode'], 200, self._body(resp))
        b = self._body(resp)
        self.assertIn('coverageByModel', b)
        names = {e['modelManifestName'] for e in b['coverageByModel']}
        self.assertIn('MERIDIAN-AZIMUTH', names)
        self.assertIn('MERIDIAN-WINDROSE', names)

    def test_coverage_car_count_per_model(self):
        """carCount on each coverageByModel entry counts requested cars for that model."""
        tmpl = _basic_template(signalsToCollect=[1])
        self._set_template(tmpl)
        resp = self._assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN-A', 'VIN-B']})
        b = self._body(resp)
        counts = {e['modelManifestName']: e['carCount'] for e in b['coverageByModel']}
        self.assertEqual(counts.get('MERIDIAN-AZIMUTH'), 1)
        self.assertEqual(counts.get('MERIDIAN-WINDROSE'), 1)

    def test_no_model_car_in_no_model_entry(self):
        """VIN-C has no model → carCount under '(no model)' entry."""
        tmpl = _basic_template(signalsToCollect=[1])
        self._set_template(tmpl)
        resp = self._assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN-A', 'VIN-C']})
        b = self._body(resp)
        no_model = next((e for e in b['coverageByModel'] if e['modelManifestName'] == '(no model)'), None)
        self.assertIsNotNone(no_model, 'Must have (no model) entry for cars without model')
        self.assertEqual(no_model['carCount'], 1)

    def test_skipped_key_in_response(self):
        tmpl = _basic_template(signalsToCollect=[1])
        self._set_template(tmpl)
        resp = self._assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN-A']})
        b = self._body(resp)
        self.assertIn('skipped', b)
        self.assertIsInstance(b['skipped'], list)

    def test_car_manifests_key_in_response(self):
        tmpl = _basic_template(signalsToCollect=[1])
        self._set_template(tmpl)
        resp = self._assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN-A']})
        b = self._body(resp)
        self.assertIn('carManifests', b)
        self.assertIsInstance(b['carManifests'], list)


# ---------------------------------------------------------------------------
# MUST 6 (implicit from brief): vehicles table never Scanned
# (mutant: vehicles table scanned)
# ---------------------------------------------------------------------------

class TestNoVehiclesScan(unittest.TestCase):
    """Vehicles table must never be Scanned; each car uses get_item by vehicleId.

    Mutant: replace get_item per VIN with a Scan → RaisingVehiclesTable raises → MUST FAIL.
    """

    def setUp(self):
        self.campaigns = _campaigns_mock()
        self.campaigns.get_item.return_value = {'Item': _basic_template(signalsToCollect=[1])}
        # RaisingVehiclesTable: Scan raises AssertionError; get_item returns vehicle data.
        self.raise_veh = RaisingVehiclesTable(items=_VEHICLE_ITEMS)
        self._patches = [
            patch.object(api, 'campaigns_table', self.campaigns),
            patch.object(api, 'signal_catalog_table', MagicMock(
                **{'scan.return_value': {'Items': [{'signal_id': sid} for sid in CATALOG_IDS]}}
            )),
            patch.object(api, 'decoder_table', _CTX_TABLES.decoder),
            patch.object(api, 'model_manifest_table', _CTX_TABLES.models),
            patch.object(api, '_vehicles_ddb', self.raise_veh),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def test_no_vehicles_scan(self):
        """Route must not scan the vehicles table (spec D5: vehicle IDs only by get_item).

        Mutant: replace get_item with vehicles Scan → RaisingVehiclesTable.scan() raises
        AssertionError → test catches it → MUST FAIL.
        """
        event = _post_assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN-A', 'VIN-B']})
        # Also add VIN mock for _resolve_vin_to_vehicle_id (uses query, not scan)
        # RaisingVehiclesTable doesn't have query; patch it.
        orig_query = getattr(self.raise_veh, 'query', None)

        def _query(**kw):
            vin = kw.get('ExpressionAttributeValues', {}).get(':v', '')
            item = _VEHICLE_ITEMS.get(vin)
            return {'Items': [dict(item)]} if item else {'Items': []}

        self.raise_veh.query = _query
        try:
            resp = api.handler(event, {})
            self.assertEqual(resp['statusCode'], 200, json.loads(resp['body']))
        except AssertionError as exc:
            if 'vehicles table scanned' in str(exc):
                self.fail('Vehicles table was scanned — must use get_item per car')
            raise


# ---------------------------------------------------------------------------
# Contract fixture test (MUST — spec D5; Group 6 reads this file)
# ---------------------------------------------------------------------------

class TestContractFixture(_Base2cAssign):
    """Build the assign response through the real handler and compare with the fixture.

    Freeze datetime.now() for deterministic output. The fixture is sorted-key JSON.
    Group 6 (UI tests) reads this file.
    """

    def _make_fixture_body(self):
        """Run a canonical assign and return the parsed response body."""
        tmpl = _basic_template(
            signalsToCollect=[1, 2],
            restrictToDecoderManifest=AZIMUTH_BASE,
        )
        self._set_template(tmpl)
        # VIN-A (MERIDIAN-AZIMUTH → azimuth-v1) → pin==base → written
        # VIN-B (MERIDIAN-WINDROSE) → pin!=base → RESTRICTED → skipped
        event = _post_assign({
            'campaignName': CAMPAIGN_NAME,
            'vehicles': ['VIN-A', 'VIN-B'],
        })
        with patch('data_processing_api.datetime', _FixedDatetime):
            resp = api.handler(event, {})
        self.assertEqual(resp['statusCode'], 200, json.loads(resp['body']))
        return json.loads(resp['body'])

    def test_contract_fixture_comparison(self):
        """Handler output must match the saved fixture (contract_2c_assign.json)."""
        fixture_path = FIXTURES_DIR / 'contract_2c_assign.json'
        if not fixture_path.exists():
            self.skipTest(
                'contract_2c_assign.json not yet written; '
                'run write_contract_fixture() to generate it'
            )
        got = self._make_fixture_body()
        want = json.loads(fixture_path.read_text())
        self.assertEqual(got, want, 'Response body differs from saved fixture')

    def write_contract_fixture(self):
        """Write fixtures/contract_2c_assign.json (called once to establish the contract)."""
        body = self._make_fixture_body()
        fixture_path = FIXTURES_DIR / 'contract_2c_assign.json'
        fixture_path.write_text(json.dumps(body, sort_keys=True, indent=2) + '\n')
        return fixture_path


# ---------------------------------------------------------------------------
# W3: assign's (no model) entry uses actual routing from route_for_manifest.
# code/undecodableSignals/conditionDecodable must match the routing result, not
# be hard-coded.
# ---------------------------------------------------------------------------


class TestNoModelCoverageEntryRouting(_Base2cAssign):
    """MUST (W3): the synthetic coverage entry for cars without an ACTIVE model must
    derive code/undecodableSignals/conditionDecodable from route_for_manifest, not
    hard-code code=None.

    Retire spec D3: VIN-C (no model) does not resolve, so it is skipped as MANIFEST_UNRESOLVED with
    unresolvedReason 'no model' and gets no row (no placeholder snapshot). The entry's code must agree with
    what 'skipped' shows for VIN-C.

    Mutants: (no model) entry hard-codes code=None; assign writes a row for an unresolved car (M4d).
    """

    def test_no_model_code_matches_routing(self):
        """VIN-C (no model) + pin=AZIMUTH_BASE → (no model) entry and skipped both say MANIFEST_UNRESOLVED."""
        tmpl = _basic_template(
            signalsToCollect=[1],
            restrictToDecoderManifest=AZIMUTH_BASE,
        )
        self._set_template(tmpl)
        # VIN-A: MERIDIAN-AZIMUTH → pin==base → written
        # VIN-C: no model → unresolved → skipped, no row
        resp = self._assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN-A', 'VIN-C']})
        b = self._body(resp)
        self.assertEqual(resp['statusCode'], 200, b)

        skipped = {s['vehicleId']: s for s in b.get('skipped', [])}
        self.assertEqual(skipped.get('VIN-C', {}).get('code'), 'MANIFEST_UNRESOLVED', skipped)
        self.assertEqual(skipped['VIN-C'].get('unresolvedReason'), 'no model', skipped)
        self.assertEqual(b['assigned'], ['VIN-A'], b)
        written = [c.kwargs['Item']['campaignId'] for c in self.campaigns.put_item.call_args_list]
        self.assertEqual(written, [f'{CAMPAIGN_NAME}-VIN-A'], 'an unresolved car must get no assignment row')

        no_model_entry = next(
            (e for e in b['coverageByModel'] if e['modelManifestName'] == '(no model)'),
            None,
        )
        self.assertIsNotNone(no_model_entry, 'Must have (no model) entry')
        self.assertEqual(
            no_model_entry.get('code'), 'MANIFEST_UNRESOLVED',
            f"(no model) entry code should be MANIFEST_UNRESOLVED (matches VIN-C skipped), "
            f"got {no_model_entry.get('code')!r}",
        )
        self.assertEqual(no_model_entry.get('unresolvedReason'), 'no model', no_model_entry)
        self.assertIsNone(no_model_entry.get('decoderManifest'), no_model_entry)

    def test_unknown_model_gets_own_coverage_entry(self):
        """VIN-G on model 'GHOST' (no model row) + pin=AZIMUTH_BASE → coverage entry named 'GHOST',
        unresolvedReason='unknown model GHOST', code matches skipped ('MANIFEST_UNRESOLVED'), no row.

        Mutant M8: unknown-model cars collapsed into '(no model)' / reason 'no model' → test MUST FAIL.
        """
        # Add VIN-G with model 'GHOST' (not in any model-manifest row)
        from unittest.mock import MagicMock as _MM
        veh_items = {**_VEHICLE_ITEMS, 'VIN-G': {'vehicleId': 'VIN-G', 'modelManifestName': 'GHOST'}}
        veh_mock = _vehicles_mock(veh_items)
        tmpl = _basic_template(
            signalsToCollect=[1],
            restrictToDecoderManifest=AZIMUTH_BASE,
        )
        self._set_template(tmpl)
        # Override vehicles patch with our custom one
        with patch.object(api, '_vehicles_ddb', veh_mock):
            resp = self._assign({'campaignName': CAMPAIGN_NAME, 'vehicles': ['VIN-G']})

        b = self._body(resp)
        self.assertEqual(resp['statusCode'], 200, b)

        # VIN-G (GHOST) does not resolve → skipped as MANIFEST_UNRESOLVED, no row (retire spec D3)
        skipped_codes = {s['vehicleId']: s['code'] for s in b.get('skipped', [])}
        self.assertEqual(skipped_codes.get('VIN-G'), 'MANIFEST_UNRESOLVED',
                         f"VIN-G should be MANIFEST_UNRESOLVED in skipped, got: {skipped_codes}")
        self.campaigns.put_item.assert_not_called()

        # Coverage must have an entry named 'GHOST', not '(no model)'
        ghost_entry = next(
            (e for e in b['coverageByModel'] if e['modelManifestName'] == 'GHOST'),
            None,
        )
        self.assertIsNotNone(ghost_entry,
            f"Must have a coverage entry named 'GHOST'; got: {[e['modelManifestName'] for e in b['coverageByModel']]}")
        self.assertEqual(ghost_entry.get('unresolvedReason'), 'unknown model GHOST',
            f"unresolvedReason should be 'unknown model GHOST', got {ghost_entry.get('unresolvedReason')!r}")
        self.assertEqual(ghost_entry.get('code'), skipped_codes.get('VIN-G'),
            f"coverage entry code {ghost_entry.get('code')!r} should match skipped code "
            f"{skipped_codes.get('VIN-G')!r}")
        # Must NOT collapse into '(no model)'
        no_model_entry = next(
            (e for e in b['coverageByModel'] if e['modelManifestName'] == '(no model)'),
            None,
        )
        self.assertIsNone(no_model_entry, "GHOST model must not collapse into '(no model)' entry")


if __name__ == '__main__':
    # Write the fixture file when run directly.
    # Usage: cd services/data_processing && python -m tests.test_campaign_assign_2c
    import os as _os
    _os.chdir(_os.path.join(_os.path.dirname(__file__), '..'))
    sys.path.insert(0, 'lambda')
    suite = unittest.TestLoader().loadTestsFromTestCase(TestContractFixture)
    obj = TestContractFixture('write_contract_fixture')
    obj.setUp()
    path = obj.write_contract_fixture()
    obj.tearDown()
    print(f'Wrote fixture: {path}')
    unittest.main()


# prompt 302: connected-services grants need a CS-portal ID token; claims above carry its aud.
import os as _p302_os  # noqa: E402
from unittest.mock import patch as _p302_patch  # noqa: E402

_CS_PORTAL_ENV = _p302_patch.dict(_p302_os.environ, {'CS_PORTAL_CLIENT_ID': 'cs-portal-client-test'})


def setUpModule():
    _CS_PORTAL_ENV.start()


def tearDownModule():
    _CS_PORTAL_ENV.stop()
