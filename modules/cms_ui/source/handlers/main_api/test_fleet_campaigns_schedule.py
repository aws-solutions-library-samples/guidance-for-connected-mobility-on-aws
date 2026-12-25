"""Campaign start/expiry copied onto the rows main_api writes (spec 2026-12-23-campaign-schedule D2).

- POST /api/v1/fleet-campaigns/assign: the fleet row and every car row carry the template's times.
- Vehicle create with campaignTemplateRef: behavioural tests in ``test_create_vehicle.py``
  (``InlineAssignPinRuleTest.test_p480_*``).
- The key tuple matches data-processing's campaign_schedule.SCHEDULE_KEYS.

Mutants: drop ``fleet_record.update(_sched_fields)`` / ``vehicle_record.update(_sched_fields)`` → the fan-out
tests fail.
"""
from __future__ import annotations

import ast
import pathlib
import sys
import unittest
from decimal import Decimal

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import test_fleet_campaigns_owner as owner_suite  # noqa: E402  (sets env, provides the assign harness)

_INDEX = pathlib.Path(__file__).resolve().parent / 'index.py'
_SCHEDULE = (pathlib.Path(__file__).resolve().parents[5]
             / 'services' / 'data_processing' / 'lambda' / 'campaign_schedule.py')


class FleetAssignCopiesSchedule(owner_suite.FleetCampaignOwnerTests):
    # Only the tests below run here; the inherited owner tests already run in their own module.
    def _items(self, camp_table):
        return [c.kwargs['Item'] for c in camp_table.put_item.call_args_list]

    def test_fleet_and_car_rows_carry_template_times(self):
        tmpl = {'campaignName': owner_suite.CAMPAIGN_NAME, 'targetArn': 'template', 'status': 'ACTIVE',
                'startTime': Decimal(1_900_000_000), 'expiryTime': Decimal(1_900_003_600)}
        resp, camp_table = self._run_assign(template_row=tmpl)
        self.assertEqual(resp['statusCode'], 200, resp.get('body'))
        items = self._items(camp_table)
        self.assertEqual(len(items), 2)
        for item in items:
            self.assertEqual(item.get('startTime'), Decimal(1_900_000_000), item)
            self.assertEqual(item.get('expiryTime'), Decimal(1_900_003_600), item)

    def test_expired_template_refused_nothing_written(self):
        """Review c1 S2. Mutant: drop the expiry check -> 200 and rows that never run."""
        tmpl = {'campaignName': owner_suite.CAMPAIGN_NAME, 'targetArn': 'template', 'status': 'ACTIVE',
                'expiryTime': Decimal(1_000_000_000)}
        resp, camp_table = self._run_assign(template_row=tmpl)
        self.assertEqual(resp['statusCode'], 400, resp.get('body'))
        self.assertIn('SCHEDULE_EXPIRY_PAST', resp['body'])
        camp_table.put_item.assert_not_called()

    def test_exact_expiry_is_expired(self):
        """Boundary (review c2 S3): now == expiryTime is EXPIRED."""
        from unittest.mock import patch
        tmpl = {'campaignName': owner_suite.CAMPAIGN_NAME, 'targetArn': 'template', 'status': 'ACTIVE',
                'expiryTime': Decimal(1_900_000_000)}
        with patch('time.time', return_value=1_900_000_000.0):
            resp, camp_table = self._run_assign(template_row=tmpl)
        self.assertEqual(resp['statusCode'], 400, resp.get('body'))
        camp_table.put_item.assert_not_called()

    def test_invalid_schedule_template_refused(self):
        tmpl = {'campaignName': owner_suite.CAMPAIGN_NAME, 'targetArn': 'template', 'status': 'ACTIVE',
                'expiryTime': '2099-01-01T00:00:00Z'}
        resp, camp_table = self._run_assign(template_row=tmpl)
        self.assertEqual(resp['statusCode'], 400, resp.get('body'))
        self.assertIn('SCHEDULE_TIME_INVALID', resp['body'])
        camp_table.put_item.assert_not_called()

    def test_unscheduled_template_writes_no_times(self):
        tmpl = {'campaignName': owner_suite.CAMPAIGN_NAME, 'targetArn': 'template', 'status': 'ACTIVE'}
        resp, camp_table = self._run_assign(template_row=tmpl)
        self.assertEqual(resp['statusCode'], 200, resp.get('body'))
        for item in self._items(camp_table):
            self.assertNotIn('startTime', item)
            self.assertNotIn('expiryTime', item)


# Don't re-run the owner suite's tests under this module.
for _name in [n for n in dir(owner_suite.FleetCampaignOwnerTests) if n.startswith('test_')]:
    setattr(FleetAssignCopiesSchedule, _name, None)


class StaticCopies(unittest.TestCase):
    def test_key_tuple_matches_data_processing(self):
        tree = ast.parse(_INDEX.read_text())
        main_keys = next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
                         and any(getattr(t, 'id', '') == '_CAMPAIGN_SCHEDULE_KEYS' for t in n.targets))
        dp = ast.parse(_SCHEDULE.read_text())
        consts = {t.id: n.value for n in dp.body if isinstance(n, (ast.Assign, ast.AnnAssign))
                  for t in ([n.target] if isinstance(n, ast.AnnAssign) else n.targets) if isinstance(t, ast.Name)}
        dp_keys = tuple(ast.literal_eval(consts[e.id]) for e in consts['SCHEDULE_KEYS'].elts)
        self.assertEqual(main_keys, dp_keys)


if __name__ == '__main__':
    unittest.main()
