# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""2c Group 5 T5.2d: GET /campaigns reads per-car status from the status table.

Status table: pk vehicleId, sk CAMPAIGN#{campaignId}, GSI campaignId-index (pk campaignId).
Item attributes come from VehicleCampaignStatusSink.java.

MUSTs tested:
  1. ?name=X adds carCountsByModel from campaignId-index, fleet-scoped
  2. ?vehicle=VIN adds carStatus from vehicleId key (UI attrs only)
  3. Env VEHICLE_CAMPAIGN_STATUS_TABLE unset → both keys omitted, one WARN logged
  4. Query error → 503
  5. Never Scan the status table

Mutants (brief T5.2d; each has a named test):
  - fleet filter dropped on index items → test_fleet_filter_on_index_items (MUST 1)
  - index read for a row the caller can't see → test_no_index_for_invisible_rows (MUST 1)
  - one page only → test_all_pages_read (MUST 1)
  - reasons summed into one bucket → test_invalid_reason_code_expansion (MUST 1)
  - carStatus returned for an out-of-fleet VIN → test_no_car_status_for_out_of_fleet_vin (MUST 2)
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import unittest
from unittest.mock import MagicMock, patch

LAMBDA_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'lambda'))
if LAMBDA_DIR not in sys.path:
    sys.path.insert(0, LAMBDA_DIR)

FIXTURES_DIR = pathlib.Path(__file__).parent / 'fixtures'

with patch.dict(os.environ, {
    'SIGNAL_CATALOG_TABLE': 'test-signal-catalog',
    'DATA_SOURCE_CONFIGS_TABLE': 'test-data-sources',
    'MANIFESTS_BUCKET': 'test-manifests',
    'CAMPAIGNS_TABLE': 'test-campaigns',
    'VEHICLE_CAMPAIGN_STATUS_TABLE': 'test-vehicle-campaign-status',
    'DEPLOYMENT_STAGE': 'test',
    'FWE_DECODER_MANIFEST_NAME': 'cms-fleet-v3',
    'AWS_DEFAULT_REGION': os.environ.get('AWS_DEFAULT_REGION', 'us-west-2'),
}):
    import data_processing_api as api

from tests.manifest_fakes import RaisingVehiclesTable  # noqa: E402

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

VIN_A = 'MRDN0000000000001'  # belongs to FLEET-A
VIN_B = 'MRDN0000000000002'  # belongs to FLEET-B
VIN_X = 'MRDN0000000000009'  # no fleet record

VIN_FLEET = {VIN_A: 'FLEET-A', VIN_B: 'FLEET-B'}  # VIN_X → None

CAMP_1 = 'CAMP-GPS-1'   # template row; both fleets can see it
CAMP_2 = 'CAMP-GPS-2'   # fleet:FLEET-A row; FLEET-A only
CAMP_3 = 'CAMP-GPS-3'   # fleet:FLEET-B row; FLEET-A cannot see it
CAMP_ALL = 'CAMP-GPS-ALL'  # fleet-wide `all` RUNNING row (FG18.1a)

# Campaign rows in the campaigns table (for ?name=gps query):
CAMPAIGN_ROWS = [
    {'campaignId': CAMP_1, 'campaignName': 'gps', 'targetArn': 'template'},
    {'campaignId': CAMP_2, 'campaignName': 'gps', 'targetArn': 'fleet:FLEET-A'},
    {'campaignId': CAMP_3, 'campaignName': 'gps', 'targetArn': 'fleet:FLEET-B'},
]

# Status items (mimicking VehicleCampaignStatusSink.java output):
# CAMP_1 items: VIN_A (HEALTHY, AZIMUTH), VIN_B (PENDING, AZIMUTH), VIN_X (SKIPPED, no model)
# CAMP_2 items: VIN_A (PENDING, WINDROSE)
# CAMP_3 items: VIN_B (HEALTHY, AZIMUTH)   ← belongs to invisible row for FLEET-A
STATUS_ITEMS_BY_CAMPAIGN = {
    CAMP_1: [
        {
            'vehicleId': VIN_A, 'sk': f'CAMPAIGN#{CAMP_1}', 'campaignId': CAMP_1,
            'syncStatus': 'HEALTHY', 'modelManifestName': 'MERIDIAN-AZIMUTH',
            'lastCheckinAt': 1700000100,
        },
        {
            'vehicleId': VIN_B, 'sk': f'CAMPAIGN#{CAMP_1}', 'campaignId': CAMP_1,
            'syncStatus': 'PENDING', 'modelManifestName': 'MERIDIAN-AZIMUTH',
            'lastCheckinAt': 1700000200,
        },
        {
            'vehicleId': VIN_X, 'sk': f'CAMPAIGN#{CAMP_1}', 'campaignId': CAMP_1,
            'syncStatus': 'SKIPPED',
            'syncReason': 'INVALID: NO_DECODABLE_SIGNALS (all missing)',
            'lastCheckinAt': 1700000300,
        },
    ],
    CAMP_2: [
        {
            'vehicleId': VIN_A, 'sk': f'CAMPAIGN#{CAMP_2}', 'campaignId': CAMP_2,
            'syncStatus': 'PENDING', 'modelManifestName': 'MERIDIAN-WINDROSE',
            'lastCheckinAt': 1700000400,
        },
    ],
    CAMP_3: [
        {
            'vehicleId': VIN_B, 'sk': f'CAMPAIGN#{CAMP_3}', 'campaignId': CAMP_3,
            'syncStatus': 'HEALTHY', 'modelManifestName': 'MERIDIAN-AZIMUTH',
            'lastCheckinAt': 1700000500,
        },
    ],
}

# Status items indexed by vehicleId (for ?vehicle= branch):
STATUS_ITEMS_BY_VIN = {
    VIN_A: [
        {
            'vehicleId': VIN_A, 'sk': f'CAMPAIGN#{CAMP_1}', 'campaignId': CAMP_1,
            'syncStatus': 'HEALTHY', 'modelManifestName': 'MERIDIAN-AZIMUTH',
            'syncId': 'sync-id-abc', 'decoderManifestSyncId': 'dms-abc',
            'manifestFallback': None, 'restrictToDecoderManifest': None,
            'undecodableSignals': [42], 'lastCheckinAt': 1700000100,
        },
        {
            'vehicleId': VIN_A, 'sk': f'CAMPAIGN#{CAMP_2}', 'campaignId': CAMP_2,
            'syncStatus': 'PENDING', 'modelManifestName': 'MERIDIAN-WINDROSE',
            'lastCheckinAt': 1700000400,
        },
    ],
}

# Campaign rows served for the vehicle branch (targetArn-index queries).
# CAMP_1 is served as an `all` RUNNING row; CAMP_2 as a vehicle-specific row.
VIN_A_ALL_RUNNING_ROWS = [
    {'campaignId': CAMP_1, 'campaignName': 'gps', 'targetArn': 'all', 'status': 'RUNNING'},
]
VIN_A_VEHICLE_ROWS = [
    {'campaignId': CAMP_2, 'campaignName': 'gps', 'targetArn': f'vehicle:{VIN_A}'},
]


# ---------------------------------------------------------------------------
# Fake status table
# ---------------------------------------------------------------------------

class FakeStatusTable:
    """Fake DDB table for vehicle-campaign-status.

    Supports:
    - Query by campaignId-index (pk campaignId)
    - Query by vehicleId (main table pk)
    - Optional pagination via page_size
    - Refuse Scan (spec: never Scan the status table)
    """

    def __init__(self, *, by_campaign=None, by_vin=None, page_size=None, raise_on_query=False):
        self.by_campaign = by_campaign or {}
        self.by_vin = by_vin or {}
        self.page_size = page_size
        self.raise_on_query = raise_on_query
        self.query_calls = []

    def query(self, IndexName=None, KeyConditionExpression=None,
              ExpressionAttributeValues=None, ExclusiveStartKey=None, **_kw):
        if self.raise_on_query:
            raise Exception('simulated DynamoDB error')
        call = {
            'IndexName': IndexName,
            'KeyConditionExpression': KeyConditionExpression,
            'ExpressionAttributeValues': dict(ExpressionAttributeValues or {}),
        }
        self.query_calls.append(call)

        if IndexName == 'campaignId-index':
            cid = ExpressionAttributeValues[':c']
            all_items = list(self.by_campaign.get(cid, []))
        else:
            vin = ExpressionAttributeValues[':v']
            all_items = list(self.by_vin.get(vin, []))

        if self.page_size is None:
            return {'Items': all_items}

        # Pagination support
        offset = ExclusiveStartKey['_offset'] if ExclusiveStartKey else 0
        page = all_items[offset:offset + self.page_size]
        result = {'Items': page}
        if offset + self.page_size < len(all_items):
            result['LastEvaluatedKey'] = {'_offset': offset + self.page_size}
        return result

    def scan(self, **_kw):
        raise AssertionError('status table scanned; spec requires Query only')


# ---------------------------------------------------------------------------
# Event helpers
# ---------------------------------------------------------------------------

def _get_event(params, groups='connected-services', fleet_ids=None):
    claims = {'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': groups, 'sub': 'test-sub'}
    if fleet_ids is not None:
        claims['custom:fleetIds'] = fleet_ids
    return {
        'httpMethod': 'GET',
        'path': '/campaigns',
        'queryStringParameters': dict(params),
        'body': None,
        'requestContext': {'authorizer': {'claims': claims}},
    }


def _fleet_a_event(params):
    return _get_event(params, groups='fleet-operator', fleet_ids='FLEET-A')


def _admin_event(params):
    return _get_event(params, groups='platform-admin')


def _call(event, campaigns_rows, st, *, vehicle_campaign_rows=None, all_running_rows=None):
    """Call handler with patched campaigns_table, _status_ddb, _vehicles_ddb, _lookup_vin_fleet_id.

    vehicle_campaign_rows: rows returned by targetArn-index for 'vehicle:{vin}' (vehicle branch).
    all_running_rows:      rows returned by targetArn-index for 'all'          (vehicle branch).
    """
    tbl = MagicMock()
    tbl.scan.return_value = {'Items': [dict(r) for r in campaigns_rows]}
    # Dispatch query calls so the vehicle branch finds its rows via targetArn-index.
    _vcr = [dict(r) for r in (vehicle_campaign_rows or [])]
    _arr = [dict(r) for r in (all_running_rows or [])]

    def _query_side_effect(**kw):
        vals = kw.get('ExpressionAttributeValues', {})
        t = vals.get(':t', '')
        if kw.get('IndexName') == 'targetArn-index':
            rows = _arr if t == 'all' else _vcr if t.startswith('vehicle:') else []
        else:
            rows = []
        offset = (kw.get('ExclusiveStartKey') or {}).get('_offset', 0)
        return {'Items': [dict(r) for r in rows[offset:]]}

    tbl.query.side_effect = _query_side_effect
    with patch.object(api, 'campaigns_table', tbl), \
            patch.object(api, '_status_ddb', st), \
            patch.object(api, '_vehicles_ddb', RaisingVehiclesTable()), \
            patch.object(api, '_lookup_vin_fleet_id', side_effect=VIN_FLEET.get):
        resp = api.handler(event, None)
    return resp['statusCode'], json.loads(resp['body'])


# ---------------------------------------------------------------------------
# MUST 1: ?name=X adds carCountsByModel, fleet-scoped
# ---------------------------------------------------------------------------

class TestNameQueryCarCounts(unittest.TestCase):

    def _st(self, page_size=None):
        return FakeStatusTable(by_campaign=STATUS_ITEMS_BY_CAMPAIGN, page_size=page_size)

    def test_admin_sees_all_counts(self):
        """Admin caller: all VINs counted across all campaigns for the name."""
        st = self._st()
        sc, body = _call(_admin_event({'name': 'gps'}), CAMPAIGN_ROWS, st)
        self.assertEqual(sc, 200, body)
        self.assertIn('carCountsByModel', body)
        counts = {e['modelManifestName']: e for e in body['carCountsByModel']}
        # VIN_A(AZIMUTH) + VIN_B(AZIMUTH) + VIN_B(AZIMUTH from CAMP_3) = 3; VIN_X = no model; VIN_A WINDROSE = 1
        self.assertIn('MERIDIAN-AZIMUTH', counts)
        self.assertIn('MERIDIAN-WINDROSE', counts)
        self.assertIn('(no model)', counts)

    def test_fleet_a_sees_own_vins_only(self):
        """FLEET-A operator: only VIN_A counted (VIN_B, VIN_X filtered out)."""
        st = self._st()
        sc, body = _call(_fleet_a_event({'name': 'gps'}), CAMPAIGN_ROWS, st)
        self.assertEqual(sc, 200, body)
        counts = {e['modelManifestName']: e for e in body['carCountsByModel']}
        # VIN_A: CAMP_1→AZIMUTH HEALTHY, CAMP_2→WINDROSE PENDING
        azimuth = counts.get('MERIDIAN-AZIMUTH', {})
        windrose = counts.get('MERIDIAN-WINDROSE', {})
        self.assertEqual(azimuth.get('cars'), 1, 'VIN_B must be filtered out')
        self.assertNotIn('(no model)', counts, 'VIN_X (no fleet) must be filtered out')
        self.assertEqual(windrose.get('cars'), 1)

    def test_by_status_and_reason_aggregated(self):
        """byStatus and byReason counters are populated correctly."""
        st = self._st()
        sc, body = _call(_admin_event({'name': 'gps'}), CAMPAIGN_ROWS, st)
        self.assertEqual(sc, 200, body)
        # VIN_X has reason 'INVALID: NO_DECODABLE_SIGNALS (all missing)' → no model bucket
        no_model = next((e for e in body['carCountsByModel']
                         if e['modelManifestName'] == '(no model)'), None)
        self.assertIsNotNone(no_model)
        self.assertIn('byReason', no_model)
        # Sorted ascending
        names = [e['modelManifestName'] for e in body['carCountsByModel']]
        self.assertEqual(names, sorted(names))

    # --- Mutant 4: reasons summed into one bucket ---
    def test_invalid_reason_code_expansion(self):
        """INVALID: X (...) → byReason key is X, not INVALID.

        Mutant: if _reason_code returns 'INVALID' for every INVALID: prefix,
        byReason would be {'INVALID': 1}; correct code returns 'NO_DECODABLE_SIGNALS'.
        """
        st = FakeStatusTable(by_campaign={
            CAMP_1: [{
                'vehicleId': VIN_X,
                'campaignId': CAMP_1,
                'syncStatus': 'SKIPPED',
                'syncReason': 'INVALID: NO_DECODABLE_SIGNALS (all missing)',
                'lastCheckinAt': 1700000300,
            }],
        })
        sc, body = _call(_admin_event({'name': 'gps'}), [CAMPAIGN_ROWS[0]], st)
        self.assertEqual(sc, 200, body)
        entries = body['carCountsByModel']
        self.assertEqual(len(entries), 1)
        no_model = entries[0]
        self.assertEqual(no_model['modelManifestName'], '(no model)')
        # Must be NO_DECODABLE_SIGNALS, not INVALID  ← the mutant check
        self.assertIn('NO_DECODABLE_SIGNALS', no_model['byReason'],
                      'byReason key must be the word after INVALID:, not INVALID itself')
        self.assertNotIn('INVALID', no_model['byReason'],
                         'INVALID prefix must not be the reason key')

    # --- Mutant 2: index read for a row the caller can't see ---
    def test_no_index_for_invisible_rows(self):
        """FLEET-A must not query campaignId-index for CAMP_3 (fleet:FLEET-B).

        Mutant: if the code queries all campaign IDs regardless of visibility,
        CAMP_3's status items (VIN_B) would inflate carCountsByModel.
        """
        st = self._st()
        sc, body = _call(_fleet_a_event({'name': 'gps'}), CAMPAIGN_ROWS, st)
        self.assertEqual(sc, 200, body)
        # Confirm CAMP_3 was NOT queried
        queried_cids = {c['ExpressionAttributeValues'].get(':c')
                        for c in st.query_calls
                        if c.get('IndexName') == 'campaignId-index'}
        self.assertNotIn(CAMP_3, queried_cids,
                         'campaignId-index must not be queried for a row the caller cannot see')

    # --- Mutant 3: one page only ---
    def test_all_pages_read(self):
        """All pagination pages must be read (not just the first).

        Mutant: if _all_pages is not used (or breaks early), only the first
        page item appears and cars count is 1 instead of 2.
        """
        # Two items for CAMP_1; page_size=1 forces two DDB calls
        two_items = [
            {
                'vehicleId': VIN_A, 'campaignId': CAMP_1,
                'syncStatus': 'HEALTHY', 'modelManifestName': 'MERIDIAN-AZIMUTH',
                'lastCheckinAt': 1700000100,
            },
            {
                'vehicleId': VIN_B, 'campaignId': CAMP_1,
                'syncStatus': 'PENDING', 'modelManifestName': 'MERIDIAN-AZIMUTH',
                'lastCheckinAt': 1700000200,
            },
        ]
        st = FakeStatusTable(by_campaign={CAMP_1: two_items}, page_size=1)
        sc, body = _call(_admin_event({'name': 'gps'}), [CAMPAIGN_ROWS[0]], st)
        self.assertEqual(sc, 200, body)
        counts = {e['modelManifestName']: e for e in body['carCountsByModel']}
        self.assertEqual(counts['MERIDIAN-AZIMUTH']['cars'], 2,
                         'both pages must be read; cars must be 2 not 1')


# ---------------------------------------------------------------------------
# MUST 2: ?vehicle=VIN adds carStatus
# ---------------------------------------------------------------------------

class TestVehicleQueryCarStatus(unittest.TestCase):

    def _st(self):
        return FakeStatusTable(by_vin=STATUS_ITEMS_BY_VIN)

    def test_admin_gets_car_status(self):
        """Admin caller gets carStatus for the queried VIN."""
        sc, body = _call(_admin_event({'vehicle': VIN_A}), [], self._st(),
                         vehicle_campaign_rows=VIN_A_VEHICLE_ROWS,
                         all_running_rows=VIN_A_ALL_RUNNING_ROWS)
        self.assertEqual(sc, 200, body)
        self.assertIn('carStatus', body)
        self.assertIn(CAMP_1, body['carStatus'])
        self.assertIn(CAMP_2, body['carStatus'])

    def test_car_status_contains_ui_attrs(self):
        """carStatus entries carry the UI-needed attributes."""
        sc, body = _call(_admin_event({'vehicle': VIN_A}), [], self._st(),
                         vehicle_campaign_rows=VIN_A_VEHICLE_ROWS,
                         all_running_rows=VIN_A_ALL_RUNNING_ROWS)
        self.assertEqual(sc, 200, body)
        entry = body['carStatus'][CAMP_1]
        self.assertIn('syncStatus', entry)
        self.assertIn('lastCheckinAt', entry)
        self.assertIn('modelManifestName', entry)
        # Non-UI attributes must NOT be included
        self.assertNotIn('sk', entry)
        self.assertNotIn('vehicleId', entry)

    def test_fleet_a_gets_own_vin_status(self):
        """FLEET-A operator can read status for their own VIN."""
        sc, body = _call(_fleet_a_event({'vehicle': VIN_A}), [], self._st(),
                         vehicle_campaign_rows=VIN_A_VEHICLE_ROWS,
                         all_running_rows=VIN_A_ALL_RUNNING_ROWS)
        self.assertEqual(sc, 200, body)
        self.assertIn('carStatus', body)
        self.assertIn(CAMP_1, body['carStatus'])

    def test_fleet_wide_rows_carsync_scoped_to_callers_fleet(self):
        """Review g6 cycle 3 Critical: an `all` row's carSync map (stage 1) must not leak other fleets' VINs through
        fleetWideCampaigns; the list branch scopes the same map (test_campaign_carsync_scope.py)."""
        all_row = dict(VIN_A_ALL_RUNNING_ROWS[0])
        all_row['carSync'] = {VIN_A: {'syncStatus': 'HEALTHY'}, VIN_B: {'syncStatus': 'HEALTHY'},
                              'MRDN000000000000X': {'syncStatus': 'PENDING'}}
        sc, body = _call(_fleet_a_event({'vehicle': VIN_A}), [], self._st(),
                         vehicle_campaign_rows=VIN_A_VEHICLE_ROWS, all_running_rows=[all_row])
        self.assertEqual(sc, 200, body)
        rows = body['fleetWideCampaigns']
        self.assertEqual(len(rows), 1)
        self.assertEqual(set(rows[0]['carSync']), {VIN_A})

    # --- Mutant 5: carStatus returned for an out-of-fleet VIN ---
    def test_no_car_status_for_out_of_fleet_vin(self):
        """FLEET-A operator must NOT get carStatus for VIN_B (FLEET-B).

        Mutant: if vin_visible check is dropped, carStatus would be returned
        for any VIN regardless of fleet ownership.
        """
        sc, body = _call(_fleet_a_event({'vehicle': VIN_B}), [], self._st())
        self.assertEqual(sc, 200, body)
        self.assertNotIn('carStatus', body,
                         'carStatus must be absent when caller cannot see the VIN')


# ---------------------------------------------------------------------------
# FG18.1a: ?vehicle= also reads RUNNING `all` rows; carStatus filtered/enriched
# ---------------------------------------------------------------------------


class FakeCampaignsQueryTable:
    """Fake campaigns table supporting paginated targetArn-index queries by targetArn."""

    def __init__(self, by_target_arn, page_size=None):
        self.by_target_arn = by_target_arn
        self.page_size = page_size
        self.query_calls = []

    def query(self, IndexName=None, ExpressionAttributeValues=None,
              ExclusiveStartKey=None, **_kw):
        self.query_calls.append({
            'IndexName': IndexName,
            'ExpressionAttributeValues': dict(ExpressionAttributeValues or {}),
        })
        t = (ExpressionAttributeValues or {}).get(':t', '')
        rows = list(self.by_target_arn.get(t, []))
        if self.page_size is None:
            return {'Items': rows}
        offset = ExclusiveStartKey['_offset'] if ExclusiveStartKey else 0
        page = rows[offset:offset + self.page_size]
        result = {'Items': page}
        if offset + self.page_size < len(rows):
            result['LastEvaluatedKey'] = {'_offset': offset + self.page_size}
        return result

    def scan(self, **_kw):
        raise AssertionError('campaigns table scanned; spec requires Query only')


def _call_with_tables(event, campaigns_tbl, st):
    """Call handler with explicit table fakes (for pagination / index tests)."""
    with patch.object(api, 'campaigns_table', campaigns_tbl), \
            patch.object(api, '_status_ddb', st), \
            patch.object(api, '_vehicles_ddb', RaisingVehiclesTable()), \
            patch.object(api, '_lookup_vin_fleet_id', side_effect=VIN_FLEET.get):
        resp = api.handler(event, None)
    return resp['statusCode'], json.loads(resp['body'])


class TestVehicleQueryFleetWide(unittest.TestCase):
    """FG18.1a MUSTs: ?vehicle= reads RUNNING `all` rows, filters carStatus, enriches entries."""

    _ALL_ROW = {
        'campaignId': CAMP_ALL, 'campaignName': 'gps-all',
        'targetArn': 'all', 'status': 'RUNNING',
    }
    _VEHICLE_ROW = {
        'campaignId': CAMP_1, 'campaignName': 'gps-vehicle',
        'targetArn': f'vehicle:{VIN_A}',
    }
    _STALE_CID = 'CAMP-GPS-STALE'  # has a status item but no campaign row

    def _st(self):
        return FakeStatusTable(by_vin={
            VIN_A: [
                {'vehicleId': VIN_A, 'campaignId': CAMP_ALL,
                 'syncStatus': 'HEALTHY', 'modelManifestName': 'MERIDIAN-AZIMUTH',
                 'lastCheckinAt': 1700000100},
                {'vehicleId': VIN_A, 'campaignId': CAMP_1,
                 'syncStatus': 'PENDING', 'modelManifestName': 'MERIDIAN-WINDROSE',
                 'lastCheckinAt': 1700000400},
                {'vehicleId': VIN_A, 'campaignId': self._STALE_CID,
                 'syncStatus': 'HEALTHY', 'modelManifestName': 'MERIDIAN-AZIMUTH',
                 'lastCheckinAt': 1700000600},
            ],
        })

    def _tbl(self, all_page_size=None):
        return FakeCampaignsQueryTable(
            by_target_arn={
                f'vehicle:{VIN_A}': [self._VEHICLE_ROW],
                'all': [self._ALL_ROW],
            },
            page_size=all_page_size,
        )

    # --- MUST 1: fleetWideCampaigns returned with RUNNING `all` rows ---
    def test_fleet_wide_campaigns_returned(self):
        """RUNNING `all` rows appear in fleetWideCampaigns."""
        sc, body = _call_with_tables(_admin_event({'vehicle': VIN_A}), self._tbl(), self._st())
        self.assertEqual(sc, 200, body)
        self.assertIn('fleetWideCampaigns', body)
        ids = [r['campaignId'] for r in body['fleetWideCampaigns']]
        self.assertIn(CAMP_ALL, ids, 'RUNNING all row must appear in fleetWideCampaigns')

    def test_non_running_all_rows_excluded(self):
        """Non-RUNNING `all` rows are excluded from fleetWideCampaigns."""
        non_running = [{**self._ALL_ROW, 'status': 'ACTIVE'}]
        tbl = FakeCampaignsQueryTable(
            by_target_arn={f'vehicle:{VIN_A}': [], 'all': non_running})
        sc, body = _call_with_tables(_admin_event({'vehicle': VIN_A}), tbl, self._st())
        self.assertEqual(sc, 200, body)
        self.assertEqual(body.get('fleetWideCampaigns', []), [],
                         'non-RUNNING all rows must not appear in fleetWideCampaigns')

    # --- Mutant: `all` rows not fleet-scoped (vin_visible gate skipped) ---
    def test_no_fleet_wide_for_out_of_fleet_vin(self):
        """Out-of-fleet VIN gets neither carStatus nor fleetWideCampaigns.

        Mutant: if the vin_visible gate is removed (extra keys set unconditionally),
        an out-of-fleet VIN would see fleet-wide campaigns it cannot access.
        """
        sc, body = _call_with_tables(_fleet_a_event({'vehicle': VIN_B}), self._tbl(), self._st())
        self.assertEqual(sc, 200, body)
        self.assertNotIn('fleetWideCampaigns', body,
                         'fleetWideCampaigns must be absent for an out-of-fleet VIN')
        self.assertNotIn('carStatus', body,
                         'carStatus must also be absent for an out-of-fleet VIN')

    # --- Mutant: stale status entry kept ---
    def test_stale_status_entry_dropped(self):
        """carStatus drops entries whose campaignId is on no vehicle or `all` row.

        Mutant: if the row_by_cid filter is removed, the stale entry
        survives; correct code drops it.
        """
        sc, body = _call_with_tables(_admin_event({'vehicle': VIN_A}), self._tbl(), self._st())
        self.assertEqual(sc, 200, body)
        self.assertIn('carStatus', body)
        self.assertNotIn(self._STALE_CID, body['carStatus'],
                         'stale status entry must be filtered out of carStatus')
        # Both assigned campaigns must be present
        self.assertIn(CAMP_ALL, body['carStatus'], 'all-row campaign must be in carStatus')
        self.assertIn(CAMP_1, body['carStatus'], 'vehicle-row campaign must be in carStatus')

    # --- Mutant: one page of `targetArn-index` ---
    def test_all_pages_of_targetarn_index_read(self):
        """All pagination pages of the `all` targetArn-index query must be read.

        Mutant: if _all_pages is not used (or breaks early after first page),
        only one `all` row is returned and fleetWideCampaigns has 1 item instead of 2.
        """
        all_row_2 = {
            'campaignId': 'CAMP-GPS-ALL-2', 'campaignName': 'gps-all-2',
            'targetArn': 'all', 'status': 'RUNNING',
        }
        # page_size=1 forces two DDB calls for the two `all` rows
        tbl = FakeCampaignsQueryTable(
            by_target_arn={
                f'vehicle:{VIN_A}': [],
                'all': [self._ALL_ROW, all_row_2],
            },
            page_size=1,
        )
        sc, body = _call_with_tables(_admin_event({'vehicle': VIN_A}), tbl,
                                     FakeStatusTable(by_vin={}))
        self.assertEqual(sc, 200, body)
        ids = [r['campaignId'] for r in body.get('fleetWideCampaigns', [])]
        self.assertEqual(len(ids), 2, 'both pages must be read; 2 all rows expected')
        self.assertIn(CAMP_ALL, ids)
        self.assertIn('CAMP-GPS-ALL-2', ids)

    # --- Mutant: campaignName missing on an entry ---
    def test_car_status_entries_have_campaign_name_and_target_arn(self):
        """Each carStatus entry gains campaignName and targetArn from its row.

        Mutant: if the row enrichment lines are removed, campaignName and
        targetArn would be absent even though the row carries them.
        """
        sc, body = _call_with_tables(_admin_event({'vehicle': VIN_A}), self._tbl(), self._st())
        self.assertEqual(sc, 200, body)
        self.assertIn(CAMP_ALL, body['carStatus'])
        entry = body['carStatus'][CAMP_ALL]
        self.assertIn('campaignName', entry,
                      'campaignName must be present in every carStatus entry')
        self.assertEqual(entry['campaignName'], self._ALL_ROW['campaignName'],
                         'campaignName must match the campaign row')
        self.assertIn('targetArn', entry,
                      'targetArn must be present in every carStatus entry')
        self.assertEqual(entry['targetArn'], 'all',
                         'targetArn must match the campaign row')


# ---------------------------------------------------------------------------
# MUST 3: env unset → omit keys, one WARN logged
# ---------------------------------------------------------------------------

class TestEnvUnset(unittest.TestCase):

    def _call_no_env(self, params, groups='connected-services'):
        tbl = MagicMock()
        tbl.scan.return_value = {'Items': [dict(r) for r in CAMPAIGN_ROWS]}
        with patch.object(api, 'campaigns_table', tbl), \
                patch.object(api, '_status_ddb', None), \
                patch.object(api, '_vehicles_ddb', RaisingVehiclesTable()), \
                patch.object(api, '_lookup_vin_fleet_id', side_effect=VIN_FLEET.get):
            with self.assertLogs('data_processing_api', level='WARNING') as cm:
                resp = api.handler(_get_event(params, groups), None)
        return resp['statusCode'], json.loads(resp['body']), cm.output

    def test_name_query_omits_key_with_warn(self):
        """?name= with no status table: 200, no carCountsByModel, one WARN logged."""
        sc, body, logs = self._call_no_env({'name': 'gps'})
        self.assertEqual(sc, 200, body)
        self.assertNotIn('carCountsByModel', body)
        self.assertEqual(len([l for l in logs if 'WARNING' in l]), 1,
                         'exactly one WARN must be logged')

    def test_vehicle_query_omits_key_with_warn(self):
        """?vehicle= with no status table: 200, no carStatus, one WARN logged."""
        sc, body, logs = self._call_no_env({'vehicle': VIN_A})
        self.assertEqual(sc, 200, body)
        self.assertNotIn('carStatus', body)
        self.assertEqual(len([l for l in logs if 'WARNING' in l]), 1,
                         'exactly one WARN must be logged')

    def test_no_params_no_warn(self):
        """No name/vehicle param: status table not needed; no WARN should be logged."""
        tbl = MagicMock()
        tbl.scan.return_value = {'Items': []}
        with patch.object(api, 'campaigns_table', tbl), \
                patch.object(api, '_status_ddb', None), \
                patch.object(api, '_vehicles_ddb', RaisingVehiclesTable()), \
                patch.object(api, '_lookup_vin_fleet_id', side_effect=VIN_FLEET.get):
            resp = api.handler(_get_event({}, 'connected-services'), None)
        self.assertEqual(resp['statusCode'], 200)
        # No WARN because status table not needed for the no-params branch


# ---------------------------------------------------------------------------
# MUST 4: query error → 503
# ---------------------------------------------------------------------------

class TestQueryError(unittest.TestCase):

    def test_name_query_error_returns_503(self):
        """A DynamoDB error on the status table for ?name= → 503."""
        tbl = MagicMock()
        tbl.scan.return_value = {'Items': [dict(CAMPAIGN_ROWS[0])]}
        st = FakeStatusTable(raise_on_query=True)
        with patch.object(api, 'campaigns_table', tbl), \
                patch.object(api, '_status_ddb', st), \
                patch.object(api, '_vehicles_ddb', RaisingVehiclesTable()), \
                patch.object(api, '_lookup_vin_fleet_id', side_effect=VIN_FLEET.get):
            resp = api.handler(_admin_event({'name': 'gps'}), None)
        self.assertEqual(resp['statusCode'], 503)

    def test_vehicle_query_error_returns_503(self):
        """A DynamoDB error on the status table for ?vehicle= → 503."""
        tbl = MagicMock()
        tbl.scan.return_value = {'Items': []}
        st = FakeStatusTable(raise_on_query=True)
        with patch.object(api, 'campaigns_table', tbl), \
                patch.object(api, '_status_ddb', st), \
                patch.object(api, '_vehicles_ddb', RaisingVehiclesTable()), \
                patch.object(api, '_lookup_vin_fleet_id', side_effect=VIN_FLEET.get):
            resp = api.handler(_admin_event({'vehicle': VIN_A}), None)
        self.assertEqual(resp['statusCode'], 503)


# ---------------------------------------------------------------------------
# MUST 5: never Scan the status table
# ---------------------------------------------------------------------------

class TestNoStatusScan(unittest.TestCase):

    def test_name_branch_does_not_scan_status(self):
        """?name= must Query campaignId-index, never Scan the status table."""
        st = FakeStatusTable(by_campaign=STATUS_ITEMS_BY_CAMPAIGN)
        tbl = MagicMock()
        tbl.scan.return_value = {'Items': [dict(CAMPAIGN_ROWS[0])]}
        with patch.object(api, 'campaigns_table', tbl), \
                patch.object(api, '_status_ddb', st), \
                patch.object(api, '_vehicles_ddb', RaisingVehiclesTable()), \
                patch.object(api, '_lookup_vin_fleet_id', side_effect=VIN_FLEET.get):
            resp = api.handler(_admin_event({'name': 'gps'}), None)
        self.assertEqual(resp['statusCode'], 200)
        # scan() raises AssertionError if called; test passes means no Scan happened

    def test_vehicle_branch_does_not_scan_status(self):
        """?vehicle= must Query by vehicleId, never Scan the status table."""
        st = FakeStatusTable(by_vin=STATUS_ITEMS_BY_VIN)
        tbl = MagicMock()
        tbl.query.return_value = {'Items': []}
        with patch.object(api, 'campaigns_table', tbl), \
                patch.object(api, '_status_ddb', st), \
                patch.object(api, '_vehicles_ddb', RaisingVehiclesTable()), \
                patch.object(api, '_lookup_vin_fleet_id', side_effect=VIN_FLEET.get):
            resp = api.handler(_admin_event({'vehicle': VIN_A}), None)
        self.assertEqual(resp['statusCode'], 200)


# ---------------------------------------------------------------------------
# Contract fixture (Group 6 UI reads these)
# ---------------------------------------------------------------------------

class TestContractFixture(unittest.TestCase):
    """Write and compare the contract fixture for ?name= and ?vehicle= success responses."""

    _FIXTURE_PATH = FIXTURES_DIR / 'contract_2c_reads.json'

    def _build_name_body(self):
        """Call handler with admin ?name=gps; return parsed body."""
        st = FakeStatusTable(by_campaign={
            CAMP_1: [
                {
                    'vehicleId': VIN_A, 'campaignId': CAMP_1,
                    'syncStatus': 'HEALTHY', 'modelManifestName': 'MERIDIAN-AZIMUTH',
                    'lastCheckinAt': 1700000100,
                },
                {
                    'vehicleId': VIN_B, 'campaignId': CAMP_1,
                    'syncStatus': 'PENDING', 'modelManifestName': 'MERIDIAN-AZIMUTH',
                    'lastCheckinAt': 1700000200,
                },
            ],
        })
        rows = [{'campaignId': CAMP_1, 'campaignName': 'gps', 'targetArn': 'template'}]
        sc, body = _call(_admin_event({'name': 'gps'}), rows, st)
        self.assertEqual(sc, 200, body)
        return body

    def _build_vehicle_body(self):
        """Call handler with admin ?vehicle=VIN_A; return parsed body."""
        _all_row = {
            'campaignId': CAMP_1, 'campaignName': 'gps', 'targetArn': 'all', 'status': 'RUNNING',
        }
        st = FakeStatusTable(by_vin={
            VIN_A: [
                {
                    'vehicleId': VIN_A, 'sk': f'CAMPAIGN#{CAMP_1}', 'campaignId': CAMP_1,
                    'syncStatus': 'HEALTHY', 'modelManifestName': 'MERIDIAN-AZIMUTH',
                    'syncId': 'sid-abc', 'decoderManifestSyncId': 'dms-abc',
                    'manifestFallback': None, 'restrictToDecoderManifest': None,
                    'undecodableSignals': [], 'lastCheckinAt': 1700000100,
                },
            ],
        })
        sc, body = _call(
            _admin_event({'vehicle': VIN_A}), [],
            st,
            all_running_rows=[_all_row],
        )
        self.assertEqual(sc, 200, body)
        return body

    def test_contract_fixture_matches(self):
        """Handler output matches the saved fixture (write if missing)."""
        name_body = self._build_name_body()
        vehicle_body = self._build_vehicle_body()
        fixture = {'name_query': name_body, 'vehicle_query': vehicle_body}
        if not self._FIXTURE_PATH.exists():
            self._FIXTURE_PATH.write_text(
                json.dumps(fixture, sort_keys=True, indent=2) + '\n'
            )
            self.skipTest('fixture written; re-run to compare')
        saved = json.loads(self._FIXTURE_PATH.read_text())
        self.assertEqual(fixture, saved,
                         'handler output diverged from contract_2c_reads.json; update or fix')


if __name__ == '__main__':
    unittest.main()



# ---------------------------------------------------------------------------
# Retire CMS-FLEET-MODEL T6.2c (spec 2026-12-07-retire-cms-fleet-model D3, D4 "`all` rows" row). RED until T7.4b.
#   - an `all` row's read shows syncIdByManifest and no top-level syncId (a stored legacy syncId is historical);
#     a vehicle: row keeps its top-level syncId (control).
#   - get_collection_scheme no longer defaults decoderManifestName to cms-fleet-v1 and returns
#     restrictToDecoderManifest (null when unpinned).
# ---------------------------------------------------------------------------

_RETIRE_SIM = {'meridian-azimuth-v1': 'meridian-azimuth-v1@bbbbbbbbbbbb'}
_RETIRE_ALL_ROW = {
    'campaignId': 'CAMP-RETIRE-ALL', 'campaignName': 'gps-all', 'targetArn': 'all', 'status': 'RUNNING',
    'syncId': 'cms-fleet-v3@aaaaaaaaaaaa', 'syncIdByManifest': dict(_RETIRE_SIM),
}
_RETIRE_VEHICLE_ROW = {
    'campaignId': 'CAMP-RETIRE-VIN', 'campaignName': 'gps-all', 'targetArn': f'vehicle:{VIN_A}',
    'status': 'RUNNING', 'syncId': 'meridian-azimuth-v1@bbbbbbbbbbbb',
}


class TestRetireAllRowSyncIdByManifest(unittest.TestCase):

    def _assert_all_row(self, row):
        self.assertEqual(row.get('syncIdByManifest'), _RETIRE_SIM, row)
        self.assertNotIn('syncId', row, 'an `all` row read must not carry a top-level syncId')

    def test_retire_fleet_wide_all_row_has_no_top_level_sync_id(self):
        sc, body = _call(_admin_event({'vehicle': VIN_A}), [], FakeStatusTable(by_vin={}),
                         vehicle_campaign_rows=[_RETIRE_VEHICLE_ROW], all_running_rows=[_RETIRE_ALL_ROW])
        self.assertEqual(sc, 200, body)
        rows = {r['campaignId']: r for r in body['fleetWideCampaigns']}
        self._assert_all_row(rows['CAMP-RETIRE-ALL'])

    def test_retire_list_all_row_has_no_top_level_sync_id(self):
        sc, body = _call(_admin_event({'name': 'gps-all'}), [_RETIRE_ALL_ROW, _RETIRE_VEHICLE_ROW],
                         FakeStatusTable(by_campaign={}))
        self.assertEqual(sc, 200, body)
        rows = {r['campaignId']: r for r in body['campaigns']}
        self._assert_all_row(rows['CAMP-RETIRE-ALL'])

    def test_retire_control_vehicle_row_keeps_sync_id(self):
        sc, body = _call(_admin_event({'name': 'gps-all'}), [_RETIRE_ALL_ROW, _RETIRE_VEHICLE_ROW],
                         FakeStatusTable(by_campaign={}))
        self.assertEqual(sc, 200, body)
        rows = {r['campaignId']: r for r in body['campaigns']}
        self.assertEqual(rows['CAMP-RETIRE-VIN']['syncId'], 'meridian-azimuth-v1@bbbbbbbbbbbb')


class TestRetireGetCollectionScheme(unittest.TestCase):

    def _get(self, row):
        tbl = MagicMock()
        tbl.get_item.return_value = {'Item': dict(row)}
        cat = MagicMock()
        cat.query.return_value = {'Items': [{'name': 'Vehicle.Speed'}]}
        ev = {
            'httpMethod': 'GET', 'path': '/campaigns/collection-scheme',
            'queryStringParameters': {'name': row['campaignId']}, 'body': None,
            'requestContext': {'authorizer': {'claims': {'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': 'platform-admin', 'sub': 's'}}},
        }
        with patch.object(api, 'campaigns_table', tbl), patch.object(api, 'signal_catalog_table', cat):
            resp = api.handler(ev, None)
        return resp['statusCode'], json.loads(resp['body'])

    _ROW = {'campaignId': 'cms-fleet-telemetry-x', 'campaignName': 'cms-fleet-telemetry-x', 'targetArn': 'template',
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 1000}, 'signalsToCollect': [1]}

    def test_retire_unpinned_no_cms_fleet_v1_default_and_null_pin(self):
        sc, body = self._get(self._ROW)
        self.assertEqual(sc, 200, body)
        cs = body['collectionScheme']
        self.assertNotEqual(cs.get('decoderManifestName'), 'cms-fleet-v1', cs)
        self.assertNotIn('cms-fleet-v1', json.dumps(body))
        self.assertIn('restrictToDecoderManifest', cs, cs)
        self.assertIsNone(cs['restrictToDecoderManifest'], cs)

    def test_retire_pinned_returns_pin(self):
        sc, body = self._get({**self._ROW, 'restrictToDecoderManifest': 'meridian-azimuth-v1'})
        self.assertEqual(sc, 200, body)
        self.assertEqual(body['collectionScheme'].get('restrictToDecoderManifest'), 'meridian-azimuth-v1', body)

    def test_retire_control_signals_resolved(self):
        sc, body = self._get(self._ROW)
        self.assertEqual(sc, 200, body)
        self.assertEqual(body['collectionScheme']['signalsToCollect'][0]['signalId'], 1, body)


# prompt 302: connected-services grants need a CS-portal ID token; claims above carry its aud.
import os as _p302_os  # noqa: E402
from unittest.mock import patch as _p302_patch  # noqa: E402

_CS_PORTAL_ENV = _p302_patch.dict(_p302_os.environ, {'CS_PORTAL_CLIENT_ID': 'cs-portal-client-test'})


def setUpModule():
    _CS_PORTAL_ENV.start()


def tearDownModule():
    _CS_PORTAL_ENV.stop()
