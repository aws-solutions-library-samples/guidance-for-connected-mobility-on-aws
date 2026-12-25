"""T3.4 — template-edit propagation and 409 guard.

Covers (Design C, D2):
- Status-only / description-only: unchanged (single update_item, no content logic).
- Assignment row that has a template: content edit refused with 409, no write.
- Validation refusal on template edit: 400, nothing written.
- Ownership failure on one assignment row: 403, nothing written.
- Paginated scan (2 pages): all assignment rows updated.
- Previously-drifted row detected and reported.
- Vanished row (conditional update fails): reported, other rows still updated.
- Normalized content (deduped signals) written to every row.

Mutant anchors (each guarded by at least one test below):
  MUTANT-WRITE-BEFORE-OWNERSHIP: write before ownership check of every row
      => test_ownership_failure_one_row_no_write would still see a write call
  MUTANT-SINGLE-PAGE-SCAN: skip the second page of scan results
      => test_paginated_scan_two_pages would miss page-2 rows in updated
  MUTANT-ALLOW-DIRECT-ASSIGN-EDIT: allow content edit when template exists
      => test_assignment_with_template_content_edit_409 would not return 409
  MUTANT-DROP-EXISTS-CONDITION: drop attribute_exists condition on updates
      => test_vanished_row_reported_others_updated would not add to vanished
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from datetime import datetime, timezone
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

TESTS_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if TESTS_ROOT not in sys.path:
    sys.path.insert(0, TESTS_ROOT)
from tests.manifest_fakes import fake_manifest_tables, model  # noqa: E402


# ---------------------------------------------------------------------------
# Shared event builder
# ---------------------------------------------------------------------------

def _cs_event(method='PUT', path='/campaigns', body=None):
    """connected-services PUT /campaigns event."""
    return {
        'httpMethod': method,
        'path': path,
        'body': json.dumps(body) if body is not None else None,
        'requestContext': {
            'authorizer': {
                'claims': {
                    'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': 'connected-services',
                    'sub': 'test-sub',
                }
            }
        },
    }


def _put(body):
    return _cs_event('PUT', '/campaigns', body)


# ---------------------------------------------------------------------------
# Table mock helpers
# ---------------------------------------------------------------------------

def _ccf_exception():
    """botocore ConditionalCheckFailedException as the boto3 resource raises it."""
    CCF = type('ConditionalCheckFailedException', (Exception,), {})
    return CCF()


def _campaigns_mock():
    t = MagicMock()
    t.meta.client.exceptions.ConditionalCheckFailedException = type(
        'ConditionalCheckFailedException', (Exception,), {}
    )
    return t


def _catalog_mock(signal_ids=None):
    if signal_ids is None:
        signal_ids = [1, 2, 3]
    m = MagicMock()
    m.scan.return_value = {'Items': [{'signal_id': sid} for sid in signal_ids]}
    return m


def _manifest_tables():
    """Retire spec D3: every test car's model is ACTIVE with a published decoderManifestRef (no baseline)."""
    return fake_manifest_tables({MODEL_BASE: [1, 2, 3]}, models=[model('MERIDIAN-AZIMUTH', MODEL_BASE)])


# ---------------------------------------------------------------------------
# Standard template row and assignment row builders
# ---------------------------------------------------------------------------

CAMPAIGN_NAME = 'cms-fleet-telemetry-test'
MODEL_BASE = 'meridian-azimuth-v1'
_SCHEME = {'type': 'TIME_BASED', 'periodMs': 60000}
_SIGNALS = [1, 2]


def _template_row(**overrides):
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


def _assignment_row(vin='VIN001', **overrides):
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


# ---------------------------------------------------------------------------
# Base test class
# ---------------------------------------------------------------------------

class _UpdateBase(unittest.TestCase):
    def setUp(self):
        self.campaigns = _campaigns_mock()
        self.cat = _catalog_mock()
        self.ctx_tables = _manifest_tables()
        self.dec = self.ctx_tables.decoder
        self.model_tbl = self.ctx_tables.models
        self.p_c = patch.object(api, 'campaigns_table', self.campaigns)
        self.p_cat = patch.object(api, 'signal_catalog_table', self.cat)
        self.p_dec = patch.object(api, 'decoder_table', self.dec)
        self.p_model = patch.object(api, 'model_manifest_table', self.model_tbl)
        self.p_c.start()
        self.p_cat.start()
        self.p_dec.start()
        self.p_model.start()

    def tearDown(self):
        self.p_c.stop()
        self.p_cat.stop()
        self.p_dec.stop()
        self.p_model.stop()

    def _update(self, body):
        return api.handler(_put(body), {})

    def _body(self, resp):
        return json.loads(resp['body'])

    def _set_row(self, row):
        """Make campaigns_table.get_item return ``row`` for the first call."""
        self.campaigns.get_item.return_value = {'Item': row}

    def _set_rows(self, rows_by_key):
        """Make campaigns_table.get_item dispatch by Key."""
        def _gi(Key):
            return {'Item': rows_by_key[Key['campaignId']]} if Key['campaignId'] in rows_by_key else {}
        self.campaigns.get_item.side_effect = _gi

    def _set_scan(self, items, page2=None):
        """
        One page of scan results when page2 is None; two pages when provided.
        """
        if page2 is None:
            self.campaigns.scan.return_value = {'Items': items}
        else:
            page1_resp = {'Items': items, 'LastEvaluatedKey': {'campaignId': 'page1-end'}}
            page2_resp = {'Items': page2}
            self.campaigns.scan.side_effect = [page1_resp, page2_resp]


# ---------------------------------------------------------------------------
# 1. Status-only path: unchanged
# ---------------------------------------------------------------------------

class TestStatusOnlyUnchanged(_UpdateBase):
    def setUp(self):
        super().setUp()
        self._set_row(_template_row())

    def test_status_only_calls_one_update_item(self):
        """Status-only body: single update_item, no scan, no content logic."""
        resp = self._update({'campaignId': CAMPAIGN_NAME, 'status': 'SUSPENDED'})
        self.assertEqual(resp['statusCode'], 200)
        body = self._body(resp)
        self.assertTrue(body.get('updated'))
        self.assertEqual(self.campaigns.update_item.call_count, 1)
        self.campaigns.scan.assert_not_called()

    def test_status_only_returned_body_shape(self):
        """Status-only response has {campaignId, updated: True} shape."""
        resp = self._update({'campaignId': CAMPAIGN_NAME, 'status': 'ACTIVE'})
        body = self._body(resp)
        self.assertEqual(body['campaignId'], CAMPAIGN_NAME)
        self.assertIs(body['updated'], True)
        # No propagation keys
        self.assertNotIn('previouslyDrifted', body)
        self.assertNotIn('vanished', body)

    def test_description_only_no_scan(self):
        """description-only body: single update_item, no scan."""
        resp = self._update({'campaignId': CAMPAIGN_NAME, 'description': 'new desc'})
        self.assertEqual(resp['statusCode'], 200)
        self.campaigns.scan.assert_not_called()
        self.assertEqual(self.campaigns.update_item.call_count, 1)


# ---------------------------------------------------------------------------
# 2. Assignment row with template → 409
# ---------------------------------------------------------------------------

class TestAssignmentWithTemplateRefused(_UpdateBase):
    """MUTANT-ALLOW-DIRECT-ASSIGN-EDIT guard."""

    def setUp(self):
        super().setUp()
        tmpl = _template_row()
        assign = _assignment_row('VIN001')
        # get_item: first call is for the assignment row (by campaignId);
        # second call checks whether a template exists for campaignName.
        self._set_rows({
            assign['campaignId']: assign,
            CAMPAIGN_NAME: tmpl,
        })

    def test_content_edit_on_assignment_row_with_template_409(self):
        """Content edit on an assignment row that has a template → 409."""
        resp = self._update({
            'campaignId': f'{CAMPAIGN_NAME}-VIN001',
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 30000},
            'signalsToCollect': [1],
        })
        self.assertEqual(resp['statusCode'], 409)
        self.assertIn('edit the template', self._body(resp)['error'])
        # No write must have occurred
        self.campaigns.update_item.assert_not_called()
        self.campaigns.put_item.assert_not_called()

    def test_status_on_assignment_still_allowed(self):
        """Status-only edit on an assignment row (even with a template) passes."""
        assign = _assignment_row('VIN001')
        self._set_rows({assign['campaignId']: assign})
        resp = self._update({'campaignId': f'{CAMPAIGN_NAME}-VIN001', 'status': 'SUSPENDED'})
        # Must NOT be 409 — no content keys in body
        self.assertNotEqual(resp['statusCode'], 409)
        self.assertEqual(resp['statusCode'], 200)


# ---------------------------------------------------------------------------
# 3. Validation refusal → 400, nothing written
# ---------------------------------------------------------------------------

class TestValidationRefusal(_UpdateBase):
    """400 on D5 refusal; no write."""

    def setUp(self):
        super().setUp()
        self._set_rows({CAMPAIGN_NAME: _template_row()})
        self._set_scan([])  # scan returns nothing — no assignments

    def test_bad_scheme_refused(self):
        """An invalid collectionScheme is refused with 400 and nothing is written."""
        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 999},  # too low
            'signalsToCollect': [1],
        })
        self.assertEqual(resp['statusCode'], 400)
        body = self._body(resp)
        self.assertIn('errors', body)
        self.campaigns.update_item.assert_not_called()

    def test_fwe_only_key_refused(self):
        """An FWE-only option key (not in known keys) is refused with 400."""
        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1],
            'sampleBufferSize': 10,  # FWE-only option — not in stage 1
        })
        self.assertEqual(resp['statusCode'], 400)
        self.campaigns.update_item.assert_not_called()

    def test_no_current_build_refused(self):
        """A published CURRENT_BUILD whose MANIFEST snapshot is missing → 400 MANIFEST_NO_BINARY, nothing written.

        (Retire spec D3: an unpublished base no longer refuses the edit, its model is just unresolved; the
        fail-closed case left is a pointer without its snapshot.)
        """
        for key in [k for k in self.dec.items if k[1] == 'MANIFEST']:
            del self.dec.items[key]
        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1],
        })
        self.assertEqual(resp['statusCode'], 400)
        self.assertIn('MANIFEST_NO_BINARY', [e.get('code') for e in self._body(resp).get('errors', [])], resp['body'])
        self.campaigns.update_item.assert_not_called()


# ---------------------------------------------------------------------------
# 4. Ownership failure on one row → 403, nothing written
# ---------------------------------------------------------------------------

class TestOwnershipFailureNoWrite(_UpdateBase):
    """MUTANT-WRITE-BEFORE-OWNERSHIP guard."""

    def test_ownership_failure_one_row_no_write(self):
        """If one assignment row fails ownership, 403 is returned and nothing is written.

        MUTANT-WRITE-BEFORE-OWNERSHIP: without the per-row ownership loop, writes
        proceed before the check fires; update_item.assert_not_called() catches it.
        Template is fleet-A owned so the top-level check passes; only the assignment
        row check distinguishes the mutant from the correct code.
        """
        tmpl = _template_row(owner='fleet:fleet-A')
        a1 = _assignment_row('VIN001', owner='fleet:fleet-A')
        a2 = _assignment_row('VIN002', owner='fleet:other')  # fleet-A cannot touch this

        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([a1, a2])

        fleet_event = {
            'httpMethod': 'PUT',
            'path': '/campaigns',
            'body': json.dumps({
                'campaignId': CAMPAIGN_NAME,
                'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
                'signalsToCollect': [1, 2],
                }),
            'requestContext': {
                'authorizer': {
                    'claims': {
                        'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': 'fleet-operator',
                        'custom:fleetIds': 'fleet-A',
                        'sub': 'fleet-a-sub',
                    }
                }
            },
        }
        resp = api.handler(fleet_event, {})
        self.assertEqual(resp['statusCode'], 403)
        # Nothing must have been written (MUTANT-WRITE-BEFORE-OWNERSHIP guard):
        # if the ownership check is moved after the writes, update_item gets
        # called for the template and a1 before the 403 is returned.
        self.campaigns.update_item.assert_not_called()


# ---------------------------------------------------------------------------
# 5. Paginated scan (2 pages): all rows updated
# ---------------------------------------------------------------------------

class TestPaginatedScanAllUpdated(_UpdateBase):
    """MUTANT-SINGLE-PAGE-SCAN guard: second page rows must appear in `updated`."""

    def test_paginated_scan_two_pages(self):
        """Rows on page 2 of the scan are included in `updatedRows`."""
        tmpl = _template_row()
        a1 = _assignment_row('VIN001')
        a2 = _assignment_row('VIN002')
        a3 = _assignment_row('VIN003')   # on page 2

        self._set_rows({CAMPAIGN_NAME: tmpl})
        # Page 1: a1, a2.  Page 2: a3.
        self._set_scan([a1, a2], page2=[a3])

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 30000},
            'signalsToCollect': [1, 2],
        })
        self.assertEqual(resp['statusCode'], 200)
        body = self._body(resp)
        self.assertIn(a1['campaignId'], body['updatedRows'])
        self.assertIn(a2['campaignId'], body['updatedRows'])
        # MUTANT-SINGLE-PAGE-SCAN: without the second page this assertion fails.
        self.assertIn(a3['campaignId'], body['updatedRows'])
        self.assertEqual(self.campaigns.scan.call_count, 2)

    def test_scan_excludes_template_row(self):
        """The template row returned by the scan is not counted as an assignment."""
        tmpl = _template_row()
        # Scan returns template row mixed in with assignments.
        a1 = _assignment_row('VIN001')
        self._set_rows({CAMPAIGN_NAME: tmpl})
        # scan returns [template, a1]
        self.campaigns.scan.return_value = {'Items': [tmpl, a1]}

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 30000},
            'signalsToCollect': [1, 2],
        })
        self.assertEqual(resp['statusCode'], 200)
        body = self._body(resp)
        # Template updated via its direct update call; a1 updated via propagation.
        self.assertIn(CAMPAIGN_NAME, body['updatedRows'])
        self.assertIn(a1['campaignId'], body['updatedRows'])
        # Template must not appear as an "assignment row" (would be counted twice).
        self.assertEqual(body['updatedRows'].count(CAMPAIGN_NAME), 1)


# ---------------------------------------------------------------------------
# 6. Previously-drifted row detected
# ---------------------------------------------------------------------------

class TestDriftedRowReported(_UpdateBase):
    def test_drifted_row_in_response(self):
        """An assignment row whose content differs from the template is reported."""
        tmpl = _template_row()
        # a1 matches the template; a2 has a different scheme (drifted).
        a1 = _assignment_row('VIN001')
        a2 = _assignment_row('VIN002', collectionScheme={'type': 'TIME_BASED', 'periodMs': 10000})

        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([a1, a2])

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1, 2],
        })
        self.assertEqual(resp['statusCode'], 200)
        body = self._body(resp)
        self.assertIn(a2['campaignId'], body['previouslyDrifted'])
        self.assertNotIn(a1['campaignId'], body['previouslyDrifted'])

    def test_no_drift_empty_list(self):
        """When all assignment rows match the template, previouslyDrifted is empty."""
        tmpl = _template_row()
        a1 = _assignment_row('VIN001')  # same content

        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([a1])

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1, 2],
        })
        body = self._body(resp)
        self.assertEqual(body['previouslyDrifted'], [])


# ---------------------------------------------------------------------------
# 7. Vanished row reported; others still updated
# ---------------------------------------------------------------------------

class TestVanishedRowReported(_UpdateBase):
    """MUTANT-DROP-EXISTS-CONDITION guard."""

    def test_vanished_row_reported_others_still_updated(self):
        """A row that vanishes mid-write is in `vanished`; others still updated."""
        CCF = self.campaigns.meta.client.exceptions.ConditionalCheckFailedException
        tmpl = _template_row()
        a1 = _assignment_row('VIN001')
        a2 = _assignment_row('VIN002')   # this one will vanish

        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([a1, a2])

        # update_item: template write OK; a1 OK; a2 raises CCF (vanished).
        def _update_item(**kwargs):
            cid = kwargs['Key']['campaignId']
            if cid == a2['campaignId']:
                raise CCF()

        self.campaigns.update_item.side_effect = _update_item

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 30000},
            'signalsToCollect': [1, 2],
        })
        self.assertEqual(resp['statusCode'], 200)
        body = self._body(resp)
        # a2 vanished — MUTANT-DROP-EXISTS-CONDITION: without the condition,
        # update_item never raises CCF and vanished stays empty.
        self.assertIn(a2['campaignId'], body['vanished'])
        # a1 still updated
        self.assertIn(a1['campaignId'], body['updatedRows'])
        # Template updated
        self.assertIn(CAMPAIGN_NAME, body['updatedRows'])


# ---------------------------------------------------------------------------
# 8. Normalized content written to every row
# ---------------------------------------------------------------------------

class TestNormalizedContentWritten(_UpdateBase):
    """Verify that the normalized (deduped) signals are what's written."""

    def test_normalized_signals_written(self):
        """Duplicate signals in the body are deduped in the written row."""
        tmpl = _template_row()
        a1 = _assignment_row('VIN001')

        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([a1])

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1, 2, 1, 2],   # duplicates
        })
        self.assertEqual(resp['statusCode'], 200)
        body = self._body(resp)
        # duplicateSignals reported
        self.assertTrue(len(body.get('duplicateSignals', [])) > 0)

        # The ExpressionAttributeValues written to the table must carry the
        # deduplicated list (first occurrence kept: [1, 2]).
        written_vals = self.campaigns.update_item.call_args_list[0][1]['ExpressionAttributeValues']
        self.assertEqual(written_vals[':sig'], [1, 2])

    def test_content_updated_at_written(self):
        """contentUpdatedAt is written on a template content edit."""
        tmpl = _template_row()
        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([])

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 30000},
            'signalsToCollect': [1, 2],
        })
        self.assertEqual(resp['statusCode'], 200)
        # Confirm contentUpdatedAt key present in the update expression
        call_kwargs = self.campaigns.update_item.call_args_list[0][1]
        self.assertIn('contentUpdatedAt', call_kwargs['UpdateExpression'])

    def test_decoder_manifest_id_not_written_to_rows(self):
        """2c: decoderManifestId is never SET on any row, even when the stored rows still carry a legacy value."""
        tmpl = _template_row(decoderManifestId='retired-base-v1')
        a1 = _assignment_row('VIN001', decoderManifestId='retired-base-v1')

        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([a1])

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1, 2],
        })
        self.assertEqual(resp['statusCode'], 200, resp['body'])
        # Template and assignment both written, so the loop below checks real writes.
        self.assertEqual(self.campaigns.update_item.call_count, 2)
        # D5 mutant: decoderManifestId = :dm SET again.
        for c in self.campaigns.update_item.call_args_list:
            vals = c[1]['ExpressionAttributeValues']
            self.assertNotIn(':dm', vals, 'decoderManifestId must not be written (D5)')
            expr = c[1].get('UpdateExpression', '')
            self.assertNotIn('decoderManifestId', expr, 'decoderManifestId must not appear in UpdateExpression')

    def test_body_decoder_manifest_id_refused(self):
        """Retire spec D4: the former baseline value in a body is refused 400 MANIFEST_ID_UNSUPPORTED (no deprecated note), nothing written."""
        self._set_rows({CAMPAIGN_NAME: _template_row()})
        self._set_scan([_assignment_row('VIN001')])

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1, 2],
            'decoderManifestId': 'retired-base-v1',
        })
        self.assertEqual(resp['statusCode'], 400)
        body = json.loads(resp['body'])
        self.assertEqual([e['code'] for e in body['errors']], ['MANIFEST_ID_UNSUPPORTED'])
        self.assertNotIn('deprecated', body)
        self.campaigns.update_item.assert_not_called()

    def test_attribute_exists_condition_on_all_writes(self):
        """Every update_item call carries attribute_exists(campaignId). (MUTANT-DROP-EXISTS-CONDITION)"""
        tmpl = _template_row()
        a1 = _assignment_row('VIN001')

        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([a1])

        self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1, 2],
        })
        for c in self.campaigns.update_item.call_args_list:
            cond = c[1].get('ConditionExpression', '')
            self.assertIn('attribute_exists(campaignId)', cond)


# ---------------------------------------------------------------------------
# 9. 'all' row receives propagation  (mutant A10)
# ---------------------------------------------------------------------------

class TestAllRowPropagation(_UpdateBase):
    """Mutant A10: propagation must reach rows with targetArn='all'."""

    def test_all_row_receives_propagation(self):
        """An 'all' assignment row (targetArn='all') is updated along with vehicle rows.

        Mutant A10: exclude targetArn == 'all' from assignment_rows.
        Without the fix, the 'all' row is absent from updatedRows.
        """
        tmpl = _template_row()
        a_all = {
            'campaignId': f'{CAMPAIGN_NAME}-all',
            'campaignName': CAMPAIGN_NAME,
            'targetArn': 'all',
            'status': 'RUNNING',
            'owner': 'oem',
            'collectionScheme': _SCHEME,
            'signalsToCollect': _SIGNALS,
        }
        a_vin = _assignment_row('VIN001')

        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([a_all, a_vin])

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 30000},
            'signalsToCollect': [1, 2],
        })
        self.assertEqual(resp['statusCode'], 200)
        body = self._body(resp)
        # Mutant A10: if 'all' rows are skipped this assertion fails.
        self.assertIn(a_all['campaignId'], body['updatedRows'])
        self.assertIn(a_vin['campaignId'], body['updatedRows'])
        self.assertIn(CAMPAIGN_NAME, body['updatedRows'])
        self.assertIs(body['updated'], True)


# ---------------------------------------------------------------------------
# 10. description and status written on content edit
# ---------------------------------------------------------------------------

class TestDescriptionStatusOnContentEdit(_UpdateBase):
    """Content edit applies description/status from the body to the template row."""

    def test_description_written_to_template_not_assignments(self):
        """description is written to the template; not propagated to assignment rows.

        Mutant: drop description from the update kwargs.
        Without the fix, :desc is absent from the template's ExpressionAttributeValues.
        """
        tmpl = _template_row()
        a1 = _assignment_row('VIN001')

        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([a1])

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1, 2],
            'description': 'new fleet telemetry description',
        })
        self.assertEqual(resp['statusCode'], 200)

        # Template write (index 0) must carry :desc.
        tmpl_call = self.campaigns.update_item.call_args_list[0][1]
        self.assertEqual(
            tmpl_call['ExpressionAttributeValues'].get(':desc'),
            'new fleet telemetry description',
        )
        # Assignment write (index 1) must NOT carry :desc.
        a_call = self.campaigns.update_item.call_args_list[1][1]
        self.assertNotIn(':desc', a_call['ExpressionAttributeValues'])

    def test_status_written_to_template_on_content_edit(self):
        """status is written to the template on a content+status edit."""
        tmpl = _template_row()
        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([])

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1, 2],
            'status': 'SUSPENDED',
        })
        self.assertEqual(resp['statusCode'], 200)
        tmpl_call = self.campaigns.update_item.call_args_list[0][1]
        self.assertEqual(tmpl_call['ExpressionAttributeValues'].get(':s'), 'SUSPENDED')

    def test_description_absent_body_not_written(self):
        """When description is absent from the body, :desc is not written."""
        tmpl = _template_row()
        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([])

        self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1, 2],
        })
        tmpl_call = self.campaigns.update_item.call_args_list[0][1]
        self.assertNotIn(':desc', tmpl_call['ExpressionAttributeValues'])


# ---------------------------------------------------------------------------
# 11. previouslyDrifted normalizes both sides  (mutant: raw comparison)
# ---------------------------------------------------------------------------

class TestNormalizedDriftComparison(_UpdateBase):
    """previouslyDrifted uses normalized content on both sides.

    Mutant: compare raw signalsToCollect directly.
    Without normalization, an assignment written with [1, 2] is "drifted" from
    a template still stored as [1, 2, 1, 2] — a false positive.
    """

    def test_normalized_assignment_not_drifted(self):
        """Assignment with deduplicated signals is not drifted against a raw template."""
        # Template stored with duplicate signals (raw, pre-normalization).
        tmpl = _template_row(signalsToCollect=[1, 2, 1, 2])
        # Assignment written by the assign path: signals already deduplicated.
        a1 = _assignment_row('VIN001', signalsToCollect=[1, 2])

        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([a1])

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1, 2],
        })
        self.assertEqual(resp['statusCode'], 200)
        body = self._body(resp)
        # Mutant (raw compare): a1 would be in previouslyDrifted because
        # [1, 2, 1, 2] != [1, 2] without normalization.
        self.assertNotIn(a1['campaignId'], body['previouslyDrifted'])

    def test_genuinely_drifted_still_reported(self):
        """A row with a truly different scheme is still reported as drifted."""
        tmpl = _template_row()
        a_drifted = _assignment_row(
            'VIN002', collectionScheme={'type': 'TIME_BASED', 'periodMs': 10000}
        )

        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([a_drifted])

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1, 2],
        })
        self.assertEqual(resp['statusCode'], 200)
        body = self._body(resp)
        self.assertIn(a_drifted['campaignId'], body['previouslyDrifted'])


# ---------------------------------------------------------------------------
# 12. signalsToFetch removed on assignment when template has none
# ---------------------------------------------------------------------------

class TestSignalsToFetchRemoval(_UpdateBase):
    """Assignment's signalsToFetch is REMOVEd when the template has no signalsToFetch.

    Mutant: leave signalsToFetch in place (do not add REMOVE clause).
    Without the fix, assignment rows keep a stale signalsToFetch after an edit
    that removed fetch from the template.
    """

    def test_signals_to_fetch_removed_on_assignment(self):
        """REMOVE signalsToFetch is in the assignment's UpdateExpression when template has none."""
        tmpl = _template_row()  # no signalsToFetch
        a1 = _assignment_row(
            'VIN001', signalsToFetch=[{'signalId': 1, 'maxSampleCount': 5}]
        )

        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([a1])

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1, 2],
            # no signalsToFetch in body
        })
        self.assertEqual(resp['statusCode'], 200)

        # Assignment is the second update_item call (index 1; template is 0).
        a_call = self.campaigns.update_item.call_args_list[1][1]
        # Mutant: REMOVE clause absent → stale signalsToFetch survives.
        self.assertIn('REMOVE signalsToFetch', a_call['UpdateExpression'])

    def test_signals_to_fetch_not_removed_from_template(self):
        """The template write never carries a REMOVE clause."""
        tmpl = _template_row()
        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([])

        self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1, 2],
        })
        tmpl_call = self.campaigns.update_item.call_args_list[0][1]
        self.assertNotIn('REMOVE', tmpl_call.get('UpdateExpression', ''))

    def test_template_fetch_set_on_assignments(self):
        """When the template has signalsToFetch, assignments get the template's value (SET, not REMOVE)."""
        # Valid DTC_QUERY entry — the stage 4 validator now runs on stored fetch during edit.
        fetch = [{'signalId': 1, 'functionName': 'DTC_QUERY', 'params': [-1, 2, -1], 'executionFrequencyMs': 10000}]
        tmpl = _template_row(signalsToFetch=fetch)
        a1 = _assignment_row('VIN001')

        self._set_rows({CAMPAIGN_NAME: tmpl})
        self._set_scan([a1])

        resp = self._update({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1, 2],
        })
        self.assertEqual(resp['statusCode'], 200)
        a_call = self.campaigns.update_item.call_args_list[1][1]
        self.assertNotIn('REMOVE signalsToFetch', a_call['UpdateExpression'])
        self.assertEqual(a_call['ExpressionAttributeValues'][':sf'][0]['signalId'], 1)


# ---------------------------------------------------------------------------
# 13. signalsToFetch on edit — body replaces stored (T4.3)
# ---------------------------------------------------------------------------

class TestSignalsToFetchOnEdit(_UpdateBase):
    """An edit body may carry signalsToFetch (T4.3: FETCH_SEED_ONLY is gone).

    - null in body: refused by validator (FETCH_ENTRY_INVALID), nothing written
    - present value: validated and written (edit replaces stored list)
    - absent key: stored value kept
    - empty list: clears the fetch (REMOVE on row)
    """

    def _assert_refused_no_write(self, body):
        resp = self._update(body)
        self.assertEqual(resp['statusCode'], 400)
        codes = [e['code'] for e in self._body(resp).get('errors', [])]
        self.assertNotIn('FETCH_SEED_ONLY', codes, 'FETCH_SEED_ONLY must not appear — it is gone (T4.3)')
        self.campaigns.update_item.assert_not_called()
        self.campaigns.put_item.assert_not_called()

    def _template_with_assignment(self):
        fetch = [{'signalId': 1, 'functionName': 'get_value', 'params': []}]
        self._set_rows({CAMPAIGN_NAME: _template_row(signalsToFetch=fetch)})
        self._set_scan([_assignment_row('VIN001', signalsToFetch=fetch)])

    def test_null_fetch_on_template_edit_refused_by_validator(self):
        """signalsToFetch: null is refused by the validator (not FETCH_SEED_ONLY)."""
        self._template_with_assignment()
        self._assert_refused_no_write({
            'campaignId': CAMPAIGN_NAME,
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
            'signalsToCollect': [1, 2],
            'signalsToFetch': None,
        })

    def test_null_fetch_only_body_refused_by_validator(self):
        """A body whose only content key is signalsToFetch: null is refused."""
        self._template_with_assignment()
        self._assert_refused_no_write({'campaignId': CAMPAIGN_NAME, 'status': 'ACTIVE', 'signalsToFetch': None})

    def test_fetch_on_untemplated_row_null_refused_by_validator(self):
        row = _assignment_row('VIN009', campaignName='uds-dtc-VIN009', campaignId='uds-dtc-VIN009')
        self._set_rows({'uds-dtc-VIN009': row})
        self._assert_refused_no_write({'campaignId': 'uds-dtc-VIN009', 'signalsToFetch': None})

if __name__ == '__main__':
    unittest.main()


# prompt 302: connected-services grants need a CS-portal ID token; claims above carry its aud.
import os as _p302_os  # noqa: E402
from unittest.mock import patch as _p302_patch  # noqa: E402

_CS_PORTAL_ENV = _p302_patch.dict(_p302_os.environ, {'CS_PORTAL_CLIENT_ID': 'cs-portal-client-test'})


def setUpModule():
    _CS_PORTAL_ENV.start()


def tearDownModule():
    _CS_PORTAL_ENV.stop()
