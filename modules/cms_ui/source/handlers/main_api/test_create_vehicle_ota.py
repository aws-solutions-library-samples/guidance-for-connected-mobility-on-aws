#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""POST /api/v1/vehicles, SDV OTA v1a: optional ``timeZone`` (D8) and the model thing type (D4).

Reuses ``test_create_vehicle.CreateVehicleHandlerTest``'s mocks (env vars, boto3 stubs,
tables, IoT client) without re-running its tests.
"""
from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_create_vehicle as base  # noqa: E402  (sets env vars and stubs, imports index)

index = base.index


class CreateVehicleOtaTest(unittest.TestCase):
    setUp = base.CreateVehicleHandlerTest.setUp
    tearDown = base.CreateVehicleHandlerTest.tearDown

    def _post(self, **entry):
        entry = {'vin': '1G1FY6S07N4100001', 'modelManifestName': 'CMS-Fleet-Default', **entry}
        return index.handler(base._make_event(entry), {})

    def _written_item(self):
        self.mock_vehicles_table.put_item.assert_called_once()
        return self.mock_vehicles_table.put_item.call_args.kwargs['Item']

    def test_valid_time_zone_is_stored_on_the_row(self):
        resp = self._post(timeZone='Europe/Berlin')
        self.assertEqual(resp['statusCode'], 201, resp['body'])
        self.assertEqual(self._written_item()['timeZone'], 'Europe/Berlin')

    def test_absent_time_zone_stays_absent(self):
        resp = self._post()
        self.assertEqual(resp['statusCode'], 201, resp['body'])
        self.assertNotIn('timeZone', self._written_item())

    def test_invalid_time_zone_is_400_and_nothing_written(self):
        for bad in ('Mars/Olympus', '', 'europe berlin', '../etc/passwd', 7, 'X' * 65):
            self.mock_vehicles_table.put_item.reset_mock()
            self.mock_iot_client.reset_mock()
            resp = self._post(timeZone=bad)
            self.assertEqual(resp['statusCode'], 400, (bad, resp['body']))
            self.assertIn('timeZone', json.loads(resp['body'])['error'])
            self.mock_vehicles_table.put_item.assert_not_called()
            self.mock_iot_client.create_keys_and_certificate.assert_not_called()

    def test_model_name_that_cannot_be_a_thing_type_is_400_before_any_write(self):
        self.mock_model_table.scan.return_value = {'Items': [{
            'modelManifestName': 'CMS.Fleet', 'modelManifestVersion': '1', 'status': 'ACTIVE',
            'decoderManifestRef': 'cms-fleet-v3',
        }]}
        resp = self._post(modelManifestName='CMS.Fleet')
        self.assertEqual(resp['statusCode'], 400, resp['body'])
        self.assertIn('thing type', json.loads(resp['body'])['error'])
        self.mock_vehicles_table.put_item.assert_not_called()
        self.mock_iot_client.list_things.assert_not_called()
        self.mock_iot_client.create_keys_and_certificate.assert_not_called()

    def test_thing_is_created_with_the_model_thing_type(self):
        self.mock_iot_client.describe_thing_type.return_value = {
            'thingTypeProperties': {'searchableAttributes': ['vehicleId']},
            'thingTypeMetadata': {'deprecated': False},
        }
        resp = self._post()
        self.assertEqual(resp['statusCode'], 201, resp['body'])
        tt = self.mock_iot_client.create_thing_type.call_args.kwargs
        self.assertEqual(tt['thingTypeName'], 'CMS-Fleet-Default')
        self.assertEqual(tt['thingTypeProperties']['searchableAttributes'], ['vehicleId'])
        self.assertEqual(self.mock_iot_client.create_thing.call_args.kwargs['thingTypeName'],
                         'CMS-Fleet-Default')


if __name__ == '__main__':
    unittest.main()
