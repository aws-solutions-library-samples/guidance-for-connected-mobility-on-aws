# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""T5.2b (FWE parity 2c): update_campaign 2c rules — pin propagation, skipped, no decoderManifestId write.

MUSTs each with a test; mutants:
  guard-dm-set:        decoderManifestId = :dm SET again
  guard-pin-prop:  pin not propagated to assignment rows
  guard-cleared-pin:   cleared pin left on assignment rows (no REMOVE)
  guard-skipped:  skipped car omitted from skipped list
  guard-write-order:  a write before the ownership checks
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

LAMBDA_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'lambda'))
if LAMBDA_DIR not in sys.path:
    sys.path.insert(0, LAMBDA_DIR)
TESTS_DIR = os.path.abspath(os.path.dirname(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

with patch.dict(os.environ, {
    'SIGNAL_CATALOG_TABLE': 'test-signal-catalog',
    'DATA_SOURCE_CONFIGS_TABLE': 'test-data-sources',
    'MANIFESTS_BUCKET': 'test-manifests',
    'CAMPAIGNS_TABLE': 'test-campaigns',
    'DEPLOYMENT_STAGE': 'test',
    'AWS_DEFAULT_REGION': os.environ.get('AWS_DEFAULT_REGION', 'us-west-2'),
}):
    import data_processing_api as api

from manifest_fakes import fake_manifest_tables, model, RaisingVehiclesTable

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
BASELINE = 'retired-base-v1'
OTHER_BASE = 'meridian-azimuth-v1'
CAMPAIGN_NAME = 'fleet-telemetry-2c'
_SCHEME = {'type': 'TIME_BASED', 'periodMs': 60000}
_SIGNALS = [1, 2]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _cs_event(body):
    return {
        'httpMethod': 'PUT',
        'path': '/campaigns',
        'body': json.dumps(body),
        'requestContext': {'authorizer': {'claims': {
            'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': 'connected-services',
            'sub': 'test-sub',
        }}},
    }


def _campaigns_mock():
    t = MagicMock()
    t.meta.client.exceptions.ConditionalCheckFailedException = type(
        'ConditionalCheckFailedException', (Exception,), {}
    )
    return t


def _catalog_mock(ids=None):
    m = MagicMock()
    m.scan.return_value = {'Items': [{'signal_id': sid} for sid in (ids or [1, 2, 3])]}
    return m


def _template_row(**kw):
    base = {
        'campaignId': CAMPAIGN_NAME,
        'campaignName': CAMPAIGN_NAME,
        'targetArn': 'template',
        'status': 'ACTIVE',
        'owner': 'oem',
        'collectionScheme': _SCHEME,
        'signalsToCollect': _SIGNALS,
    }
    base.update(kw)
    return base


def _assignment_row(vin, **kw):
    base = {
        'campaignId': f'{CAMPAIGN_NAME}-{vin}',
        'campaignName': CAMPAIGN_NAME,
        'targetArn': f'vehicle:{vin}',
        'status': 'RUNNING',
        'owner': 'oem',
        'collectionScheme': _SCHEME,
        'signalsToCollect': _SIGNALS,
    }
    base.update(kw)
    return base


class _Base2c(unittest.TestCase):
    """Base: two published manifests, one model per manifest; no vehicles table scan allowed."""

    def setUp(self):
        # Published: retired-base-v1 (no model refers to it) + other. One ACTIVE model pointing at other.
        self.ctx_tables = fake_manifest_tables(
            {BASELINE: [1, 2, 3], OTHER_BASE: [1, 2, 66]},
            models=[model('MERIDIAN-AZIMUTH', OTHER_BASE)],
        )
        self.campaigns = _campaigns_mock()
        self.cat = _catalog_mock()
        self.vehicles = RaisingVehiclesTable()

        self.p_dec = patch.object(api, 'decoder_table', self.ctx_tables.decoder)
        self.p_model = patch.object(api, 'model_manifest_table', self.ctx_tables.models)
        self.p_camp = patch.object(api, 'campaigns_table', self.campaigns)
        self.p_cat = patch.object(api, 'signal_catalog_table', self.cat)
        self.p_veh = patch.object(api, '_vehicles_ddb', self.vehicles)
        for p in (self.p_dec, self.p_model, self.p_camp, self.p_cat, self.p_veh):
            p.start()

    def tearDown(self):
        for p in (self.p_dec, self.p_model, self.p_camp, self.p_cat, self.p_veh):
            p.stop()

    def _update(self, body):
        return api.handler(_cs_event(body), {})

    def _body(self, resp):
        return json.loads(resp['body'])

    def _set_rows(self, rows_by_key):
        def _gi(Key):
            return {'Item': rows_by_key[Key['campaignId']]} if Key['campaignId'] in rows_by_key else {}
        self.campaigns.get_item.side_effect = _gi

    def _set_scan(self, items, page2=None):
        if page2 is None:
            self.campaigns.scan.return_value = {'Items': items}
        else:
            self.campaigns.scan.side_effect = [
                {'Items': items, 'LastEvaluatedKey': {'campaignId': 'p1'}},
                {'Items': page2},
            ]


# ---------------------------------------------------------------------------
# 1. decoderManifestId no longer required
# ---------------------------------------------------------------------------

class TestNoManifestRequired(_Base2c):
    """D5: decoderManifestId absent → no MANIFEST_REQUIRED; any body value → 400 (retire spec D4, no deprecated note)."""

    def setUp(self):
        super().setUp()
        self._set_rows({CAMPAIGN_NAME: _template_row()})
        self._set_scan([])

    def test_no_decoder_manifest_id_in_body_200(self):
        """Content edit without decoderManifestId succeeds (no MANIFEST_REQUIRED)."""
        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': _SCHEME,
            'signalsToCollect': [1, 2],
        })
        self.assertEqual(resp['statusCode'], 200)
        body = self._body(resp)
        # Must not carry MANIFEST_REQUIRED
        codes = [e.get('code') for e in body.get('errors', [])]
        self.assertNotIn('MANIFEST_REQUIRED', codes)

    def test_non_baseline_decoder_manifest_id_400(self):
        """Body with a decoderManifestId → 400 MANIFEST_ID_UNSUPPORTED before any write."""
        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': _SCHEME,
            'signalsToCollect': [1, 2],
            'decoderManifestId': 'retired-base-v0',
        })
        self.assertEqual(resp['statusCode'], 400)
        body = self._body(resp)
        codes = [e.get('code') for e in body.get('errors', [])]
        self.assertIn('MANIFEST_ID_UNSUPPORTED', codes)
        # No write before the refusal
        self.campaigns.update_item.assert_not_called()


# ---------------------------------------------------------------------------
# 2. guard-dm-set: decoderManifestId must not be written
# ---------------------------------------------------------------------------

class TestNoDecoderManifestIdWritten(_Base2c):
    """guard-dm-set guard: decoderManifestId = :dm must not appear in any UpdateExpression."""

    def test_dm_not_written_to_template_or_assignments(self):
        """No update_item call writes :dm or sets decoderManifestId (D5)."""
        a1 = _assignment_row('VIN001')
        self._set_rows({CAMPAIGN_NAME: _template_row()})
        self._set_scan([a1])

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': _SCHEME,
            'signalsToCollect': [1, 2],
        })
        self.assertEqual(resp['statusCode'], 200)
        # guard-dm-set: if decoderManifestId = :dm is added back, this fails.
        for c in self.campaigns.update_item.call_args_list:
            vals = c[1].get('ExpressionAttributeValues', {})
            self.assertNotIn(':dm', vals, 'decoderManifestId must not be in ExpressionAttributeValues')
            expr = c[1].get('UpdateExpression', '')
            self.assertNotIn('decoderManifestId', expr, 'decoderManifestId must not be in UpdateExpression SET')


# ---------------------------------------------------------------------------
# 3. Pin propagation to assignment rows
# ---------------------------------------------------------------------------

class TestPinPropagation(_Base2c):
    """guard-pin-prop: pin must be written to every assignment row."""

    def test_pin_set_on_template_and_assignments(self):
        """Adding a pin propagates it to all assignment rows via SET :pin."""
        a1 = _assignment_row('VIN001')
        a2 = _assignment_row('VIN002')
        self._set_rows({CAMPAIGN_NAME: _template_row()})
        self._set_scan([a1, a2])
        self.vehicles.items['VIN001'] = {'vehicleId': 'VIN001', 'modelManifestName': 'MERIDIAN-AZIMUTH'}
        self.vehicles.items['VIN002'] = {'vehicleId': 'VIN002', 'modelManifestName': 'MERIDIAN-AZIMUTH'}

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': _SCHEME,
            'signalsToCollect': [1, 2],
            'restrictToDecoderManifest': OTHER_BASE,
        })
        self.assertEqual(resp['statusCode'], 200)
        # Template (index 0) and each assignment carry :pin = OTHER_BASE.
        # guard-pin-prop: without propagation, assignment writes lack :pin.
        for c in self.campaigns.update_item.call_args_list:
            vals = c[1].get('ExpressionAttributeValues', {})
            self.assertEqual(vals.get(':pin'), OTHER_BASE,
                f'update_item call missing :pin={OTHER_BASE}: key={c[1].get("Key")}')

    def test_pin_in_response_coverage(self):
        """Response includes coverageByModel."""
        self._set_rows({CAMPAIGN_NAME: _template_row()})
        self._set_scan([])
        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': _SCHEME,
            'signalsToCollect': [1, 2],
            'restrictToDecoderManifest': BASELINE,
        })
        self.assertEqual(resp['statusCode'], 200)
        body = self._body(resp)
        self.assertIn('coverageByModel', body)
        self.assertIsInstance(body['coverageByModel'], list)

    def test_no_pin_no_set_no_remove_on_template(self):
        """When body has no restrictToDecoderManifest and stored row has none, template write has no pin op."""
        self._set_rows({CAMPAIGN_NAME: _template_row()})
        self._set_scan([])
        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': _SCHEME,
            'signalsToCollect': [1, 2],
        })
        self.assertEqual(resp['statusCode'], 200)
        tmpl_call = self.campaigns.update_item.call_args_list[0][1]
        self.assertNotIn(':pin', tmpl_call.get('ExpressionAttributeValues', {}))
        # No REMOVE for pin on template when not clearing
        expr = tmpl_call.get('UpdateExpression', '')
        self.assertNotIn('restrictToDecoderManifest', expr.split('REMOVE')[-1] if 'REMOVE' in expr else '')


# ---------------------------------------------------------------------------
# 4. guard-cleared-pin: cleared pin REMOVEd from assignment rows
# ---------------------------------------------------------------------------

class TestClearedPinRemoved(_Base2c):
    """guard-cleared-pin: when body clears pin (null), assignment rows get REMOVE restrictToDecoderManifest."""

    def test_null_pin_in_body_removes_from_assignments(self):
        """Body with restrictToDecoderManifest: null → REMOVE on assignment rows."""
        # Template and assignment both have a pin stored.
        tmpl = _template_row(restrictToDecoderManifest=BASELINE)
        a1 = _assignment_row('VIN001', restrictToDecoderManifest=BASELINE)
        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([a1])

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': _SCHEME,
            'signalsToCollect': [1, 2],
            'restrictToDecoderManifest': None,  # explicit clear
        })
        self.assertEqual(resp['statusCode'], 200)
        # Template (index 0) and assignment (index 1) must REMOVE restrictToDecoderManifest.
        # guard-cleared-pin: without REMOVE, cleared pin survives on assignment rows.
        for c in self.campaigns.update_item.call_args_list:
            expr = c[1].get('UpdateExpression', '')
            self.assertIn('restrictToDecoderManifest', expr,
                f'REMOVE restrictToDecoderManifest missing for {c[1].get("Key")}')
            # Must be in REMOVE clause, not SET
            self.assertNotIn(':pin', c[1].get('ExpressionAttributeValues', {}))

    def test_blank_pin_in_body_removes_from_assignments(self):
        """Body with restrictToDecoderManifest: '' (blank) also clears the pin."""
        tmpl = _template_row(restrictToDecoderManifest=BASELINE)
        a1 = _assignment_row('VIN001', restrictToDecoderManifest=BASELINE)
        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([a1])

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': _SCHEME,
            'signalsToCollect': [1, 2],
            'restrictToDecoderManifest': '',
        })
        self.assertEqual(resp['statusCode'], 200)
        for c in self.campaigns.update_item.call_args_list:
            expr = c[1].get('UpdateExpression', '')
            self.assertIn('restrictToDecoderManifest', expr)
            self.assertNotIn(':pin', c[1].get('ExpressionAttributeValues', {}))

    def test_no_pin_key_in_body_does_not_remove_from_template(self):
        """When body has no restrictToDecoderManifest key, template does not get a REMOVE clause for it."""
        tmpl = _template_row()  # no pin on stored row either
        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([])

        self._update({'campaignId': CAMPAIGN_NAME, 'collectionScheme': _SCHEME, 'signalsToCollect': [1, 2]})
        tmpl_call = self.campaigns.update_item.call_args_list[0][1]
        expr = tmpl_call.get('UpdateExpression', '')
        # No REMOVE clause at all, or REMOVE clause doesn't mention restrictToDecoderManifest.
        remove_part = expr.split('REMOVE', 1)[1] if 'REMOVE' in expr else ''
        self.assertNotIn('restrictToDecoderManifest', remove_part)


# ---------------------------------------------------------------------------
# 5. guard-skipped: skipped car listed in response
# ---------------------------------------------------------------------------

class TestSkippedList(_Base2c):
    """guard-skipped: cars whose model uses a different manifest than the pin are listed in skipped."""

    def setUp(self):
        super().setUp()
        # VIN001 uses OTHER_BASE model; VIN002 also uses OTHER_BASE model.
        self.vehicles.items['VIN001'] = {'vehicleId': 'VIN001', 'modelManifestName': 'MERIDIAN-AZIMUTH'}
        self.vehicles.items['VIN002'] = {'vehicleId': 'VIN002', 'modelManifestName': 'MERIDIAN-AZIMUTH'}

    def test_running_vehicle_on_other_manifest_in_skipped(self):
        """RUNNING vehicle whose model uses OTHER_BASE appears in skipped when template pins to BASELINE."""
        a1 = _assignment_row('VIN001')  # RUNNING, model uses OTHER_BASE
        self._set_rows({CAMPAIGN_NAME: _template_row()})
        self._set_scan([a1])

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': _SCHEME,
            'signalsToCollect': [1, 2],
            'restrictToDecoderManifest': BASELINE,  # pin to baseline; VIN001 uses OTHER_BASE
        })
        self.assertEqual(resp['statusCode'], 200)
        body = self._body(resp)
        # guard-skipped: without the skipped build loop, 'skipped' is empty or absent.
        self.assertIn('skipped', body)
        self.assertTrue(any(s['vehicleId'] == 'VIN001' for s in body['skipped']),
            f"VIN001 must appear in skipped; got: {body['skipped']}")
        skip = next(s for s in body['skipped'] if s['vehicleId'] == 'VIN001')
        self.assertEqual(skip['code'], 'RESTRICTED')
        self.assertIn('RESTRICTED', skip['reason'])
        # Row is still updated (processor handles the restriction)
        self.assertIn(a1['campaignId'], body['updatedRows'])

    def test_all_row_not_in_skipped(self):
        """'all' assignment rows produce no per-car skipped entry (no vehicles scan)."""
        a_all = {
            'campaignId': f'{CAMPAIGN_NAME}-all',
            'campaignName': CAMPAIGN_NAME,
            'targetArn': 'all',
            'status': 'RUNNING',
            'owner': 'oem',
            'collectionScheme': _SCHEME,
            'signalsToCollect': _SIGNALS,
        }
        self._set_rows({CAMPAIGN_NAME: _template_row()})
        self._set_scan([a_all])

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': _SCHEME,
            'signalsToCollect': [1, 2],
            'restrictToDecoderManifest': BASELINE,
        })
        self.assertEqual(resp['statusCode'], 200)
        body = self._body(resp)
        # No entry in skipped for 'all' rows (no vehicleId to report)
        self.assertEqual(body.get('skipped', []), [])
        # Vehicles table must not have been scanned
        # (RaisingVehiclesTable.scan raises AssertionError — not calling it means test passes)

    def test_non_running_vehicle_not_in_skipped(self):
        """SUSPENDED assignment rows are not checked for skipped."""
        a1 = _assignment_row('VIN001', status='SUSPENDED')
        self._set_rows({CAMPAIGN_NAME: _template_row()})
        self._set_scan([a1])

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': _SCHEME,
            'signalsToCollect': [1, 2],
            'restrictToDecoderManifest': BASELINE,
        })
        self.assertEqual(resp['statusCode'], 200)
        body = self._body(resp)
        self.assertEqual(body.get('skipped', []), [])

    def test_no_pin_no_skipped_check(self):
        """Without a pin, skipped is empty regardless of car manifests."""
        a1 = _assignment_row('VIN001')
        self._set_rows({CAMPAIGN_NAME: _template_row()})
        self._set_scan([a1])

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': _SCHEME,
            'signalsToCollect': [1, 2],
        })
        self.assertEqual(resp['statusCode'], 200)
        body = self._body(resp)
        self.assertEqual(body.get('skipped', []), [])
        # No vehicle lookup when no pin
        self.assertEqual(self.vehicles.gets, [])


# ---------------------------------------------------------------------------
# 6. guard-write-order: ownership checked before first write (all-or-nothing)
# ---------------------------------------------------------------------------

class TestOwnershipBeforeWrite(_Base2c):
    """guard-write-order: ownership check on every assignment row must happen before any write."""

    def test_ownership_failure_no_write_with_pin(self):
        """403 when one assignment row is unowned; no write to template or other rows."""
        tmpl = _template_row(owner='fleet:fleet-A')
        a1 = _assignment_row('VIN001', owner='fleet:fleet-A')
        a2 = _assignment_row('VIN002', owner='fleet:other')  # different owner

        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([a1, a2])

        fleet_event = {
            'httpMethod': 'PUT', 'path': '/campaigns',
            'body': json.dumps({
                'campaignId': CAMPAIGN_NAME,
                'collectionScheme': _SCHEME,
                'signalsToCollect': [1, 2],
                'restrictToDecoderManifest': BASELINE,
            }),
            'requestContext': {'authorizer': {'claims': {
                'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': 'fleet-operator',
                'custom:fleetIds': 'fleet-A',
                'sub': 'fleet-a-sub',
            }}},
        }
        resp = api.handler(fleet_event, {})
        self.assertEqual(resp['statusCode'], 403)
        # guard-write-order: if writes happen before ownership loop, update_item gets called.
        self.campaigns.update_item.assert_not_called()


# ---------------------------------------------------------------------------
# 7. Contract fixture test
# ---------------------------------------------------------------------------

class TestContractFixture(_Base2c):
    """The handler's output for a template edit with propagation matches the stored fixture."""

    _FIXTURE_PATH = os.path.join(os.path.dirname(__file__), 'fixtures', 'contract_2c_update.json')

    def _freeze_now(self, iso):
        """Patch datetime to return a fixed value so the fixture is stable."""
        from unittest.mock import patch as _p
        from datetime import datetime as _dt, timezone as _tz
        fixed = _dt.fromisoformat(iso)
        return _p('data_processing_api.datetime', wraps=_dt, **{'now.return_value': fixed})

    def test_matches_fixture(self):
        """Handler output equals the stored fixture (Group 6 UI tests will read this file)."""
        FIXED_ISO = '2026-12-05T10:00:00+00:00'
        a1 = _assignment_row('VIN001')
        self._set_rows({CAMPAIGN_NAME: _template_row()})
        self._set_scan([a1])

        body_in = {
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': _SCHEME,
            'signalsToCollect': [1, 2],
            'restrictToDecoderManifest': BASELINE,
        }
        # VIN001 uses OTHER_BASE model → will be RESTRICTED (skipped)
        self.vehicles.items['VIN001'] = {'vehicleId': 'VIN001', 'modelManifestName': 'MERIDIAN-AZIMUTH'}

        with self._freeze_now(FIXED_ISO):
            resp = self._update(body_in)

        self.assertEqual(resp['statusCode'], 200)
        body_out = self._body(resp)

        # Write fixture on first run; compare on subsequent runs.
        if not os.path.exists(self._FIXTURE_PATH):
            os.makedirs(os.path.dirname(self._FIXTURE_PATH), exist_ok=True)
            import json as _json
            with open(self._FIXTURE_PATH, 'w') as f:
                _json.dump(body_out, f, sort_keys=True, indent=2)
                f.write('\n')

        import json as _json
        with open(self._FIXTURE_PATH) as f:
            expected = _json.load(f)
        self.assertEqual(body_out, expected)



# ---------------------------------------------------------------------------
# W1 (PUT part): PUT's coverageByModel routes the stored row's legacy
# decoderManifestId so an unpinned row carrying any non-blank value shows
# LEGACY_MANIFEST_ID on every model; a pin supersedes it.
# ---------------------------------------------------------------------------


class TestPutCoverageRoutesStoredLegacyManifestId(_Base2c):
    """MUST (W1): PUT coverage includes the stored row's legacy decoderManifestId.

    Scenario A: unpinned template carrying stored decoderManifestId='retired-base-v0'
    (any non-blank value) → every model in coverageByModel shows code='LEGACY_MANIFEST_ID'.

    Scenario B: pinned template with same stored value → pin supersedes it
    → models for the pin's base show code=None, others RESTRICTED.

    Mutant: PUT coverage ignores the stored legacy value → code=None for all models → MUST FAIL.
    """

    def _set_template_legacy(self, legacy_id):
        """Set a template row that has a stored decoderManifestId."""
        row = _template_row(decoderManifestId=legacy_id)
        self.campaigns.get_item.return_value = {'Item': row}
        self.campaigns.scan.return_value = {'Items': []}  # no assignment rows

    def test_unpinned_stored_legacy_gives_legacy_manifest_id_on_every_model(self):
        """Unpinned row with stored legacy decoderManifestId='retired-base-v0' →
        every coverageByModel entry has code='LEGACY_MANIFEST_ID'.

        Mutant: ignore stored legacy value → code=None → MUST FAIL.
        """
        self._set_template_legacy('retired-base-v0')
        body = {
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': _SCHEME,
            'signalsToCollect': [1],
        }
        resp = self._update(body)
        self.assertEqual(resp['statusCode'], 200, json.loads(resp['body']))
        b = json.loads(resp['body'])
        self.assertIn('coverageByModel', b)
        for entry in b['coverageByModel']:
            self.assertEqual(
                entry.get('code'), 'LEGACY_MANIFEST_ID',
                f"model {entry['modelManifestName']} should have LEGACY_MANIFEST_ID, got {entry.get('code')!r}",
            )

    def test_pin_supersedes_stored_legacy_manifest_id(self):
        """Pin present → route uses rule 1 (RESTRICTED/sent); stored legacy no longer dominates.

        Pin = OTHER_BASE (meridian-azimuth-v1); MERIDIAN-AZIMUTH resolves to it → code=None.
        Only one model exists here; a model on another base would be RESTRICTED.
        Mutant: pin doesn't supersede → all models LEGACY_MANIFEST_ID → test MUST FAIL.
        """
        self._set_template_legacy('retired-base-v0')
        body = {
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': _SCHEME,
            'signalsToCollect': [1],
            'restrictToDecoderManifest': OTHER_BASE,
        }
        resp = self._update(body)
        self.assertEqual(resp['statusCode'], 200, json.loads(resp['body']))
        b = json.loads(resp['body'])
        for entry in b['coverageByModel']:
            self.assertNotEqual(
                entry.get('code'), 'LEGACY_MANIFEST_ID',
                f"model {entry['modelManifestName']}: pin should supersede legacy; got LEGACY_MANIFEST_ID",
            )


# ---------------------------------------------------------------------------
# W1 (refusal part): clearing the pin on a legacy template → 400 before any write
# ---------------------------------------------------------------------------


class TestRefusalOnLegacyTemplatePinClear(_Base2c):
    """MUST (W1 refusal): PUT that leaves a template unpinned when stored decoderManifestId
    is non-blank → 400 LEGACY_MANIFEST_ID, zero writes.

    Mutant: guard absent → 200, both rows written (pin REMOVED) → MUST FAIL.
    """

    def test_clear_pin_on_legacy_template_400_no_writes(self):
        """Template with decoderManifestId='retired-base-v0' + stored pin; body clears pin →
        400 LEGACY_MANIFEST_ID before any write.

        Mutant: allow the clear → 200, writes happen → put_item/update_item called → MUST FAIL.
        """
        # Template has a stored decoderManifestId AND a pin.
        tmpl = _template_row(
            decoderManifestId='retired-base-v0',
            restrictToDecoderManifest=OTHER_BASE,
        )
        # 2c assignment row: has pin, no decoderManifestId.
        a1 = _assignment_row('VIN001', restrictToDecoderManifest=OTHER_BASE)
        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([a1])

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': _SCHEME,
            'signalsToCollect': [1, 2],
            'restrictToDecoderManifest': None,  # explicit clear
        })
        self.assertEqual(resp['statusCode'], 400)
        b = self._body(resp)
        codes = [e['code'] for e in b.get('errors', [])]
        self.assertIn('LEGACY_MANIFEST_ID', codes)
        # No write must have occurred.
        self.campaigns.update_item.assert_not_called()

    def test_put_keeping_pin_on_legacy_template_succeeds(self):
        """Same template; body keeps/keeps existing pin → 200 (pin present, no refusal)."""
        tmpl = _template_row(
            decoderManifestId='retired-base-v0',
            restrictToDecoderManifest=OTHER_BASE,
        )
        a1 = _assignment_row('VIN001', restrictToDecoderManifest=OTHER_BASE)
        self.vehicles.items['VIN001'] = {'vehicleId': 'VIN001', 'modelManifestName': 'MERIDIAN-AZIMUTH'}
        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([a1])

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': _SCHEME,
            'signalsToCollect': [1, 2],
            'restrictToDecoderManifest': OTHER_BASE,  # keep the pin
        })
        self.assertEqual(resp['statusCode'], 200, self._body(resp))

    def test_put_setting_new_pin_on_legacy_template_succeeds(self):
        """Body sets a pin (previously none stored) → 200, pin written to both rows."""
        tmpl = _template_row(decoderManifestId='retired-base-v0')  # no pin stored
        a1 = _assignment_row('VIN001')
        self.vehicles.items['VIN001'] = {'vehicleId': 'VIN001', 'modelManifestName': 'MERIDIAN-AZIMUTH'}
        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([a1])

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': _SCHEME,
            'signalsToCollect': [1, 2],
            'restrictToDecoderManifest': OTHER_BASE,
        })
        self.assertEqual(resp['statusCode'], 200, self._body(resp))
        # Pin must be written to both rows.
        for c in self.campaigns.update_item.call_args_list:
            vals = c[1].get('ExpressionAttributeValues', {})
            self.assertEqual(vals.get(':pin'), OTHER_BASE)


if __name__ == '__main__':
    unittest.main()


# ---------------------------------------------------------------------------
# Retire spec T6.2c, mutant M4 (spec 2026-12-07-retire-cms-fleet-model D4 "Legacy decoderManifestId"):
# decoderManifestId retired-base-v1 on PUT → 400 MANIFEST_ID_UNSUPPORTED naming restrictToDecoderManifest, no
# deprecated note, zero writes. RED until T7.4b.
# ---------------------------------------------------------------------------

class TestRetireLegacyManifestIdRefused(_Base2c):

    def setUp(self):
        super().setUp()
        self._set_rows({CAMPAIGN_NAME: _template_row()})
        self._set_scan([_assignment_row('VIN001')])

    def _body_with(self, **kw):
        return {'campaignId': CAMPAIGN_NAME, 'collectionScheme': _SCHEME, 'signalsToCollect': [1, 2], **kw}

    def test_retire_update_retired_base_refused(self):
        resp = self._update(self._body_with(decoderManifestId=BASELINE))
        body = self._body(resp)
        self.assertEqual(resp['statusCode'], 400, body)
        errs = body.get('errors', [])
        self.assertIn('MANIFEST_ID_UNSUPPORTED', [e.get('code') for e in errs], body)
        self.assertTrue(any('restrictToDecoderManifest' in e.get('message', '') for e in errs), body)
        self.assertNotIn('deprecated', body)
        for m in ('put_item', 'update_item', 'delete_item', 'batch_writer', 'transact_write_items'):
            self.assertFalse(getattr(self.campaigns, m).called, f'{m} called on refusal')

    def test_retire_update_control_without_field_succeeds(self):
        resp = self._update(self._body_with())
        self.assertEqual(resp['statusCode'], 200, self._body(resp))
        self.assertTrue(self.campaigns.update_item.called)


# prompt 302: connected-services grants need a CS-portal ID token; claims above carry its aud.
import os as _p302_os  # noqa: E402
from unittest.mock import patch as _p302_patch  # noqa: E402

_CS_PORTAL_ENV = _p302_patch.dict(_p302_os.environ, {'CS_PORTAL_CLIENT_ID': 'cs-portal-client-test'})


def setUpModule():
    _CS_PORTAL_ENV.start()


def tearDownModule():
    _CS_PORTAL_ENV.stop()
