"""Tests for clearedAttestation support in PATCH /api/v1/vehicles/{vehicleId}/dtcs/{dtcId}.

Task 15.6 Critical 3: the PATCH handler must accept an optional ``clearedAttestation``
body field and write it to DynamoDB, matching the shape written by
command_response_handler.py:541 for the vehicle-clear path.

This distinguishes an operator-attested platform clear (modal clear) from an unattested
"Mark Cleared" database annotation, satisfying spec § D-3.

Mutation catch (mutation 3): if ``clearedAttestation`` is dropped from the
UpdateExpression or ExpressionAttributeValues, the test
``test_cleared_attestation_persisted_when_supplied`` fails.

Run from ``modules/cms_ui/source/handlers/main_api/``::

    python3 -m pytest test_dtc_patch_attestation.py -v
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from unittest.mock import MagicMock, call, patch

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('REDIS_ENDPOINT', '')
os.environ.setdefault('SAFETY_EVENTS_TABLE_NAME', 'test-safety-events')
os.environ.setdefault('VEHICLES_TABLE_NAME', 'test-vehicles')
os.environ.setdefault('FLEETS_TABLE_NAME', 'test-fleets')
os.environ.setdefault('DASHBOARD_METRICS_CACHE_TABLE', 'test-cache')
os.environ.setdefault('DRIVERS_TABLE_NAME', 'test-drivers')
os.environ.setdefault('SERVICE_HISTORY_TABLE_NAME', 'test-service-history')
os.environ.setdefault('FLEET_ENROLLMENT_TABLE_NAME', 'test-enrollment')
os.environ.setdefault('USER_POOL_ID', 'us-east-1_EXAMPLE')

boto3_stub = MagicMock()
boto3_stub.resource = MagicMock(return_value=MagicMock())
boto3_stub.client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('boto3', boto3_stub)

cache_stub = MagicMock()
sys.modules.setdefault('redis', cache_stub)
sys.modules.setdefault('redis.client', cache_stub)

event_catalog_stub = MagicMock()
event_catalog_stub.enrich_event_with_catalog = MagicMock()
event_catalog_stub.normalize_event_response = MagicMock()
sys.modules.setdefault('event_catalog_helper', event_catalog_stub)

import index  # noqa: E402


# ── Fixture helpers ───────────────────────────────────────────────────────────

def _platform_admin_claims(email: str = 'operator@example.com') -> dict:
    return {
        'email': email,
        'cognito:groups': 'platform-admin',
        'custom:tenantId': 'test-tenant',
    }


def _patch_event(vehicle_id: str, dtc_id: str, body: dict,
                 email: str = 'operator@example.com') -> dict:
    return {
        'httpMethod': 'PATCH',
        'path': f'/api/v1/vehicles/{vehicle_id}/dtcs/{dtc_id}',
        'body': json.dumps(body),
        'requestContext': {'authorizer': {'claims': _platform_admin_claims(email)}},
        'queryStringParameters': {},
        'pathParameters': None,
        'headers': {},
    }


def _make_mocks(vehicle_id: str = 'VEH-ATTEST-001',
                dtc_id: str = 'DTC-P0420',
                dtc_timestamp: int = 1_700_000_000):
    """Return (vehicles_mock, dtc_mock, dynamo_mock) for the PATCH happy path."""
    vehicles_table = MagicMock()
    vehicles_table.get_item.return_value = {
        'Item': {'vehicleId': vehicle_id, 'fleetId': 'FLEET-ATTEST'},
    }
    dtc_table = MagicMock()
    dtc_table.query.return_value = {
        'Items': [{
            'vehicleId': vehicle_id,
            'timestamp': dtc_timestamp,
            'dtcId': dtc_id,
            'status': 'ACTIVE',
        }],
    }
    dtc_table.update_item.return_value = {}

    def _table_factory(name: str):
        if name == os.environ['VEHICLES_TABLE_NAME']:
            return vehicles_table
        return dtc_table

    mock_dynamo = MagicMock()
    mock_dynamo.Table.side_effect = _table_factory
    return vehicles_table, dtc_table, mock_dynamo


# ── Tests ─────────────────────────────────────────────────────────────────────

class TestClearedAttestation(unittest.TestCase):
    """PATCH /api/v1/vehicles/{vehicleId}/dtcs/{dtcId} — clearedAttestation support."""

    def test_cleared_attestation_persisted_when_supplied(self):
        """When the request body carries clearedAttestation, it MUST appear in the
        DynamoDB UpdateExpression and ExpressionAttributeValues (Critical 3).

        Mutation catch: removing `clearedAttestation = :cat` from the UpdateExpression
        or `:cat` from ExpressionAttributeValues makes this assertion fail.
        """
        vehicle_id = 'VEH-ATTEST-001'
        dtc_id = 'DTC-P0420'
        attestation = {
            'text': 'I have verified the underlying repair is complete',
            'user_email': 'operator@example.com',
            'timestamp_ms': 1_700_000_000_000,
        }
        _, dtc_table, mock_dynamo = _make_mocks(vehicle_id, dtc_id)

        with patch.object(index, 'dynamodb', mock_dynamo):
            ev = _patch_event(vehicle_id, dtc_id, {'clearedAttestation': attestation})
            resp = index.handler(ev, {})

        self.assertEqual(
            resp['statusCode'], 200,
            f"Expected 200 but got {resp['statusCode']}: {resp.get('body')}",
        )

        # Verify the UpdateExpression carries clearedAttestation
        self.assertEqual(dtc_table.update_item.call_count, 1)
        call_kwargs = dtc_table.update_item.call_args.kwargs
        update_expr = call_kwargs.get('UpdateExpression', '')
        expr_values = call_kwargs.get('ExpressionAttributeValues', {})

        self.assertIn(
            'clearedAttestation = :cat', update_expr,
            f"UpdateExpression does not contain 'clearedAttestation = :cat'.\n"
            f"UpdateExpression was: {update_expr!r}",
        )
        self.assertIn(
            ':cat', expr_values,
            f"ExpressionAttributeValues missing ':cat' key.\n"
            f"ExpressionAttributeValues: {expr_values}",
        )
        self.assertEqual(
            expr_values[':cat']['text'], attestation['text'],
            "the operator's free-text note is the one field carried through from the "
            f"request. Got {expr_values[':cat']!r}",
        )
        # NOT byte-equality against the request. user_email and timestamp_ms are
        # server-authoritative (security review of Groups 5-7, Warning 1) — asserting
        # the client's values round-trip would pin the forgeable behaviour, which is
        # what this test did before that review. The overwrite itself is asserted in
        # TestAttestationIdentityIsNotClientControlled below.
        self.assertEqual(expr_values[':cat']['user_email'], 'operator@example.com')
        self.assertGreater(expr_values[':cat']['timestamp_ms'], 1_700_000_000_000)

    def test_cleared_attestation_absent_when_not_supplied(self):
        """When the request body does NOT contain clearedAttestation (e.g. a plain
        "Mark Cleared" click), the UpdateExpression must NOT include it.

        This keeps the two paths distinguishable: an unattested annotation does not
        carry a clearedAttestation field, so auditors can tell them apart.
        """
        vehicle_id = 'VEH-ATTEST-002'
        dtc_id = 'DTC-B0001'
        _, dtc_table, mock_dynamo = _make_mocks(vehicle_id, dtc_id)

        with patch.object(index, 'dynamodb', mock_dynamo):
            ev = _patch_event(vehicle_id, dtc_id, {})  # no clearedAttestation
            resp = index.handler(ev, {})

        self.assertEqual(
            resp['statusCode'], 200,
            f"Expected 200 but got {resp['statusCode']}: {resp.get('body')}",
        )

        call_kwargs = dtc_table.update_item.call_args.kwargs
        update_expr = call_kwargs.get('UpdateExpression', '')
        expr_values = call_kwargs.get('ExpressionAttributeValues', {})

        self.assertNotIn(
            'clearedAttestation', update_expr,
            f"UpdateExpression should NOT contain 'clearedAttestation' when "
            f"body has no clearedAttestation. Got: {update_expr!r}",
        )
        self.assertNotIn(
            ':cat', expr_values,
            f"ExpressionAttributeValues should NOT contain ':cat' when "
            f"body has no clearedAttestation. Got: {expr_values}",
        )

    def test_empty_body_does_not_error(self):
        """PATCH with null/empty body must not crash (backward compatibility)."""
        vehicle_id = 'VEH-ATTEST-003'
        dtc_id = 'DTC-P0300'
        _, dtc_table, mock_dynamo = _make_mocks(vehicle_id, dtc_id)

        with patch.object(index, 'dynamodb', mock_dynamo):
            ev = {
                'httpMethod': 'PATCH',
                'path': f'/api/v1/vehicles/{vehicle_id}/dtcs/{dtc_id}',
                'body': None,  # absent body
                'requestContext': {'authorizer': {'claims': _platform_admin_claims()}},
                'queryStringParameters': {},
                'pathParameters': None,
                'headers': {},
            }
            resp = index.handler(ev, {})

        self.assertEqual(
            resp['statusCode'], 200,
            f"PATCH with null body returned {resp['statusCode']}: {resp.get('body')}",
        )



class TestAttestationIdentityIsNotClientControlled(unittest.TestCase):
    """Security review of Groups 5-7, Warning 1.

    Task 15.6 added clearedAttestation to this PATCH path and matched the vehicle
    path's FIELD NAMES but not its TRUST MODEL. The vehicle path server-overwrites
    user_email and timestamp_ms from the Cognito claim
    (commands_lambda.py:961-963 -- "HARD GATE I audit integrity depends on this").
    This path stored the client dict verbatim, so any signed-in caller could record
    a clear of a CRITICAL fault code under another operator's email, and the forged
    value then reads as that person's certification of a repair.

    The pre-existing test_cleared_attestation_persisted_when_supplied asserts
    byte-equality against the client input, which PINNED the vulnerable behaviour
    rather than guarding it -- so these tests assert the property, not the presence
    of the field.
    """

    def test_forged_user_email_is_overwritten_with_the_caller_claim(self):
        vehicle_id = 'VEH-ATTEST-SEC-001'
        dtc_id = 'DTC-P0420'
        _, dtc_table, mock_dynamo = _make_mocks(vehicle_id, dtc_id)

        with patch.object(index, 'dynamodb', mock_dynamo):
            resp = index.handler(_patch_event(
                vehicle_id, dtc_id,
                {'clearedAttestation': {
                    'text': 'Replaced catalytic converter.',
                    'user_email': 'ceo@victim.example',      # forged
                    'timestamp_ms': 1,                        # forged
                }},
                email='attacker@evil.example',                # the real caller
            ), {})

        self.assertEqual(resp['statusCode'], 200, resp.get('body'))
        stored = dtc_table.update_item.call_args.kwargs['ExpressionAttributeValues'][':cat']
        self.assertEqual(
            stored['user_email'], 'attacker@evil.example',
            "attestation.user_email must come from the Cognito claim, not the request "
            f"body. Stored: {stored!r}",
        )
        self.assertNotEqual(stored['user_email'], 'ceo@victim.example')

    def test_forged_timestamp_is_replaced_with_server_clock(self):
        vehicle_id = 'VEH-ATTEST-SEC-002'
        dtc_id = 'DTC-P0300'
        _, dtc_table, mock_dynamo = _make_mocks(vehicle_id, dtc_id)

        with patch.object(index, 'dynamodb', mock_dynamo):
            index.handler(_patch_event(
                vehicle_id, dtc_id,
                {'clearedAttestation': {'text': 'ok', 'user_email': 'x@y.z',
                                        'timestamp_ms': 1}},
            ), {})

        stored = dtc_table.update_item.call_args.kwargs['ExpressionAttributeValues'][':cat']
        self.assertGreater(
            stored['timestamp_ms'], 1_700_000_000_000,
            f"timestamp_ms must be server-clocked, not the client's 1. Got {stored!r}",
        )

    def test_attestation_text_is_capped_and_control_chars_dropped(self):
        vehicle_id = 'VEH-ATTEST-SEC-003'
        dtc_id = 'DTC-B0001'
        _, dtc_table, mock_dynamo = _make_mocks(vehicle_id, dtc_id)

        with patch.object(index, 'dynamodb', mock_dynamo):
            index.handler(_patch_event(
                vehicle_id, dtc_id,
                {'clearedAttestation': {'text': 'A' * 10_000 + '\x00\x07bad'}},
            ), {})

        stored = dtc_table.update_item.call_args.kwargs['ExpressionAttributeValues'][':cat']
        self.assertLessEqual(
            len(stored['text']), 2000,
            f"attestation.text must be capped; got {len(stored['text'])} chars",
        )
        self.assertNotIn('\x00', stored['text'])
        self.assertNotIn('\x07', stored['text'])

    def test_non_dict_attestation_is_dropped_not_stored(self):
        """A malformed attestation is a bad request, not an audit record."""
        vehicle_id = 'VEH-ATTEST-SEC-004'
        dtc_id = 'DTC-P0171'
        _, dtc_table, mock_dynamo = _make_mocks(vehicle_id, dtc_id)

        with patch.object(index, 'dynamodb', mock_dynamo):
            resp = index.handler(_patch_event(
                vehicle_id, dtc_id,
                {'clearedAttestation': 'i-am-a-string-not-a-dict'},
            ), {})

        self.assertEqual(resp['statusCode'], 200, resp.get('body'))
        kwargs = dtc_table.update_item.call_args.kwargs
        self.assertNotIn(
            'clearedAttestation', kwargs['UpdateExpression'],
            "a non-dict attestation must not be written to the audit row",
        )


    def test_non_string_text_is_not_stored_verbatim(self):
        """SR cycle 2, S1: a dict/list `text` bypassed the cap and strip."""
        vehicle_id = 'VEH-ATTEST-SEC-005'
        dtc_id = 'DTC-U0100'
        _, dtc_table, mock_dynamo = _make_mocks(vehicle_id, dtc_id)

        with patch.object(index, 'dynamodb', mock_dynamo):
            index.handler(_patch_event(
                vehicle_id, dtc_id,
                {'clearedAttestation': {'text': {'nested': ['arbitrary', 'structure']}}},
            ), {})

        stored = dtc_table.update_item.call_args.kwargs['ExpressionAttributeValues'][':cat']
        self.assertEqual(
            stored['text'], '',
            f"a non-string text must not reach the audit row. Got {stored['text']!r}",
        )


if __name__ == '__main__':
    unittest.main()
