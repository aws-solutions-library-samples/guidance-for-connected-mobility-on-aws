"""test_vin_resolver.py — Tests for the centralised VIN→vehicleId resolver.

Spec: `.kiro/specs/2026-10-28-vehicleid-equals-vin/spec.md` § D8.
Tasks T1.4 / T2.3a.  Branch: wip/vehicleid-vin-resolver.

Spec § D8 replaces the one-page Scan in handler() with:
  1. GetItem on vehicleId = X   (X is already the vehicleId → path unchanged)
  2. If absent, Query on vin-index   (resolves VIN → vehicleId)
  Never Scan.

Run from the worktree root (the venv is there, not in main_api/):
    nice -n 19 ./.venv/bin/python -m pytest \\
        modules/cms_ui/source/handlers/main_api/test_vin_resolver.py -q
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('REDIS_ENDPOINT', '')

# Stub heavy deps before import — same pattern as other test files in this dir.
_boto3 = MagicMock()
_boto3.resource = MagicMock(return_value=MagicMock())
_boto3.client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('boto3', _boto3)
# Stub boto3 sub-modules so that `from boto3.dynamodb.conditions import Attr`
# (or any similar import) does not raise ModuleNotFoundError and silently mask
# a scan.assert_not_called() failure.  W1: without these stubs the M2 mutant
# (Attr-based Scan fallback) raises before reaching scan(), lets the outer
# except swallow the error, and the no-scan tests pass for the wrong reason.
# setdefault is correct here: if real boto3 sub-modules are already in
# sys.modules (test run order placed this file after a real-boto3 importer),
# the real Attr import also works and scan() gets called — still caught.
sys.modules.setdefault('boto3.dynamodb', MagicMock())
sys.modules.setdefault('boto3.dynamodb.conditions', MagicMock())
_cache = MagicMock()
_cache.create_cached_dynamodb_client = MagicMock(return_value=MagicMock())
sys.modules.setdefault('cache_client', _cache)
sys.modules.setdefault('event_catalog_helper', MagicMock())

import index  # noqa: E402

# ── Constants ─────────────────────────────────────────────────────────────────

# Per task rules: "test fakes give every vehicle a vin different from its
# vehicleId unless the test is about the equal case".
_VIN_A = 'MRDN0000000000015'   # VIN; vehicleId is _VID_A (pre-migration shape)
_VID_A = 'VEH-MRDN-0015'       # vehicleId for _VIN_A
_VIN_B = 'MRDN0000000000016'   # second VIN; no vehicleId alias in any fixture

# Equal-case: post-migration vehicleId == vin (the GetItem-hit scenario).
_VIN_EQUAL = 'MRDN0000000000020'

# Minimal env block — every table var the handler validates before dispatching.
_ENV = {
    'VEHICLES_TABLE_NAME':             'rvr-vehicles',
    'SAFETY_EVENTS_TABLE_NAME':        'rvr-safety',
    'MAINTENANCE_ALERTS_TABLE_NAME':   'rvr-maint',
    'TRIPS_TABLE_NAME':                'rvr-trips',
    'MODEL_MANIFEST_TABLE_NAME':       'rvr-manifest',
    'FLEET_ENROLLMENT_TABLE_NAME':     'rvr-enrollment',
    'VEHICLE_CERTIFICATES_TABLE_NAME': 'rvr-certs',
    'FLEETS_TABLE_NAME':               'rvr-fleets',
    'DRIVERS_TABLE_NAME':              'rvr-drivers',
    'SERVICE_HISTORY_TABLE_NAME':      'rvr-service-history',
    'DASHBOARD_METRICS_CACHE_TABLE':   'rvr-cache',
    'USER_POOL_ID':                    'us-east-1_EXAMPLE',
    'DEPLOYMENT_STAGE':                'test',
}

_ADMIN_CLAIMS = {
    'cognito:groups': 'platform-admin',
    'email': 'admin@example.com',
    'custom:tenantId': 'test',
}


def _make_event(path: str) -> dict:
    """Minimal API Gateway event for a platform-admin GET on the given path."""
    return {
        'httpMethod': 'GET',
        'path': path,
        'body': None,
        'requestContext': {'authorizer': {'claims': _ADMIN_CLAIMS}},
        'queryStringParameters': {},
        'pathParameters': None,
        'headers': {},
    }


class _DynamoRouter:
    """Routes dynamodb.Table(name) calls to per-table MagicMocks.

    veh_table is the vehicles table the resolver uses.  All other Table()
    calls (DTC table, etc.) get a silent generic mock so downstream route
    handlers do not 500 on missing data.
    """

    def __init__(self, veh_table: MagicMock):
        self._veh = veh_table
        self._generic = MagicMock()
        self._generic.get_item.return_value = {}
        self._generic.query.return_value = {'Items': [], 'Count': 0}
        self._generic.scan.return_value = {'Items': [], 'Count': 0}

    def mock_dynamo(self) -> MagicMock:
        d = MagicMock()
        d.Table.side_effect = lambda name: (
            self._veh if name == _ENV['VEHICLES_TABLE_NAME'] else self._generic
        )
        return d


def _run(path: str, veh_table: MagicMock) -> MagicMock:
    """Run handler() with the given path; return the vehicles table mock for assertions."""
    router = _DynamoRouter(veh_table)
    ev = _make_event(path)
    with patch.dict(os.environ, _ENV), \
         patch.object(index, 'dynamodb', router.mock_dynamo()):
        index.handler(ev, {})
    return veh_table


def _run_returning_event(path: str, veh_table: MagicMock) -> tuple:
    """Run handler(); return (event, veh_table) so callers can inspect event['path']."""
    router = _DynamoRouter(veh_table)
    ev = _make_event(path)
    with patch.dict(os.environ, _ENV), \
         patch.object(index, 'dynamodb', router.mock_dynamo()):
        index.handler(ev, {})
    return ev, veh_table


# ── R1: GetItem called with vehicleId = X ────────────────────────────────────

class TestGetItemCalledFirst(unittest.TestCase):
    """New resolver must call GetItem(vehicleId=X) before anything else.

    The old resolver called Scan and never GetItem.
    """

    def test_getitem_called_with_candidate_as_vehicleid(self):
        """GetItem(Key={'vehicleId': X}) is called for any non-VEH- candidate."""
        veh = MagicMock()
        veh.get_item.return_value = {
            'Item': {'vehicleId': _VIN_EQUAL, 'vin': _VIN_EQUAL},
        }
        veh.scan.return_value = {'Items': []}
        _run(f'/api/v1/vehicles/{_VIN_EQUAL}/dtcs', veh)
        veh.get_item.assert_any_call(Key={'vehicleId': _VIN_EQUAL})


# ── C2: GetItem wins — vin-index must not be called when GetItem hits ─────────

class TestGetItemWinsOverVinIndex(unittest.TestCase):
    """When GetItem hits, vin-index Query must NOT be called and path is unchanged.

    Spec § D8 step 1: if GetItem returns an Item, X IS the vehicleId.
    The vin-index must not be consulted — even if it would return a different
    vehicleId — because GetItem on the primary key is authoritative.

    Protects against:
    - M1: 'if True:' replacing 'if not _gi:' so vin-index always runs.
    - A VIN that equals another vehicle's vehicleId being mis-resolved.
    - D4 migration window: one VIN has two vin-index rows; GetItem picks the
      right (post-migration) row.

    MUTATION applied: changed 'if not _gi:' → 'if True:' in the resolver.
    OBSERVED: test_getitem_hit_path_unchanged_query_not_called FAILED.  ✓
    """

    def test_getitem_hit_path_unchanged_query_not_called(self):
        """GetItem hit → path unchanged, Query not called.

        GetItem returns _VIN_EQUAL (X is its own vehicleId, post-migration shape).
        query is configured to return _VID_A (a DIFFERENT vehicleId) — it must
        never be called, and the path must stay as _VIN_EQUAL.
        """
        veh = MagicMock()
        veh.get_item.return_value = {
            'Item': {'vehicleId': _VIN_EQUAL, 'vin': _VIN_EQUAL},
        }
        # Hypothetical vin-index row for a DIFFERENT car — must never be reached.
        veh.query.return_value = {'Items': [{'vehicleId': _VID_A}]}

        ev, _ = _run_returning_event(f'/api/v1/vehicles/{_VIN_EQUAL}/dtcs', veh)

        resolved = ev['path'].split('/')[4]
        self.assertEqual(
            resolved, _VIN_EQUAL,
            f"path must stay as '{_VIN_EQUAL}' when GetItem hits; "
            f"must NOT be rewritten to '{_VID_A}' via vin-index.",
        )
        # C2: Query must NOT have been called at all.
        veh.query.assert_not_called()


# ── R2: Scan MUST NOT be called ───────────────────────────────────────────────

class TestNeverScan(unittest.TestCase):
    """Scan MUST NOT be called by the resolver regardless of the lookup outcome.

    W1: boto3.dynamodb.conditions is now stubbed in sys.modules (see top of file)
    so that any `from boto3.dynamodb.conditions import Attr` in a Scan-fallback
    mutant (M2) does not raise ModuleNotFoundError before reaching scan().
    Without the stub the except block would swallow the ImportError and these
    tests would pass for the wrong reason.
    """

    def test_no_scan_when_getitem_hits(self):
        """Scan not called when GetItem returns a row (VIN == vehicleId case)."""
        veh = MagicMock()
        veh.get_item.return_value = {
            'Item': {'vehicleId': _VIN_EQUAL, 'vin': _VIN_EQUAL},
        }
        veh.scan.return_value = {'Items': []}
        _run(f'/api/v1/vehicles/{_VIN_EQUAL}/dtcs', veh)
        veh.scan.assert_not_called()

    def test_no_scan_when_vin_index_resolves(self):
        """Scan not called even when resolver falls through to vin-index."""
        veh = MagicMock()
        veh.get_item.return_value = {}   # GetItem miss
        veh.query.return_value = {'Items': [{'vehicleId': _VID_A}]}
        veh.scan.return_value = {'Items': []}
        _run(f'/api/v1/vehicles/{_VIN_A}/dtcs', veh)
        veh.scan.assert_not_called()

    def test_no_scan_when_both_lookups_miss(self):
        """Scan not called even when neither GetItem nor vin-index finds the VIN.

        This case is the one caught by the W1 stub fix: with the M2 mutant
        (Attr-based Scan fallback after vin-index miss), scan() IS called here
        once boto3.dynamodb.conditions is properly stubbed.
        """
        veh = MagicMock()
        veh.get_item.return_value = {}
        veh.query.return_value = {'Items': []}
        veh.scan.return_value = {'Items': []}
        _run(f'/api/v1/vehicles/{_VIN_B}/dtcs', veh)
        veh.scan.assert_not_called()


# ── R3: vin-index Query when GetItem misses ──────────────────────────────────

class TestVinIndexQueryOnGetItemMiss(unittest.TestCase):
    """When GetItem misses, resolver must Query vin-index (not Scan)."""

    def test_vin_index_query_issued_when_getitem_misses(self):
        """Query with IndexName='vin-index' called when GetItem misses.

        W2: also asserts KeyConditionExpression and ExpressionAttributeValues
        so that a wrong key attribute or value doesn't silently pass
        (mock returns the same Items for any arguments without these assertions).
        """
        veh = MagicMock()
        veh.get_item.return_value = {}
        veh.query.return_value = {'Items': [{'vehicleId': _VID_A}]}
        _run(f'/api/v1/vehicles/{_VIN_A}/dtcs', veh)

        vin_index_calls = [
            c for c in veh.query.call_args_list
            if (c.kwargs.get('IndexName') == 'vin-index'
                or (c.args and 'vin-index' in str(c.args[0] if c.args else '')))
        ]
        self.assertTrue(
            vin_index_calls,
            "Query on vin-index must be called when GetItem misses.",
        )
        # W2: pin the key condition and value so a wrong attribute or a typo
        # in the key name would be caught here rather than silently returning
        # the mock's default Items.
        call_kwargs = vin_index_calls[0].kwargs
        self.assertEqual(
            call_kwargs.get('KeyConditionExpression'), 'vin = :vin',
            "KeyConditionExpression must be 'vin = :vin'",
        )
        self.assertEqual(
            call_kwargs.get('ExpressionAttributeValues'), {':vin': _VIN_A},
            f"ExpressionAttributeValues must be {{':vin': '{_VIN_A}'}}",
        )

    def test_path_updated_to_vehicle_id_from_vin_index(self):
        """event['path'] carries the resolved vehicleId after a vin-index hit."""
        veh = MagicMock()
        veh.get_item.return_value = {}
        veh.query.return_value = {'Items': [{'vehicleId': _VID_A}]}
        veh.scan.return_value = {'Items': []}   # page-1 empty → current code misses

        ev, _ = _run_returning_event(f'/api/v1/vehicles/{_VIN_A}/dtcs', veh)
        resolved = ev['path'].split('/')[4]
        self.assertEqual(
            resolved, _VID_A,
            f"path parts[4] must be the resolved vehicleId '{_VID_A}', "
            f"not the original VIN '{_VIN_A}'.",
        )


# ── R4: Lookup error leaves path unchanged, does not raise ───────────────────

class TestLookupErrorSafe(unittest.TestCase):
    """On any lookup exception, path stays as-is and no exception propagates."""

    def test_getitem_error_leaves_path_unchanged_and_no_raise(self):
        """Both GetItem and vin-index raise → resolver swallows, path unchanged."""
        veh = MagicMock()
        veh.get_item.side_effect = Exception('network error')
        veh.query.side_effect = Exception('network error')
        # scan raises too (old code path) — must be caught
        veh.scan.side_effect = Exception('scan error')

        ev, _ = _run_returning_event(f'/api/v1/vehicles/{_VIN_A}/dtcs', veh)
        # Must not have raised; path must remain as the original VIN.
        resolved = ev['path'].split('/')[4]
        self.assertEqual(
            resolved, _VIN_A,
            "On lookup error the resolver must leave path as the original candidate.",
        )

    def test_error_log_redacts_vin_and_exception_text(self):
        """The failure log carries neither the VIN nor the exception message."""
        veh = MagicMock()
        veh.get_item.side_effect = Exception('secret-detail arn:aws:dynamodb:table')
        with patch('builtins.print') as pr:
            _run(f'/api/v1/vehicles/{_VIN_A}/dtcs', veh)
        lines = [' '.join(str(a) for a in c.args) for c in pr.call_args_list]
        resolver = [l for l in lines if l.startswith('VIN resolver:')]
        self.assertTrue(resolver, 'resolver must log the failure')
        for l in resolver:
            self.assertNotIn(_VIN_A, l)
            self.assertNotIn('secret-detail', l)

    def test_resolved_id_that_could_reshape_the_path_is_refused(self):
        """A stored vehicleId containing '/' is not spliced into the path."""
        veh = MagicMock()
        veh.get_item.return_value = {}
        veh.query.return_value = {'Items': [{'vehicleId': 'X/../certificate'}]}
        ev, _ = _run_returning_event(f'/api/v1/vehicles/{_VIN_A}/dtcs', veh)
        self.assertEqual(ev['path'], f'/api/v1/vehicles/{_VIN_A}/dtcs')

    def test_no_scan_called_on_getitem_error(self):
        """Even when GetItem raises, Scan is not called."""
        veh = MagicMock()
        veh.get_item.side_effect = Exception('transient error')
        veh.query.side_effect = Exception('transient error')
        veh.scan.return_value = {'Items': []}
        _run(f'/api/v1/vehicles/{_VIN_A}/dtcs', veh)
        veh.scan.assert_not_called()


# ── R5: VIN beyond first scan page resolves correctly ────────────────────────

class TestBeyondFirstScanPage(unittest.TestCase):
    """The PRIMARY motivation for the change (spec § D8 last sentence).

    The old Scan read at most one page (~1 MB before projection), so with 4,250
    vehicles a VIN whose row was on page 2+ was invisible to it.

    GetItem and vin-index Query are both O(1) and have no such blind spot.
    """

    def test_vin_beyond_scan_page_resolves_via_index(self):
        """Scan page-1 = empty, but vin-index Query resolves the VIN."""
        veh = MagicMock()
        # Simulate the beyond-page-1 case: a scan would return nothing on
        # page 1, but the vehicle IS reachable via vin-index.
        veh.scan.return_value = {'Items': []}      # old resolver: lookup failed here
        veh.get_item.return_value = {}              # also not a vehicleId
        veh.query.return_value = {
            'Items': [{'vehicleId': _VID_A}],
        }

        ev, _ = _run_returning_event(f'/api/v1/vehicles/{_VIN_A}/dtcs', veh)
        resolved = ev['path'].split('/')[4]
        self.assertEqual(
            resolved, _VID_A,
            f"VIN '{_VIN_A}' must resolve to vehicleId '{_VID_A}' via vin-index "
            f"even when a Scan page-1 would return empty.",
        )


if __name__ == '__main__':
    unittest.main()
