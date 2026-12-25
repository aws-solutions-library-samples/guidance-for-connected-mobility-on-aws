# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Campaign start/expiry through the data-processing API (spec 2026-12-23-campaign-schedule D1, D2, D4).

Reuses the harnesses of the create, assign and edit-propagation suites. Mutants each test is meant to catch are
named in its docstring.
"""
from __future__ import annotations

import json
import os
import sys
import time
import unittest
from decimal import Decimal
from unittest.mock import patch

TESTS_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if TESTS_ROOT not in sys.path:
    sys.path.insert(0, TESTS_ROOT)

from tests import test_campaign_assign_2c as a2c  # noqa: E402
from tests import test_campaign_create_2c as c2c  # noqa: E402
from tests import test_campaign_edit_propagation as ep  # noqa: E402

api = c2c.api

_ENV = patch.dict(os.environ, {'CS_PORTAL_CLIENT_ID': 'cs-portal-client-test'})


def setUpModule():
    _ENV.start()


def tearDownModule():
    _ENV.stop()


NOW = int(time.time())
START = NOW + 120
EXPIRY = NOW + 3600


def _codes(body):
    return [e.get('code') for e in body.get('errors', [])]


# ── create / validate ────────────────────────────────────────────────────────

class TestCreateSchedule(c2c._Base2c):
    def _body_with(self, **sched):
        return {'campaignName': c2c.CAMPAIGN_NAME,
                'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 60000},
                'signalsToCollect': [1], **sched}

    def test_create_stores_both_as_epoch_seconds(self):
        """Mutant: drop item.update(item_fields) → the row has no times."""
        resp = self._create(self._body_with(startTime=START, expiryTime=EXPIRY))
        self.assertEqual(resp['statusCode'], 201, resp['body'])
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertEqual((item['startTime'], item['expiryTime']), (START, EXPIRY))
        self.assertEqual(self._body(resp)['scheduleState'], 'SCHEDULED')

    def test_create_accepts_iso_strings(self):
        iso_start = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(START))
        resp = self._create(self._body_with(startTime=iso_start))
        self.assertEqual(resp['statusCode'], 201, resp['body'])
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertEqual(item['startTime'], START)
        self.assertNotIn('expiryTime', item)

    def test_create_without_schedule_writes_no_attributes(self):
        """An unscheduled template is unchanged (no default values written)."""
        resp = self._create(self._body_with())
        self.assertEqual(resp['statusCode'], 201, resp['body'])
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertNotIn('startTime', item)
        self.assertNotIn('expiryTime', item)
        self.assertEqual(self._body(resp)['scheduleState'], 'RUNNING')

    def test_create_refuses_past_expiry_nothing_written(self):
        """Mutant: skip the past-expiry rule → 201."""
        resp = self._create(self._body_with(expiryTime=NOW - 60))
        self.assertEqual(resp['statusCode'], 400, resp['body'])
        self.assertIn('SCHEDULE_EXPIRY_PAST', _codes(self._body(resp)))
        self.campaigns.put_item.assert_not_called()

    def test_create_refuses_expiry_before_start(self):
        resp = self._create(self._body_with(startTime=EXPIRY, expiryTime=START))
        self.assertEqual(resp['statusCode'], 400, resp['body'])
        self.assertIn('SCHEDULE_EXPIRY_BEFORE_START', _codes(self._body(resp)))
        self.campaigns.put_item.assert_not_called()

    def test_create_refuses_bad_time(self):
        resp = self._create(self._body_with(startTime='next tuesday'))
        self.assertEqual(resp['statusCode'], 400, resp['body'])
        self.assertIn('SCHEDULE_TIME_INVALID', _codes(self._body(resp)))
        self.campaigns.put_item.assert_not_called()

    def test_schedule_keys_are_not_refused_as_unknown_options(self):
        """Mutant: drop the keys from _KNOWN_BODY_KEYS → FWE_OPTION_UNSUPPORTED."""
        resp = self._create(self._body_with(startTime=START))
        self.assertNotIn('FWE_OPTION_UNSUPPORTED', _codes(self._body(resp)))

    def test_validate_reports_schedule_refusal(self):
        resp = self._validate(self._body_with(expiryTime=NOW - 60))
        self.assertEqual(resp['statusCode'], 200, resp['body'])
        b = self._body(resp)
        self.assertFalse(b['ok'])
        self.assertIn('SCHEDULE_EXPIRY_PAST', _codes(b))

    def test_validate_ok_with_good_schedule(self):
        resp = self._validate(self._body_with(startTime=START, expiryTime=EXPIRY))
        self.assertTrue(self._body(resp)['ok'], resp['body'])


# ── assign ───────────────────────────────────────────────────────────────────

class TestAssignCopiesSchedule(a2c._Base2cAssign):
    def test_assign_copies_template_times_to_the_car_row(self):
        """Mutant: drop copy_fields in assign_campaign → the car row runs forever."""
        self._set_template(a2c._basic_template(startTime=Decimal(START), expiryTime=Decimal(EXPIRY)))
        resp = self._assign({'campaignName': a2c.CAMPAIGN_NAME, 'vehicles': ['VIN-A']})
        self.assertEqual(resp['statusCode'], 200, resp['body'])
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertEqual((item['startTime'], item['expiryTime']), (Decimal(START), Decimal(EXPIRY)))

    def test_assign_expired_template_refused_nothing_written(self):
        """Review c1 S2. Mutant: drop the EXPIRED check in assign_campaign -> rows that never run are written."""
        self._set_template(a2c._basic_template(expiryTime=Decimal(NOW - 60)))
        resp = self._assign({'campaignName': a2c.CAMPAIGN_NAME, 'vehicles': ['VIN-A']})
        self.assertEqual(resp['statusCode'], 400, resp['body'])
        self.assertIn('SCHEDULE_EXPIRY_PAST', _codes(self._body(resp)))
        self.campaigns.put_item.assert_not_called()

    def test_assign_invalid_schedule_template_refused(self):
        """Review c2 S2: a stored string time would be copied to every row and refused by the sync."""
        self._set_template(a2c._basic_template(expiryTime='2099-01-01T00:00:00Z'))
        resp = self._assign({'campaignName': a2c.CAMPAIGN_NAME, 'vehicles': ['VIN-A']})
        self.assertEqual(resp['statusCode'], 400, resp['body'])
        self.assertIn('SCHEDULE_TIME_INVALID', _codes(self._body(resp)))
        self.campaigns.put_item.assert_not_called()

    def test_assign_at_exact_expiry_refused(self):
        """Boundary: now == expiry is EXPIRED."""
        with patch('campaign_schedule.time.time', return_value=float(NOW)):
            self._set_template(a2c._basic_template(expiryTime=Decimal(NOW)))
            resp = self._assign({'campaignName': a2c.CAMPAIGN_NAME, 'vehicles': ['VIN-A']})
        self.assertEqual(resp['statusCode'], 400, resp['body'])

    def test_assign_scheduled_future_template_allowed(self):
        self._set_template(a2c._basic_template(startTime=Decimal(NOW + 600)))
        resp = self._assign({'campaignName': a2c.CAMPAIGN_NAME, 'vehicles': ['VIN-A']})
        self.assertEqual(resp['statusCode'], 200, resp['body'])

    def test_assign_unscheduled_template_writes_no_times(self):
        self._set_template(a2c._basic_template())
        self._assign({'campaignName': a2c.CAMPAIGN_NAME, 'vehicles': ['VIN-A']})
        item = self.campaigns.put_item.call_args.kwargs['Item']
        self.assertNotIn('startTime', item)
        self.assertNotIn('expiryTime', item)


# ── update ───────────────────────────────────────────────────────────────────

def _update_calls(campaigns):
    return [c.kwargs for c in campaigns.update_item.call_args_list]


def _sets(kw, key):
    """The value an update_item SETs for attribute *key*, or a sentinel when it doesn't."""
    names = {v: k for k, v in kw.get('ExpressionAttributeNames', {}).items()}
    expr = kw['UpdateExpression']
    set_part = expr.split(' REMOVE ')[0]
    ph = names.get(key)
    if ph and f'{ph} = :' in set_part:
        val_ph = set_part.split(f'{ph} = ')[1].split(',')[0].strip()
        return kw['ExpressionAttributeValues'][val_ph]
    return 'NOT-SET'


def _removes(kw, key):
    names = {v: k for k, v in kw.get('ExpressionAttributeNames', {}).items()}
    expr = kw['UpdateExpression']
    if ' REMOVE ' not in expr:
        return False
    return names.get(key, key) in [a.strip() for a in expr.split(' REMOVE ')[1].split(',')]


class TestTemplateEditPropagatesSchedule(ep._UpdateBase):
    def setUp(self):
        super().setUp()
        self.tmpl = ep._template_row()
        self.asg = ep._assignment_row('VIN001')
        self._set_rows({ep.CAMPAIGN_NAME: self.tmpl})
        self._set_scan([self.tmpl, self.asg])

    def test_setting_times_on_template_writes_template_and_assignments(self):
        """Mutant: skip the schedule SET in _content_update_kwargs → assignments keep running forever."""
        resp = self._update({'campaignId': ep.CAMPAIGN_NAME, 'startTime': START, 'expiryTime': EXPIRY})
        self.assertEqual(resp['statusCode'], 200, resp['body'])
        calls = _update_calls(self.campaigns)
        self.assertEqual([c['Key']['campaignId'] for c in calls], [ep.CAMPAIGN_NAME, self.asg['campaignId']])
        for kw in calls:
            self.assertEqual(_sets(kw, 'startTime'), START)
            self.assertEqual(_sets(kw, 'expiryTime'), EXPIRY)
        self.assertEqual(self._body(resp)['scheduleState'], 'SCHEDULED')

    def test_clearing_expiry_removes_it_everywhere(self):
        self.tmpl['expiryTime'] = Decimal(EXPIRY)
        self.asg['expiryTime'] = Decimal(EXPIRY)
        resp = self._update({'campaignId': ep.CAMPAIGN_NAME, 'expiryTime': None})
        self.assertEqual(resp['statusCode'], 200, resp['body'])
        for kw in _update_calls(self.campaigns):
            self.assertTrue(_removes(kw, 'expiryTime'), kw['UpdateExpression'])

    def test_unscheduled_edit_expression_has_no_schedule_terms(self):
        """An edit that doesn't touch the schedule writes the same expression as before the feature."""
        resp = self._update({'campaignId': ep.CAMPAIGN_NAME,
                             'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 30000}})
        self.assertEqual(resp['statusCode'], 200, resp['body'])
        for kw in _update_calls(self.campaigns):
            self.assertNotIn('#st', kw['UpdateExpression'])
            self.assertNotIn('#et', kw['UpdateExpression'])

    def test_stored_schedule_survives_unrelated_edit(self):
        """Mutant: resolve(body, None) on update → the stored times are dropped on the next content edit."""
        self.tmpl['startTime'] = Decimal(START)
        resp = self._update({'campaignId': ep.CAMPAIGN_NAME,
                             'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 30000}})
        self.assertEqual(resp['statusCode'], 200, resp['body'])
        for kw in _update_calls(self.campaigns):
            self.assertEqual(_sets(kw, 'startTime'), START)

    def test_drifted_assignment_schedule_is_reported_and_removed(self):
        self.asg['expiryTime'] = Decimal(EXPIRY)
        resp = self._update({'campaignId': ep.CAMPAIGN_NAME,
                             'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 30000}})
        self.assertEqual(resp['statusCode'], 200, resp['body'])
        self.assertIn(self.asg['campaignId'], self._body(resp)['previouslyDrifted'])
        asg_kw = _update_calls(self.campaigns)[1]
        self.assertTrue(_removes(asg_kw, 'expiryTime'), asg_kw['UpdateExpression'])

    def test_update_refuses_past_expiry_nothing_written(self):
        resp = self._update({'campaignId': ep.CAMPAIGN_NAME, 'expiryTime': NOW - 5})
        self.assertEqual(resp['statusCode'], 400, resp['body'])
        self.assertIn('SCHEDULE_EXPIRY_PAST', _codes(self._body(resp)))
        self.campaigns.update_item.assert_not_called()

    def test_update_start_after_stored_expiry_refused(self):
        self.tmpl['expiryTime'] = Decimal(EXPIRY)
        resp = self._update({'campaignId': ep.CAMPAIGN_NAME, 'startTime': EXPIRY + 60})
        self.assertEqual(resp['statusCode'], 400, resp['body'])
        self.assertIn('SCHEDULE_EXPIRY_BEFORE_START', _codes(self._body(resp)))
        self.campaigns.update_item.assert_not_called()


class TestAssignmentRowScheduleEdit(ep._UpdateBase):
    def test_schedule_edit_on_templated_assignment_is_409(self):
        """The schedule is content: an assignment row with a template follows its template."""
        asg = ep._assignment_row('VIN001')
        self._set_rows({asg['campaignId']: asg, ep.CAMPAIGN_NAME: ep._template_row()})
        resp = self._update({'campaignId': asg['campaignId'], 'expiryTime': EXPIRY})
        self.assertEqual(resp['statusCode'], 409, resp['body'])
        self.campaigns.update_item.assert_not_called()

    def test_schedule_edit_on_templateless_row_writes_that_row(self):
        asg = ep._assignment_row('VIN001')
        self._set_rows({asg['campaignId']: asg})
        resp = self._update({'campaignId': asg['campaignId'], 'expiryTime': EXPIRY})
        self.assertEqual(resp['statusCode'], 200, resp['body'])
        (kw,) = _update_calls(self.campaigns)
        self.assertEqual(_sets(kw, 'expiryTime'), EXPIRY)


# ── reads ────────────────────────────────────────────────────────────────────

class TestGetCampaignsScheduleState(unittest.TestCase):
    def test_list_adds_schedule_state_per_row(self):
        """Mutant: drop with_state in get_campaigns → no scheduleState."""
        rows = [
            {'campaignId': 'a', 'campaignName': 'a', 'targetArn': 'template', 'status': 'ACTIVE'},
            {'campaignId': 'b', 'campaignName': 'b', 'targetArn': 'template', 'status': 'ACTIVE',
             'startTime': Decimal(NOW + 600)},
            {'campaignId': 'c', 'campaignName': 'c', 'targetArn': 'template', 'status': 'ACTIVE',
             'expiryTime': Decimal(NOW - 600)},
        ]
        campaigns = ep._campaigns_mock()
        campaigns.scan.return_value = {'Items': rows}
        event = ep._cs_event('GET', '/campaigns')
        event['queryStringParameters'] = {}
        with patch.object(api, 'campaigns_table', campaigns), patch.object(api, '_status_table', lambda: None):
            resp = api.handler(event, {})
        self.assertEqual(resp['statusCode'], 200, resp['body'])
        states = {c['campaignId']: c['scheduleState'] for c in json.loads(resp['body'])['campaigns']}
        self.assertEqual(states, {'a': 'RUNNING', 'b': 'SCHEDULED', 'c': 'EXPIRED'})


if __name__ == '__main__':
    unittest.main()
