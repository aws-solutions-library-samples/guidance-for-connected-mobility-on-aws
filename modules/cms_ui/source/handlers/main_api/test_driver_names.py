"""driver_names: display names on fleet-wide safety events (Safety alerts screen)."""
import os
import re
import unittest

import driver_names

TABLE = 'cms-staging-storage-drivers'
ROWS = {
    'DRV-0004': {'driverId': 'DRV-0004', 'firstName': 'Aaron', 'lastName': 'Johnson'},
    'DRV-MRDN-0015': {'driverId': 'DRV-MRDN-0015', 'firstName': 'Marcus', 'lastName': 'Reyes'},
    'DRV-BLANK': {'driverId': 'DRV-BLANK', 'firstName': ' ', 'lastName': ''},
}


class FakeDdb:
    def __init__(self, unprocessed_first=0, fail=False):
        self.calls = []
        self.unprocessed_first = unprocessed_first
        self.fail = fail

    def batch_get_item(self, RequestItems):
        if self.fail:
            raise RuntimeError('AccessDenied')
        req = RequestItems[TABLE]
        assert req['ProjectionExpression'] == 'driverId, firstName, lastName'
        keys = [k['driverId'] for k in req['Keys']]
        assert len(keys) <= 100
        self.calls.append(keys)
        held = keys[:self.unprocessed_first]
        self.unprocessed_first = 0
        served = [ROWS[k] for k in keys if k in ROWS and k not in held]
        out = {'Responses': {TABLE: served}}
        if held:
            out['UnprocessedKeys'] = {TABLE: {'Keys': [{'driverId': k} for k in held],
                                               'ProjectionExpression': req['ProjectionExpression']}}
        return out


class TestDriverNames(unittest.TestCase):
    def test_attaches_names_and_leaves_unresolved_rows_alone(self):
        rows = [{'driverId': 'DRV-0004'}, {'driverId': 'DRV-0004'},
                {'driverId': 'DRV-MRDN-0015'}, {'driverId': 'DRV-GONE'}, {}]
        ddb = FakeDdb()
        driver_names.attach_driver_names(ddb, TABLE, rows)
        self.assertEqual([r.get('driverName') for r in rows],
                         ['Aaron Johnson', 'Aaron Johnson', 'Marcus Reyes', None, None])
        self.assertEqual(len(ddb.calls), 1, 'one batch for the distinct IDs')
        self.assertEqual(sorted(ddb.calls[0]), ['DRV-0004', 'DRV-GONE', 'DRV-MRDN-0015'])

    def test_blank_name_is_not_attached(self):
        rows = [{'driverId': 'DRV-BLANK'}]
        driver_names.attach_driver_names(FakeDdb(), TABLE, rows)
        self.assertNotIn('driverName', rows[0])

    def test_retries_unprocessed_keys(self):
        rows = [{'driverId': 'DRV-0004'}, {'driverId': 'DRV-MRDN-0015'}]
        ddb = FakeDdb(unprocessed_first=1)
        driver_names.attach_driver_names(ddb, TABLE, rows)
        self.assertEqual(len(ddb.calls), 2)
        self.assertTrue(all(r.get('driverName') for r in rows))

    def test_chunks_at_100(self):
        rows = [{'driverId': f'DRV-X{i}'} for i in range(250)]
        ddb = FakeDdb()
        driver_names.attach_driver_names(ddb, TABLE, rows)
        self.assertEqual([len(c) for c in ddb.calls], [100, 100, 50])

    def test_failure_returns_rows_unchanged(self):
        rows = [{'driverId': 'DRV-0004'}]
        self.assertIs(driver_names.attach_driver_names(FakeDdb(fail=True), TABLE, rows), rows)
        self.assertNotIn('driverName', rows[0])

    def test_no_ids_makes_no_call(self):
        ddb = FakeDdb()
        driver_names.attach_driver_names(ddb, TABLE, [{}, {'driverId': ''}])
        self.assertEqual(ddb.calls, [])

    def test_fleet_wide_route_attaches_names(self):
        # The fleet-wide /api/v1/safety-events handler must call the helper on the
        # page it returns. Source pin: the handler lives inside index.handler.
        src = open(os.path.join(os.path.dirname(__file__), 'index.py'), encoding='utf-8').read()
        start = src.index("if path == '/api/v1/safety-events' and method == 'GET':\n")
        block = src[start:src.index("body = {'events': items", start)]
        self.assertRegex(block, re.compile(
            r"driver_names\.attach_driver_names\(\s*dynamodb, os\.environ\.get\('DRIVERS_TABLE_NAME'\), items\)"))


if __name__ == '__main__':
    unittest.main()
