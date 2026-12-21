# SPDX-License-Identifier: Apache-2.0
"""T8.2 buffer-cap and lake-gate checks (spec 2026-12-01-fwe-every-sample-stored D7, D9).

MUST 1: FWE_LAKE_ENABLED read from the stage config file — tested in
         deployment/stacks/tests/test_data_processing_stack_fwe_lake_flag.py.

MUST 2: A campaign with any buffer > 1 → 400 / MULTI_SAMPLE_NEEDS_LAKE when
         FWE_LAKE_ENABLED != 'true'.  No write happens.

MUST 3: Per-car estimator refusals → 400 naming the car; MULTI_SAMPLE_NEEDS_LAKE
         is campaign-level only and not duplicated in the per-car pass.
         Warnings do not refuse.

Must-succeed leg (lake on, buffer 2, 201 and row written) precedes each
refusal leg so a spurious blanket refusal is caught.

Fake structure mirrors test_campaign_snf_car_cap.py so the two test modules
share the same review mindset.

Mutants run and reported (each was introduced, confirmed failing, then removed):
  MUTANT-1 lake env ignored (always on):
           _fwe_lake_enabled always returns True
           → test_lake_off_buffer2_create_refused fails
  MUTANT-2 env compared truthily ('false' treated as on):
           return bool(os.environ.get('FWE_LAKE_ENABLED', ''))
           → test_string_true_is_on fails (the cached value 'true' is ignored;
             os.environ has no FWE_LAKE_ENABLED set so bool('') = False ≠ True)
  MUTANT-3 per-car pass skipped (buffer_cap_errors_for_cars always []):
           _buffer_cap_errors_for_cars always returns []
           → test_per_car_memory_refusal_names_car fails
  MUTANT-4 (M-NAME-EXCL) own-campaign rows not excluded by name in per-car pass:
           remove the `if rname == campaign_name: continue` guard
           → test_name_exclusion_prevents_double_edit_refusal fails
             (double-counting old + new version pushes X+A+B over limit)
"""
from __future__ import annotations

import copy
import json
import os
import sys
import unittest
from decimal import Decimal
from unittest.mock import MagicMock, patch

LAMBDA_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'lambda'))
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
    import campaign_validation

import pytest  # noqa: E402

from tests.manifest_fakes import FakeModelTable, RaisingVehiclesTable, fake_manifest_tables, model  # noqa: E402


@pytest.fixture(autouse=True)
def _manifest_reads_2c():
    """2c (spec 2026-12-01-fwe-per-model-manifests D5): campaign routes read the model-manifest table (filtered Scan)
    and the vehicles table (per-car get_item, never Scan). Retire spec D3: there is no baseline, so one ACTIVE model
    refers to the published base and every test car is on it. The decoder fakes go through the real loader."""
    with patch.object(api, 'model_manifest_table', FakeModelTable([model(_MODEL, _BASE)])), \
         patch.object(api, '_vehicles_ddb', RaisingVehiclesTable(_VEHICLE_ITEMS)):
        yield


def _published_decoder(sigs):
    """The decoder table with ``_BASE`` published (pointer + MANIFEST snapshot) carrying ``sigs``."""
    return fake_manifest_tables({_BASE: list(sigs)}).decoder

MB = 1_048_576
VIN1 = 'VINBUFTEST0000001'
VIN2 = 'VINBUFTEST0000002'
_BASE = 'meridian-azimuth-v1'
_MODEL = 'MERIDIAN-AZIMUTH'
_VEHICLE_ITEMS = {v: {'vehicleId': v, 'modelManifestName': _MODEL} for v in (VIN1, VIN2)}

# Valid campaign name prefixes (campaign_names.py)
_NAME_CREATE = 'cms-fleet-telemetry-buf-test'
_NAME_ASSIGN = 'cms-fleet-telemetry-buf-assign'
_NAME_EDIT = 'cms-fleet-telemetry-buf-edit'
_NAME_VALIDATE = 'cms-fleet-telemetry-buf-validate'
_NAME_RECHECK = 'cms-fleet-telemetry-buf-recheck'

AGENT_CFG = {
    'features': {'custom_function_examples': False, 'named_signal_interface': False, 'store_and_forward': True},
    'store_and_forward': {
        'max_partition_bytes': 100 * MB,
        'max_car_bytes': 250 * MB,
        'forward_records_per_s': 10,
        'max_time_to_live_seconds': 2592000,
    },
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _scheme_with_buffers(buffer_size: int, period_ms: int = 30000) -> dict:
    """TIME_BASED scheme where every signal has ``maxSampleCount=buffer_size``."""
    return {
        'type': 'TIME_BASED',
        'periodMs': period_ms,
        'signalOptions': {
            '1': {'maxSampleCount': buffer_size},
            '2': {'maxSampleCount': buffer_size},
        },
    }


def _scheme_buf1() -> dict:
    return {'type': 'TIME_BASED', 'periodMs': 30000}


def _row(cid, name, target, status, scheme=None, signals=(1, 2)):
    r = {
        'campaignId': cid,
        'campaignName': name,
        'targetArn': target,
        'status': status,
        'collectionScheme': scheme or _scheme_buf1(),
        'signalsToCollect': list(signals),
        'owner': 'platform',
    }
    return r


class FakeCampaigns:
    """Minimal campaigns_table stand-in matching the shape test_campaign_snf_car_cap.py uses."""

    def __init__(self, rows):
        self.rows = {r['campaignId']: copy.deepcopy(r) for r in rows}
        self.writes: list = []
        self.meta = MagicMock()
        self.meta.client.exceptions.ConditionalCheckFailedException = type('CCF', (Exception,), {})

    def get_item(self, Key):
        r = self.rows.get(Key['campaignId'])
        return {'Item': copy.deepcopy(r)} if r else {}

    def put_item(self, Item, ConditionExpression=None):
        self.writes.append(('put', Item['campaignId']))
        if ConditionExpression and Item['campaignId'] in self.rows:
            raise self.meta.client.exceptions.ConditionalCheckFailedException()
        self.rows[Item['campaignId']] = copy.deepcopy(Item)

    def update_item(self, **kw):
        self.writes.append(('update', kw['Key']['campaignId']))
        if kw['Key']['campaignId'] not in self.rows:
            raise self.meta.client.exceptions.ConditionalCheckFailedException()

    def query(self, **kw):
        idx = kw.get('IndexName')
        vals = kw['ExpressionAttributeValues']
        if idx == 'status-index':
            items = [r for r in self.rows.values() if r.get('status') == vals[':s']]
            if 'dataPartitions' in kw.get('FilterExpression', ''):
                items = [r for r in items if 'dataPartitions' in (r.get('collectionScheme') or {})]
            return {'Items': copy.deepcopy(items)}
        if idx == 'targetArn-index':
            items = [r for r in self.rows.values() if r.get('targetArn') == vals[':t']]
            return {'Items': copy.deepcopy(items)}
        if idx is None:
            # Scan-like name query used by update_campaign template propagation
            name = vals.get(':n')
            if name:
                items = [r for r in self.rows.values() if r.get('campaignName') == name
                         and r.get('targetArn') != 'template']
                return {'Items': copy.deepcopy(items)}
        raise AssertionError(f'unexpected query {kw}')

    def scan(self, **kw):
        name = kw['ExpressionAttributeValues'].get(':n')
        return {'Items': copy.deepcopy([r for r in self.rows.values()
                                        if r.get('campaignName') == name])}


def _catalog():
    m = MagicMock()
    m.scan.return_value = {'Items': [{'signal_id': s, 'signal_name': f'sig_{s}'} for s in (1, 2)]}
    return m


def _decoder():
    return _published_decoder([1, 2])


def _event(method, path, body):
    return {
        'httpMethod': method,
        'path': path,
        'queryStringParameters': {},
        'body': json.dumps(body),
        'requestContext': {
            'authorizer': {'claims': {'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': 'connected-services', 'sub': 't'}}
        },
    }


class _Base(unittest.TestCase):
    rows: list = []

    def setUp(self):
        self.table = FakeCampaigns(self.rows)
        # Reset the cached env value so each test can override it.
        self._patches = [
            patch.object(api, 'campaigns_table', self.table),
            patch.object(api, 'signal_catalog_table', _catalog()),
            patch.object(api, 'decoder_table', _decoder()),
            patch.object(api, '_resolve_vin_to_vehicle_id', lambda vin: f'veh-{vin}'),
            patch.object(campaign_validation, '_AGENT_CFG', AGENT_CFG),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def call(self, fn, method, path, body):
        resp = fn(_event(method, path, body))
        return resp['statusCode'], json.loads(resp['body'])

    def assert_refused(self, status, body, code):
        self.assertEqual(status, 400, body)
        codes = [e['code'] for e in body.get('errors', [])]
        self.assertIn(code, codes, f'expected {code} in {codes}; body={body}')

    def assert_no_write(self):
        self.assertEqual(self.table.writes, [], 'expected no DB writes but got: ' + str(self.table.writes))


# ---------------------------------------------------------------------------
# MUST 2: lake gate — campaign-level, all write endpoints
# ---------------------------------------------------------------------------

class TestLakeOffBuffer2Create(_Base):
    rows = []

    def _body(self, buf=2):
        return {
            'campaignName': _NAME_CREATE,
            'collectionScheme': _scheme_with_buffers(buf),
            'signalsToCollect': [1, 2],
        }

    # Must-succeed leg: lake on, buffer 2 → 201 and row written.
    def test_lake_on_buffer2_create_succeeds(self):
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'):
            status, body = self.call(api.create_campaign, 'POST', '/api/v1/campaigns', self._body(2))
        self.assertEqual(status, 201, body)
        self.assertEqual(len(self.table.writes), 1)

    # Refusal leg: lake off, buffer 2 → 400, MULTI_SAMPLE_NEEDS_LAKE, no write.
    def test_lake_off_buffer2_create_refused(self):
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'false'):
            status, body = self.call(api.create_campaign, 'POST', '/api/v1/campaigns', self._body(2))
        self.assert_refused(status, body, 'MULTI_SAMPLE_NEEDS_LAKE')
        self.assertIn('multi-sample', body['error'])
        self.assert_no_write()

    # Buffer 1 is always OK regardless of lake flag.
    def test_buffer1_always_ok(self):
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'false'):
            status, body = self.call(api.create_campaign, 'POST', '/api/v1/campaigns', self._body(1))
        self.assertEqual(status, 201, body)

    def test_string_false_is_off(self):
        """'false' string must compare equal to 'true' by value, not truthiness."""
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'false'):
            on = api._fwe_lake_enabled()
        self.assertFalse(on)

    def test_string_true_is_on(self):
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'):
            on = api._fwe_lake_enabled()
        self.assertTrue(on)

    def test_empty_string_is_off(self):
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', ''):
            on = api._fwe_lake_enabled()
        self.assertFalse(on)

    def test_missing_env_var_is_off(self):
        with patch.dict(os.environ, {}, clear=False):
            # Reset cached value and unset the env var.
            with patch.object(api, '_FWE_LAKE_ENABLED_ENV', None):
                env_copy = {k: v for k, v in os.environ.items() if k != 'FWE_LAKE_ENABLED'}
                with patch.dict(os.environ, env_copy, clear=True):
                    on = api._fwe_lake_enabled()
        self.assertFalse(on)


class TestLakeOffBuffer2Assign(_Base):
    rows = [
        # Template: campaignId must equal campaignName for assign_campaign lookup.
        _row(_NAME_ASSIGN, _NAME_ASSIGN, 'template', 'ACTIVE',
             _scheme_with_buffers(2)),
    ]

    def assign(self, vins):
        return self.call(api.assign_campaign, 'POST', '/api/v1/campaigns/assign',
                         {'campaignName': _NAME_ASSIGN, 'vehicles': vins})

    # Must-succeed: lake on, buffer 2 → 200 and rows written.
    def test_lake_on_buffer2_assign_succeeds(self):
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'):
            status, body = self.assign([VIN1])
        self.assertEqual(status, 200, body)
        self.assertTrue(len(self.table.writes) >= 1)

    # Refusal: lake off, buffer 2 → 400, MULTI_SAMPLE_NEEDS_LAKE, no write.
    def test_lake_off_buffer2_assign_refused(self):
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'false'):
            status, body = self.assign([VIN1])
        self.assert_refused(status, body, 'MULTI_SAMPLE_NEEDS_LAKE')
        self.assert_no_write()


class TestLakeOffBuffer2Validate(_Base):
    """validate is a dry-run: returns 200 ok=false instead of 400."""
    rows = []

    def _body(self, buf=2):
        return {
            'campaignName': _NAME_VALIDATE,
            'collectionScheme': _scheme_with_buffers(buf),
            'signalsToCollect': [1, 2],
        }

    def test_lake_off_buffer2_validate_not_ok(self):
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'false'):
            status, body = self.call(api.validate_campaign, 'POST', '/api/v1/campaigns/validate', self._body(2))
        self.assertEqual(status, 200, body)
        self.assertFalse(body['ok'])
        codes = [e['code'] for e in body.get('errors', [])]
        self.assertIn('MULTI_SAMPLE_NEEDS_LAKE', codes, codes)
        self.assert_no_write()

    def test_lake_on_buffer2_validate_ok(self):
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'):
            status, body = self.call(api.validate_campaign, 'POST', '/api/v1/campaigns/validate', self._body(2))
        self.assertEqual(status, 200, body)
        self.assertTrue(body['ok'], body)


class TestLakeOffBuffer2Edit(_Base):
    """update_campaign: single-row content edit."""
    rows = [
        _row(f'{_NAME_EDIT}-{VIN1}', _NAME_EDIT, f'vehicle:{VIN1}', 'RUNNING',
             _scheme_with_buffers(2)),
    ]

    def _edit_body(self, buf=2):
        return {
            'campaignId': f'{_NAME_EDIT}-{VIN1}',
            'collectionScheme': _scheme_with_buffers(buf),
            'signalsToCollect': [1, 2],
        }

    # Must-succeed: lake on, buffer 2 → 200 and row updated.
    def test_lake_on_buffer2_edit_succeeds(self):
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'):
            status, body = self.call(api.update_campaign, 'PUT', '/api/v1/campaigns', self._edit_body(2))
        self.assertEqual(status, 200, body)
        self.assertEqual(len(self.table.writes), 1)

    # Refusal: lake off, buffer 2 → 400, MULTI_SAMPLE_NEEDS_LAKE, no write.
    def test_lake_off_buffer2_edit_refused(self):
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'false'):
            status, body = self.call(api.update_campaign, 'PUT', '/api/v1/campaigns', self._edit_body(2))
        self.assert_refused(status, body, 'MULTI_SAMPLE_NEEDS_LAKE')
        self.assert_no_write()


# ---------------------------------------------------------------------------
# MUST 3: per-car estimator check
# ---------------------------------------------------------------------------

class TestPerCarEstimatorRefusal(_Base):
    """Buffer > 1 with the lake on; a car's campaign set exceeds the FWE sample memory limit."""

    # Build a scenario where VIN1 already runs a campaign that uses up most FWE memory,
    # and adding this campaign with buffer 3000 (the cap) pushes it over.

    def test_per_car_memory_refusal_names_car(self):
        """A campaign that passes alone is refused on the car whose other RUNNING campaigns fill FWE's memory.

        Numbers (fwe_collection_profiles.json: 48 B per sample in memory, 20,971,520 B limit; 18 B per sample on the
        wire at 30 s, so one campaign may carry up to 29,115 samples per upload before SINGLE_PART refuses):
        16 RUNNING rows on VIN1 x 9 distinct signals x 3000 = 20,736,000 B; the new 9 signals x 3000 add 1,296,000 B
        → 22,032,000 B > limit. Alone: 1,296,000 B and 27,000 samples per upload, both within limits.
        Control leg first: the same assign to VIN2 (no other rows) succeeds and writes.
        Mutant MUTANT-3 (per-car pass skipped) → the VIN1 leg returns 200 → this test fails.
        """
        def _scheme(ids):
            return {'type': 'TIME_BASED', 'periodMs': 30000,
                    'signalOptions': {str(i): {'maxSampleCount': 3000} for i in ids}}

        for k in range(16):
            ids = list(range(1 + 9 * k, 10 + 9 * k))
            r = _row(f'cms-fleet-telemetry-fill-{k}-{VIN1}', f'cms-fleet-telemetry-fill-{k}',
                     f'vehicle:{VIN1}', 'RUNNING', _scheme(ids), signals=ids)
            self.table.rows[r['campaignId']] = r
        new_ids = list(range(145, 154))
        new_name = 'cms-fleet-telemetry-new-buf'
        self.table.rows[new_name] = _row(new_name, new_name, 'template', 'ACTIVE', _scheme(new_ids), signals=new_ids)

        all_sigs = list(range(1, 154))
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'), \
             patch.object(api, 'signal_catalog_table', _catalog_with_signals(all_sigs)), \
             patch.object(api, 'decoder_table', _decoder_with_signals(all_sigs)):
            ok_status, ok_body = self.call(
                api.assign_campaign, 'POST', '/api/v1/campaigns/assign',
                {'campaignName': new_name, 'vehicles': [VIN2]},
            )
            self.assertIn(ok_status, (200, 201), ok_body)
            self.assertTrue(self.table.writes, 'control leg must write the assignment row')
            writes_before = list(self.table.writes)

            status, resp_body = self.call(
                api.assign_campaign, 'POST', '/api/v1/campaigns/assign',
                {'campaignName': new_name, 'vehicles': [VIN1]},
            )
        self.assertEqual(status, 400, resp_body)
        errors = resp_body.get('errors', [])
        self.assertEqual([e['code'] for e in errors], ['SAMPLE_MEMORY_OVER_FWE_LIMIT'], errors)
        self.assertIn(VIN1, errors[0]['message'])
        self.assertEqual(self.table.writes, writes_before, 'a refused assign must not write')

    def test_same_campaign_not_double_counted(self):
        """Mutant MUTANT-4: if name exclusion is removed, re-assigning the same campaign inflates memory."""
        # VIN1 already runs _NAME_RECHECK; re-assigning it must not add it twice.
        scheme = _scheme_with_buffers(2)
        existing = _row(f'{_NAME_RECHECK}-{VIN1}', _NAME_RECHECK, f'vehicle:{VIN1}', 'RUNNING', scheme)
        self.table.rows[existing['campaignId']] = existing
        # Template row (campaignId must equal campaignName for assign lookup).
        tmpl = _row(_NAME_RECHECK, _NAME_RECHECK, 'template', 'ACTIVE', scheme)
        self.table.rows[tmpl['campaignId']] = tmpl

        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'):
            status, body = self.call(
                api.assign_campaign, 'POST', '/api/v1/campaigns/assign',
                {'campaignName': _NAME_RECHECK, 'vehicles': [VIN1]},
            )
        # VIN1 is already assigned so it ends up in alreadyAssigned, not refused.
        self.assertEqual(status, 200, body)
        # Critically: no SAMPLE_MEMORY_OVER_FWE_LIMIT from double-counting.
        codes = [e.get('code') for e in body.get('errors', [])]
        self.assertNotIn('SAMPLE_MEMORY_OVER_FWE_LIMIT', codes, body)


def _catalog_with_signals(sigs):
    m = MagicMock()
    m.scan.return_value = {'Items': [{'signal_id': s, 'signal_name': f'sig_{s}'} for s in sigs]}
    return m


def _decoder_with_signals(sigs):
    return _published_decoder(sigs)


# ---------------------------------------------------------------------------
# _fwe_lake_enabled caching behaviour
# ---------------------------------------------------------------------------

class TestFweLakeEnabledCaching(unittest.TestCase):
    def test_caches_on_first_read(self):
        """_FWE_LAKE_ENABLED_ENV is set to the env value after the first call."""
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', None):
            with patch.dict(os.environ, {'FWE_LAKE_ENABLED': 'true'}, clear=False):
                result = api._fwe_lake_enabled()
        self.assertTrue(result)

    def test_cache_is_not_reread(self):
        """Once cached, the env var change is ignored (Lambda cold-start semantics)."""
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'false'):
            with patch.dict(os.environ, {'FWE_LAKE_ENABLED': 'true'}, clear=False):
                result = api._fwe_lake_enabled()
        self.assertFalse(result)


if __name__ == '__main__':
    unittest.main()


# ---------------------------------------------------------------------------
# Fix A: campaign-alone estimator (SAMPLE_MEMORY_OVER_FWE_LIMIT on create)
#
# 436 signals × buffer 1000: memory = 436 × 1000 × 48 = 20,928,000 B < 20 MiB limit.
# Adding 1 more signal: 437 × 1000 × 48 = 20,976,000 B > 20 MiB → REFUSAL.
#
# Mutant to run: remove the _campaign_alone_estimator_errors call after the lake gate.
# That mutant causes test_campaign_alone_memory_refused_on_create to pass through
# because create_campaign no longer calls the estimator before writing.
# ---------------------------------------------------------------------------

_BIG_SIG_COUNT = 436   # signals at buffer 1000 that stay JUST under the FWE memory limit
_SMALL_SIG_COUNT = 1   # triggers the refusal when added to the big set


def _sig_range(start: int, count: int) -> list:
    return list(range(start, start + count))


def _scheme_buf1000(sig_range) -> dict:
    return {
        'type': 'TIME_BASED',
        'periodMs': 30000,
        'signalOptions': {str(s): {'maxSampleCount': 1000} for s in sig_range},
    }


def _catalog_n(sigs):
    m = MagicMock()
    m.scan.return_value = {'Items': [{'signal_id': s, 'signal_name': f's{s}'} for s in sigs]}
    return m


def _decoder_n(sigs):
    return _published_decoder(sigs)


class TestCampaignAloneEstimatorCreate(_Base):
    """Fix A: campaign-alone estimator fires on create for a campaign that fits the
    per-signal cap but whose total FWE memory across all signals exceeds the limit.

    Mutant MUTANT-FIX-A: remove _campaign_alone_estimator_errors after lake gate →
        test_campaign_alone_memory_refused_on_create fails (the row is written).
    """
    rows = []

    def _body(self, sig_count: int, buf: int = 1000, name: str = 'cms-fleet-telemetry-alone-est'):
        sigs = _sig_range(1, sig_count)
        return {
            'campaignName': name,
            'collectionScheme': _scheme_buf1000(sigs),
            'signalsToCollect': sigs,
        }

    # Must-succeed: 1 signal × buffer 1000 → well under FWE memory limit.
    def test_campaign_alone_memory_ok_on_create(self):
        body = self._body(1)
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'), \
             patch.object(api, 'signal_catalog_table', _catalog_n([1])), \
             patch.object(api, 'decoder_table', _decoder_n([1])):
            status, resp = self.call(api.create_campaign, 'POST', '/api/v1/campaigns', body)
        self.assertEqual(status, 201, resp)
        self.assertEqual(len(self.table.writes), 1)

    # Refusal: 437 signals × buffer 1000 → 437 × 1000 × 48 = 20,976,000 B > 20 MiB.
    def test_campaign_alone_memory_refused_on_create(self):
        big = _BIG_SIG_COUNT + _SMALL_SIG_COUNT  # 437
        sigs = _sig_range(1, big)
        body = self._body(big)
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'), \
             patch.object(api, 'signal_catalog_table', _catalog_n(sigs)), \
             patch.object(api, 'decoder_table', _decoder_n(sigs)):
            status, resp = self.call(api.create_campaign, 'POST', '/api/v1/campaigns', body)
        self.assertEqual(status, 400, resp)
        codes = [e['code'] for e in resp.get('errors', [])]
        self.assertIn('SAMPLE_MEMORY_OVER_FWE_LIMIT', codes, codes)
        self.assert_no_write()

    # validate also runs the campaign-alone check.
    def test_campaign_alone_memory_refused_on_validate(self):
        big = _BIG_SIG_COUNT + _SMALL_SIG_COUNT  # 437
        sigs = _sig_range(1, big)
        body = {
            'campaignName': 'cms-fleet-telemetry-alone-validate',
            'collectionScheme': _scheme_buf1000(sigs),
            'signalsToCollect': sigs,
        }
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'), \
             patch.object(api, 'signal_catalog_table', _catalog_n(sigs)), \
             patch.object(api, 'decoder_table', _decoder_n(sigs)):
            status, resp = self.call(api.validate_campaign, 'POST', '/api/v1/campaigns/validate', body)
        self.assertEqual(status, 200, resp)
        self.assertFalse(resp.get('ok'), resp)
        codes = [e['code'] for e in resp.get('errors', [])]
        self.assertIn('SAMPLE_MEMORY_OVER_FWE_LIMIT', codes, codes)


# ---------------------------------------------------------------------------
# Fix B: all-only set check (a campaign targeting 'all' with no vehicle: rows)
#
# If the old per-VIN query approach is used (mutant), _buffer_cap_errors_for_cars
# would return [] when there are no vehicle: rows (early-return on empty car_vins).
# The new single-query approach checks the all-only set.
#
# Setup: existing RUNNING 'all' campaign with 436 signals × buffer 1000.
# New campaign: 1 signal × buffer 1000.  Combined: 437 × 1000 × 48 = 20,976,000 B.
# Trigger path: update_campaign on a template that has an 'all' assignment row.
#
# Mutant MUTANT-FIX-B-ALL-ONLY: skip _check(all-only, ...) in _buffer_cap_errors_for_cars →
#     test_all_only_set_refused fails (no refusal when only all rows exist).
# Mutant MUTANT-FIX-B-PER-VIN: restore per-VIN targetArn-index queries →
#     same test fails (old code returns [] when car_vins is empty).
# ---------------------------------------------------------------------------

_ALL_ONLY_NAME_TMPL = 'cms-fleet-telemetry-all-only-tmpl'
_ALL_ONLY_NAME_EXISTING = 'cms-fleet-telemetry-all-only-existing'


class TestAllOnlySetCheck(unittest.TestCase):
    """Fix B: the all-only set is checked even when there are no vehicle: rows."""

    def _make_table(self, existing_sigs):
        """Return a FakeCampaigns with the template + assignment row + (optional) existing all-row."""
        new_sigs = [1]
        rows = [
            # Template row for the campaign we're editing.
            _row(_ALL_ONLY_NAME_TMPL, _ALL_ONLY_NAME_TMPL, 'template', 'ACTIVE',
                 _scheme_buf1000(new_sigs), signals=new_sigs),
            # Its one assignment row targets 'all' and is RUNNING.
            {
                'campaignId': f'{_ALL_ONLY_NAME_TMPL}-all',
                'campaignName': _ALL_ONLY_NAME_TMPL,
                'targetArn': 'all',
                'status': 'RUNNING',
                'collectionScheme': _scheme_buf1000(new_sigs),
                'signalsToCollect': new_sigs,
                'owner': 'oem',
            },
        ]
        if existing_sigs:
            rows.append({
                'campaignId': _ALL_ONLY_NAME_EXISTING,
                'campaignName': _ALL_ONLY_NAME_EXISTING,
                'targetArn': 'all',
                'status': 'RUNNING',
                'collectionScheme': _scheme_buf1000(existing_sigs),
                'signalsToCollect': existing_sigs,
                'owner': 'oem',
            })
        return FakeCampaigns(rows)

    def _update_event(self, sigs):
        """PUT /campaigns updating the template row content."""
        return {
            'httpMethod': 'PUT',
            'path': '/api/v1/campaigns',
            'queryStringParameters': {},
            'body': json.dumps({
                'campaignId': _ALL_ONLY_NAME_TMPL,
                'collectionScheme': _scheme_buf1000(sigs),
                'signalsToCollect': sigs,
            }),
            'requestContext': {
                'authorizer': {'claims': {'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': 'connected-services', 'sub': 't'}}
            },
        }

    def setUp(self):
        self._patches = []

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def _run(self, table, sigs):
        new_sigs = [1]
        all_sigs = sigs + new_sigs if sigs else new_sigs
        cat = _catalog_n(list(set(all_sigs)))
        dec = _decoder_n(list(set(all_sigs)))
        import campaign_validation
        self._patches = [
            patch.object(api, 'campaigns_table', table),
            patch.object(api, 'signal_catalog_table', cat),
            patch.object(api, 'decoder_table', dec),
            patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'),
            patch.object(campaign_validation, '_AGENT_CFG', AGENT_CFG),
        ]
        for p in self._patches:
            p.start()
        resp = api.update_campaign(self._update_event(new_sigs))
        return resp['statusCode'], json.loads(resp['body'])

    # Must-succeed: no existing all rows → combined memory is small → 200.
    def test_all_only_set_ok_no_existing_rows(self):
        table = self._make_table(existing_sigs=None)
        status, body = self._run(table, [])
        self.assertEqual(status, 200, body)

    # Refusal: existing 'all' row has 436 signals × buf 1000; combined → 20,976,000 B > limit.
    def test_all_only_set_refused(self):
        big_sigs = _sig_range(2, _BIG_SIG_COUNT)  # 436 signals starting at id 2
        table = self._make_table(existing_sigs=big_sigs)
        status, body = self._run(table, big_sigs)
        self.assertEqual(status, 400, body)
        codes = [e['code'] for e in body.get('errors', [])]
        self.assertIn('SAMPLE_MEMORY_OVER_FWE_LIMIT', codes, codes)
        # Must be caught by all-only set, so no write should have occurred.
        self.assertEqual(table.writes, [], body)


# ---------------------------------------------------------------------------
# Fix D: POST /api/v1/campaigns/estimate endpoint
#
# Mutant MUTANT-FIX-D-WRITES: add campaigns_table.put_item in estimate_campaign →
#     test_estimate_endpoint_is_read_only fails.
# Mutant MUTANT-FIX-D-NO-VIN-CHECK: remove the fleet-operator VIN check →
#     test_estimate_endpoint_fleet_operator_cannot_name_other_fleet_vin fails.
# ---------------------------------------------------------------------------

_EST_NAME = 'cms-fleet-telemetry-estimate-test'


def _estimate_event(body, groups='connected-services'):
    return {
        'httpMethod': 'POST',
        'path': '/api/v1/campaigns/estimate',
        'queryStringParameters': {},
        'body': json.dumps(body),
        'requestContext': {
            'authorizer': {'claims': {'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': groups, 'sub': 'sub-t'}}
        },
    }


def _fleet_op_estimate_event(body, fleet_id='fleet-a'):
    return {
        'httpMethod': 'POST',
        'path': '/api/v1/campaigns/estimate',
        'queryStringParameters': {},
        'body': json.dumps(body),
        'requestContext': {
            'authorizer': {'claims': {
                'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': 'fleet-operator',
                'custom:fleetIds': fleet_id,
                'sub': 'sub-t',
            }}
        },
    }


class _ReadOnlyFakeCampaigns(FakeCampaigns):
    """FakeCampaigns that raises on any write operation."""

    def put_item(self, **kw):
        raise AssertionError('estimate_campaign must not write (put_item called)')

    def update_item(self, **kw):
        raise AssertionError('estimate_campaign must not write (update_item called)')

    def delete_item(self, **kw):
        raise AssertionError('estimate_campaign must not write (delete_item called)')


class TestEstimateEndpoint(unittest.TestCase):
    """Fix D: POST /api/v1/campaigns/estimate endpoint tests."""

    def setUp(self):
        import campaign_validation
        self.table = _ReadOnlyFakeCampaigns([])
        self._patches = [
            patch.object(api, 'campaigns_table', self.table),
            patch.object(api, 'signal_catalog_table', _catalog()),
            patch.object(api, 'decoder_table', _decoder()),
            patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'),
            patch.object(campaign_validation, '_AGENT_CFG', AGENT_CFG),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def _call(self, body, groups='connected-services'):
        resp = api.estimate_campaign(_estimate_event(body, groups))
        return resp['statusCode'], json.loads(resp['body'])

    def _valid_body(self, name=_EST_NAME, buf=1):
        return {
            'campaignName': name,
            'collectionScheme': _scheme_with_buffers(buf),
            'signalsToCollect': [1, 2],
        }

    # Validation error → 400 in the same shape as create/validate.
    def test_estimate_validation_error_returns_400(self):
        body = {
            'campaignName': _EST_NAME,
            'collectionScheme': _scheme_with_buffers(1),
            'signalsToCollect': [99999],  # signal not in catalog/manifest → validation error
        }
        status, resp = self._call(body)
        self.assertEqual(status, 400, resp)
        self.assertIn('errors', resp, resp)

    # vins > 50 → 400.
    def test_estimate_vins_over_50_returns_400(self):
        body = {**self._valid_body(), 'vins': [f'VIN{i:07d}' for i in range(51)]}
        status, resp = self._call(body)
        self.assertEqual(status, 400, resp)
        codes = [e['code'] for e in resp.get('errors', [])]
        self.assertIn('VINS_TOO_MANY', codes, codes)

    # vins not a list → 400.
    def test_estimate_vins_not_list_returns_400(self):
        body = {**self._valid_body(), 'vins': 'VIN12345678'}
        status, resp = self._call(body)
        self.assertEqual(status, 400, resp)
        codes = [e['code'] for e in resp.get('errors', [])]
        self.assertIn('VINS_NOT_A_LIST', codes, codes)

    # Read-only: the read-only table raises on any write; this test verifies no write happens.
    def test_estimate_endpoint_is_read_only(self):
        # The _ReadOnlyFakeCampaigns table raises on put_item/update_item/delete_item.
        # If estimate_campaign calls any of them the test raises AssertionError.
        status, body = self._call(self._valid_body())
        self.assertEqual(status, 200, body)  # would have raised if writes occurred

    # With vins, cars list is populated.
    def test_estimate_with_vins_populates_cars(self):
        body = {**self._valid_body(), 'vins': [VIN1]}
        status, resp = self._call(body)
        self.assertEqual(status, 200, resp)
        self.assertEqual(len(resp['cars']), 1, resp)
        car = resp['cars'][0]
        self.assertEqual(car['vin'], VIN1, car)
        self.assertIn('refusals', car, car)
        self.assertIn('warnings', car, car)
        self.assertIn('aggregate', car, car)


class TestEstimateEndpoint2cManifests(unittest.TestCase):
    """The estimate route validates like /validate after 2c (spec 2026-12-01-fwe-per-model-manifests D5; merge of 2b,
    2026-12-06): no decoderManifestId needed; any value is refused (retire spec D4); validation runs against the union of the
    in-use manifests, or the pin's.

    Mutants (each introduced, confirmed failing, then removed; decisions.md 2026-12-06):
      M-EST-REQ       restore 2b's MANIFEST_REQUIRED check → test_estimate_without_decoder_manifest_id_ok fails.
      M-EST-LEGACY    drop the legacy_manifest_field call → test_estimate_non_baseline_decoder_manifest_id_refused and
                      test_retire_estimate_cms_fleet_v3_refused fail.
      M-EST-NOPIN     ignore restrictToDecoderManifest (pin = None, check_pin skipped) → test_estimate_pin_narrows_validation
                      and test_estimate_unpublished_pin_refused fail; validation_sets(None) with check_pin kept fails
                      test_estimate_pin_narrows_validation only (review m2b c1).
      M-EST-ONEBASE   validate against one model's base only (validation_sets('meridian-windrose-v1')) →
                      test_estimate_union_accepts_a_signal_only_one_model_decodes fails.
    """

    def setUp(self):
        import campaign_validation
        from tests.manifest_fakes import model
        tables = fake_manifest_tables(
            {'meridian-windrose-v1': [1, 2], 'meridian-azimuth-v1': [1, 2, 3]},
            models=[model('MERIDIAN-AZIMUTH', 'meridian-azimuth-v1'), model('MERIDIAN-WINDROSE', 'meridian-windrose-v1')],
        )
        self._patches = [
            patch.object(api, 'campaigns_table', _ReadOnlyFakeCampaigns([])),
            patch.object(api, 'signal_catalog_table', _catalog_n([1, 2, 3])),
            patch.object(api, 'decoder_table', tables.decoder),
            patch.object(api, 'model_manifest_table', tables.models),
            patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'),
            patch.object(campaign_validation, '_AGENT_CFG', AGENT_CFG),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def _call(self, body):
        resp = api.estimate_campaign(_estimate_event(body))
        return resp['statusCode'], json.loads(resp['body'])

    def _body(self, condition_signal=1, **extra):
        return {
            'campaignName': _EST_NAME,
            'collectionScheme': {'type': 'CONDITION_BASED', 'conditionExpression': f'signal({condition_signal}) > 1',
                                 'minimumIntervalMs': 1000, 'triggerMode': 'RISING_EDGE'},
            'signalsToCollect': [1, 2],
            **extra,
        }

    def test_estimate_without_decoder_manifest_id_ok(self):
        status, resp = self._call(self._body())
        self.assertEqual(status, 200, resp)
        self.assertEqual(resp['refusals'], [], resp)

    def test_estimate_non_baseline_decoder_manifest_id_refused(self):
        status, resp = self._call(self._body(decoderManifestId='cms-fleet-v1'))
        self.assertEqual(status, 400, resp)
        self.assertEqual([e['code'] for e in resp['errors']], ['MANIFEST_ID_UNSUPPORTED'], resp)

    def test_estimate_union_accepts_a_signal_only_one_model_decodes(self):
        status, resp = self._call(self._body(condition_signal=3))
        self.assertEqual(status, 200, resp)

    def test_estimate_pin_narrows_validation(self):
        status, resp = self._call(self._body(condition_signal=3, restrictToDecoderManifest='meridian-windrose-v1'))
        self.assertEqual(status, 400, resp)
        self.assertIn('CONDITION_SIGNAL_UNDECODABLE', [e['code'] for e in resp['errors']], resp)
        status, resp = self._call(self._body(condition_signal=3, restrictToDecoderManifest='meridian-azimuth-v1'))
        self.assertEqual(status, 200, resp)

    def test_estimate_unpublished_pin_refused(self):
        status, resp = self._call(self._body(restrictToDecoderManifest='meridian-nope-v1'))
        self.assertEqual(status, 400, resp)
        self.assertEqual([e['code'] for e in resp['errors']], ['PIN_NOT_PUBLISHED'], resp)


class TestEstimateEndpointFleetOp(unittest.TestCase):
    """Fix D VIN fleet check: fleet-operator may only name VINs in its own fleet."""

    def setUp(self):
        import campaign_validation
        self.table = _ReadOnlyFakeCampaigns([])
        self._patches = [
            patch.object(api, 'campaigns_table', self.table),
            patch.object(api, 'signal_catalog_table', _catalog()),
            patch.object(api, 'decoder_table', _decoder()),
            patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'),
            patch.object(campaign_validation, '_AGENT_CFG', AGENT_CFG),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def _call_fleet_op(self, body, fleet_id='fleet-a', vin_fleet_map=None):
        """Call estimate as a fleet-operator; vin_fleet_map resolves VIN → fleet id."""
        vin_fleet_map = vin_fleet_map or {}

        def _fake_lookup(vin):
            return vin_fleet_map.get(vin)

        with patch.object(api, '_lookup_vin_fleet_id', _fake_lookup):
            resp = api.estimate_campaign(_fleet_op_estimate_event(body, fleet_id))
        return resp['statusCode'], json.loads(resp['body'])

    def _valid_body(self):
        return {
            'campaignName': 'cms-fleet-telemetry-est-fleetop',
            'collectionScheme': _scheme_with_buffers(1),
            'signalsToCollect': [1, 2],
        }

    # Must-succeed: fleet-op names a VIN in its own fleet → 200.
    def test_estimate_fleet_op_own_vin_ok(self):
        body = {**self._valid_body(), 'vins': [VIN1]}
        status, resp = self._call_fleet_op(
            body, fleet_id='fleet-a', vin_fleet_map={VIN1: 'fleet-a'}
        )
        self.assertEqual(status, 200, resp)

    # Refusal leg: fleet-op names a VIN in another fleet → 403.
    def test_estimate_endpoint_fleet_operator_cannot_name_other_fleet_vin(self):
        body = {**self._valid_body(), 'vins': [VIN1]}
        status, resp = self._call_fleet_op(
            body, fleet_id='fleet-a', vin_fleet_map={VIN1: 'fleet-b'}
        )
        self.assertEqual(status, 403, resp)
        self.assertIn('Forbidden', resp.get('error', ''), resp)
        # Security review g9 S1: one message for a foreign VIN and an unknown one (no VIN enumeration).
        self.assertEqual(resp.get('error'), f'Forbidden: VIN {VIN1!r} is not in your fleets', resp)

    def test_estimate_unknown_vin_gets_the_same_message_as_a_foreign_one(self):
        body = {**self._valid_body(), 'vins': [VIN1]}
        status, resp = self._call_fleet_op(body, fleet_id='fleet-a', vin_fleet_map={})
        self.assertEqual(status, 403, resp)
        self.assertEqual(resp.get('error'), f'Forbidden: VIN {VIN1!r} is not in your fleets', resp)


# ---------------------------------------------------------------------------
# MUST 3: multi-fleet operators may call estimate (Fix EST)
#
# Mutant M5 (_derive_owner call restored): a multi-fleet operator gets 400
#     from OWNER_DERIVATION_FAILED; test_multi_fleet_op_gets_200 fails.
# Mutant M6 (per-VIN fleet check removed): a VIN from a third fleet gets 200;
#     test_multi_fleet_op_third_fleet_vin_still_403 fails.
# ---------------------------------------------------------------------------

VIN_A = 'VIN-FLEET-A-001'
VIN_B = 'VIN-FLEET-B-001'
VIN_C = 'VIN-FLEET-C-001'


def _multi_fleet_op_estimate_event(body, fleet_ids_str):
    """Event with fleet-operator carrying multiple fleetIds."""
    return {
        'httpMethod': 'POST',
        'path': '/api/v1/campaigns/estimate',
        'queryStringParameters': {},
        'body': json.dumps(body),
        'requestContext': {
            'authorizer': {'claims': {
                'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': 'fleet-operator',
                'custom:fleetIds': fleet_ids_str,
                'sub': 'sub-mfop',
            }}
        },
    }


class TestEstimateEndpointMultiFleetOp(unittest.TestCase):
    """MUST 3: fleet-operator with multiple fleetIds may call POST /campaigns/estimate.

    Before the fix, estimate_campaign called _derive_owner which raised 400 for
    multi-fleet operators.  After the fix it calls _caller_fleet_id once instead.
    """

    def setUp(self):
        import campaign_validation
        self.table = _ReadOnlyFakeCampaigns([])
        self._patches = [
            patch.object(api, 'campaigns_table', self.table),
            patch.object(api, 'signal_catalog_table', _catalog()),
            patch.object(api, 'decoder_table', _decoder()),
            patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'),
            patch.object(campaign_validation, '_AGENT_CFG', AGENT_CFG),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def _valid_body(self):
        return {
            'campaignName': 'cms-fleet-telemetry-est-multifleet',
            'collectionScheme': _scheme_with_buffers(1),
            'signalsToCollect': [1, 2],
        }

    def _call(self, body, fleet_ids_str, vin_fleet_map=None):
        vin_fleet_map = vin_fleet_map or {}

        def _fake_lookup(vin):
            return vin_fleet_map.get(vin)

        with patch.object(api, '_lookup_vin_fleet_id', _fake_lookup):
            resp = api.estimate_campaign(_multi_fleet_op_estimate_event(body, fleet_ids_str))
        return resp['statusCode'], json.loads(resp['body'])

    def test_multi_fleet_op_gets_200(self):
        """M5: fleet-operator with FLEET-A,FLEET-B must get 200 (not 400 from _derive_owner)."""
        body = self._valid_body()
        status, resp = self._call(body, 'FLEET-A,FLEET-B')
        self.assertEqual(status, 200, resp)

    def test_multi_fleet_op_can_name_vin_in_first_fleet(self):
        """M5: fleet-operator with FLEET-A,FLEET-B can name a VIN of FLEET-A → 200."""
        body = {**self._valid_body(), 'vins': [VIN_A]}
        status, resp = self._call(
            body, 'FLEET-A,FLEET-B',
            vin_fleet_map={VIN_A: 'FLEET-A'},
        )
        self.assertEqual(status, 200, resp)

    def test_multi_fleet_op_can_name_vin_in_second_fleet(self):
        """M5: fleet-operator with FLEET-A,FLEET-B can name a VIN of FLEET-B → 200."""
        body = {**self._valid_body(), 'vins': [VIN_B]}
        status, resp = self._call(
            body, 'FLEET-A,FLEET-B',
            vin_fleet_map={VIN_B: 'FLEET-B'},
        )
        self.assertEqual(status, 200, resp)

    def test_multi_fleet_op_third_fleet_vin_still_403(self):
        """M6: a VIN from a third fleet (FLEET-C) must still get the one 403 message."""
        body = {**self._valid_body(), 'vins': [VIN_C]}
        status, resp = self._call(
            body, 'FLEET-A,FLEET-B',
            vin_fleet_map={VIN_C: 'FLEET-C'},
        )
        self.assertEqual(status, 403, resp)
        self.assertEqual(
            resp.get('error'),
            f'Forbidden: VIN {VIN_C!r} is not in your fleets',
            resp,
        )

    def test_fleet_op_empty_fleetids_gets_403(self):
        """M5: fleet-operator with empty fleetIds gets 403 Fleet identity unresolvable."""
        body = self._valid_body()
        status, resp = self._call(body, '')
        self.assertEqual(status, 403, resp)
        self.assertIn('Fleet identity unresolvable', resp.get('error', ''), resp)

    def test_unresolvable_fleet_op_refused_before_validation_reads(self):
        """The fleet identity check runs before content validation: an invalid scheme from a fleet operator
        with no fleetIds gets 403, not a 400 from the validator, and the catalog is never read."""
        body = {**self._valid_body(), 'collectionScheme': {'type': 'BOGUS'}}
        with patch.object(api, '_catalog_signal_ids', side_effect=AssertionError('catalog read')), \
                patch.object(api, '_manifest_context', side_effect=AssertionError('manifests read')):
            status, resp = self._call(body, ' , ')
        self.assertEqual(status, 403, resp)
        self.assertIn('Fleet identity unresolvable', resp.get('error', ''), resp)

    def test_fleet_viewer_still_gets_403_from_dispatcher(self):
        """Control: fleet-viewer is refused by the /campaigns dispatcher before estimate_campaign runs."""
        resp = api.handler({
            'httpMethod': 'POST',
            'path': '/api/v1/campaigns/estimate',
            'queryStringParameters': {},
            'body': json.dumps(self._valid_body()),
            'requestContext': {
                'authorizer': {'claims': {
                    'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': 'fleet-viewer',
                    'sub': 'sub-fv',
                }}
            },
        }, None)
        self.assertEqual(resp['statusCode'], 403, json.loads(resp['body']))
        self.assertEqual(json.loads(resp['body']), {'error': 'Forbidden'})




_NAME_RESUME_LAKE = 'cms-fleet-telemetry-resume-lake'


class TestResumeLakeGate(_Base):
    """C2: resume of a SUSPENDED buffer-2 row is refused when the lake is off.

    Mutant M-RESUME-NO-LAKE: drop lake gate on resume (data_processing_api.py ~2557-2559) →
        test_resume_lake_off_buffer2_refused fails (a lake-off deployment puts a
        SUSPENDED buffered row back on the car with no refusal).
    """

    rows = [
        _row(f'{_NAME_RESUME_LAKE}-{VIN1}', _NAME_RESUME_LAKE, f'vehicle:{VIN1}',
             'SUSPENDED', _scheme_with_buffers(2)),
    ]

    def _resume_body(self):
        return {'campaignId': f'{_NAME_RESUME_LAKE}-{VIN1}', 'status': 'RUNNING'}

    # Must-succeed: lake on, buffer 2, SUSPENDED → RUNNING.
    def test_resume_lake_on_buffer2_succeeds(self):
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'):
            status, body = self.call(api.update_campaign, 'PUT', '/api/v1/campaigns',
                                     self._resume_body())
        self.assertEqual(status, 200, body)
        self.assertEqual(len(self.table.writes), 1)

    # Refusal: lake off → 400, MULTI_SAMPLE_NEEDS_LAKE, no write.
    def test_resume_lake_off_buffer2_refused(self):
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'false'):
            status, body = self.call(api.update_campaign, 'PUT', '/api/v1/campaigns',
                                     self._resume_body())
        self.assert_refused(status, body, 'MULTI_SAMPLE_NEEDS_LAKE')
        self.assert_no_write()


# ---------------------------------------------------------------------------
# C2: template edit + lake gate (M-TMPL-EDIT-NO-LAKE)
# ---------------------------------------------------------------------------

_NAME_TMPL_LAKE = 'cms-fleet-telemetry-tmpl-lake'


class TestTemplateLakeGate(_Base):
    """C2: editing a template propagates to RUNNING assignments; lake gate fires.

    Mutant M-TMPL-EDIT-NO-LAKE: drop lake gate on template edit (~2811-2813) →
        test_template_edit_lake_off_refused fails (edit propagates buffers to
        every assignment row with no lake-off refusal).
    """

    rows = [
        _row(_NAME_TMPL_LAKE, _NAME_TMPL_LAKE, 'template', 'ACTIVE', _scheme_with_buffers(2)),
        _row(f'{_NAME_TMPL_LAKE}-{VIN1}', _NAME_TMPL_LAKE, f'vehicle:{VIN1}', 'RUNNING',
             _scheme_with_buffers(2)),
    ]

    def _edit_body(self, buf=2):
        return {
            'campaignId': _NAME_TMPL_LAKE,
            'collectionScheme': _scheme_with_buffers(buf),
            'signalsToCollect': [1, 2],
        }

    # Must-succeed: lake on → 200 and rows updated.
    def test_template_edit_lake_on_succeeds(self):
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'):
            status, body = self.call(api.update_campaign, 'PUT', '/api/v1/campaigns',
                                     self._edit_body(2))
        self.assertEqual(status, 200, body)
        self.assertTrue(len(self.table.writes) >= 1)

    # Refusal: lake off, buffer 2, RUNNING assignment → 400, MULTI_SAMPLE_NEEDS_LAKE, no write.
    def test_template_edit_lake_off_refused(self):
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'false'):
            status, body = self.call(api.update_campaign, 'PUT', '/api/v1/campaigns',
                                     self._edit_body(2))
        self.assert_refused(status, body, 'MULTI_SAMPLE_NEEDS_LAKE')
        self.assert_no_write()


# ---------------------------------------------------------------------------
# C2: resume + per-car estimator (M-RESUME-NO-PERCAR)
#
# Numbers (same arithmetic as test_per_car_memory_refusal_names_car):
#   16 RUNNING rows × 9 distinct signals × buffer 3000 × 48 B = 20,736,000 B
#   New row (resumed): 9 signals × buffer 3000 × 48 B            = 1,296,000 B
#   Total on VIN1:                                                 22,032,000 B > 20,971,520 B (limit)
#   Alone (new row only):                                           1,296,000 B < limit
# ---------------------------------------------------------------------------

_NAME_RESUME_PERCAR = 'cms-fleet-telemetry-resume-pc'


class TestResumePerCarEstimator(unittest.TestCase):
    """C2: resume where a vehicle: car would exceed FWE's sample memory limit.

    Mutant M-RESUME-NO-PERCAR: drop per-car pass on resume (~2565-2567) →
        test_resume_per_car_refusal_names_car fails (car over limit is not checked).
    """

    def setUp(self):
        import campaign_validation as _cv
        self.table = FakeCampaigns([])
        self._patches = [
            patch.object(api, 'campaigns_table', self.table),
            patch.object(api, '_resolve_vin_to_vehicle_id', lambda vin: f'veh-{vin}'),
            patch.object(_cv, '_AGENT_CFG', AGENT_CFG),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def _add_fill_rows(self, vin):
        """Add 16 RUNNING rows on vin so its memory is 20,736,000 B."""
        for k in range(16):
            ids = list(range(1 + 9 * k, 10 + 9 * k))
            scheme = {'type': 'TIME_BASED', 'periodMs': 30000,
                      'signalOptions': {str(i): {'maxSampleCount': 3000} for i in ids}}
            r = _row(f'cms-fleet-telemetry-fill-{k}-{vin}', f'cms-fleet-telemetry-fill-{k}',
                     f'vehicle:{vin}', 'RUNNING', scheme, signals=ids)
            self.table.rows[r['campaignId']] = r

    def _add_suspended_row(self, vin, name):
        """Add a SUSPENDED row for vin with 9 signals × buffer 3000 = 1,296,000 B."""
        ids = list(range(145, 154))
        scheme = {'type': 'TIME_BASED', 'periodMs': 30000,
                  'signalOptions': {str(i): {'maxSampleCount': 3000} for i in ids}}
        r = _row(f'{name}-{vin}', name, f'vehicle:{vin}', 'SUSPENDED', scheme, signals=ids)
        self.table.rows[r['campaignId']] = r
        return r

    def _call(self, campaign_id, sigs):
        all_sigs = list(range(1, 10 + 9 * 16))
        all_sigs += list(range(145, 154))
        with patch.object(api, 'signal_catalog_table', _catalog_with_signals(list(range(1, 200)))), \
             patch.object(api, 'decoder_table', _decoder_with_signals(list(range(1, 200)))), \
             patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'):
            resp = api.update_campaign({
                'httpMethod': 'PUT',
                'path': '/api/v1/campaigns',
                'queryStringParameters': {},
                'body': json.dumps({'campaignId': campaign_id, 'status': 'RUNNING'}),
                'requestContext': {
                    'authorizer': {'claims': {'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': 'connected-services', 'sub': 't'}}
                },
            })
        return resp['statusCode'], json.loads(resp['body'])

    # Must-succeed: resuming on VIN2 (no fill rows) → 200.
    def test_resume_per_car_ok_no_other_rows(self):
        self._add_suspended_row(VIN2, _NAME_RESUME_PERCAR)
        status, body = self._call(f'{_NAME_RESUME_PERCAR}-{VIN2}', list(range(145, 154)))
        self.assertEqual(status, 200, body)
        self.assertEqual(len(self.table.writes), 1)

    # Refusal: VIN1 has 16 fill rows; resuming the 9-signal row pushes it over 20 MiB.
    def test_resume_per_car_refusal_names_car(self):
        """Resume on a full car → 400, SAMPLE_MEMORY_OVER_FWE_LIMIT, VIN1 in message.

        Numbers: 16 × 9 × 3000 × 48 = 20,736,000 B + 9 × 3000 × 48 = 1,296,000 B
        → 22,032,000 B > 20,971,520 B (20 MiB).
        """
        self._add_fill_rows(VIN1)
        self._add_suspended_row(VIN1, _NAME_RESUME_PERCAR)
        status, body = self._call(f'{_NAME_RESUME_PERCAR}-{VIN1}', list(range(145, 154)))
        self.assertEqual(status, 400, body)
        errors = body.get('errors', [])
        self.assertEqual([e['code'] for e in errors], ['SAMPLE_MEMORY_OVER_FWE_LIMIT'], errors)
        self.assertIn(VIN1, errors[0]['message'])
        self.assertEqual(self.table.writes, [], 'refused resume must not write')


# ---------------------------------------------------------------------------
# C2: single-row edit + per-car estimator (M-EDIT1-NO-CARS)
#
# Same numbers as above: 16 fill rows + this row = 22,032,000 B > limit.
# ---------------------------------------------------------------------------

_NAME_EDIT1_PC = 'cms-fleet-telemetry-edit1-pc'


class TestSingleEditPerCarEstimator(unittest.TestCase):
    """C2: content edit of a single RUNNING vehicle: row is refused when the car is full.

    Mutant M-EDIT1-NO-CARS: single-row edit passes vins=() to per-car pass (~2757-2758) →
        test_single_edit_per_car_refusal_names_car fails (the car that is actually
        full is never checked).
    """

    def setUp(self):
        import campaign_validation as _cv
        self.table = FakeCampaigns([])
        self._patches = [
            patch.object(api, 'campaigns_table', self.table),
            patch.object(api, '_resolve_vin_to_vehicle_id', lambda vin: f'veh-{vin}'),
            patch.object(_cv, '_AGENT_CFG', AGENT_CFG),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def _add_fill_rows(self, vin):
        for k in range(16):
            ids = list(range(1 + 9 * k, 10 + 9 * k))
            scheme = {'type': 'TIME_BASED', 'periodMs': 30000,
                      'signalOptions': {str(i): {'maxSampleCount': 3000} for i in ids}}
            r = _row(f'cms-fleet-telemetry-fill-{k}-{vin}', f'cms-fleet-telemetry-fill-{k}',
                     f'vehicle:{vin}', 'RUNNING', scheme, signals=ids)
            self.table.rows[r['campaignId']] = r

    def _add_running_row(self, vin, name):
        """Add a RUNNING row for vin: initially small (1 signal × buffer 1)."""
        r = _row(f'{name}-{vin}', name, f'vehicle:{vin}', 'RUNNING', _scheme_buf1(), signals=[200])
        self.table.rows[r['campaignId']] = r

    def _edit_call(self, campaign_id, new_ids):
        """Edit the row to use new_ids × buffer 3000."""
        scheme = {'type': 'TIME_BASED', 'periodMs': 30000,
                  'signalOptions': {str(i): {'maxSampleCount': 3000} for i in new_ids}}
        with patch.object(api, 'signal_catalog_table', _catalog_with_signals(list(range(1, 220)))), \
             patch.object(api, 'decoder_table', _decoder_with_signals(list(range(1, 220)))), \
             patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'):
            resp = api.update_campaign({
                'httpMethod': 'PUT',
                'path': '/api/v1/campaigns',
                'queryStringParameters': {},
                'body': json.dumps({
                    'campaignId': campaign_id,
                    'collectionScheme': scheme,
                    'signalsToCollect': new_ids,
                }),
                'requestContext': {
                    'authorizer': {'claims': {'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': 'connected-services', 'sub': 't'}}
                },
            })
        return resp['statusCode'], json.loads(resp['body'])

    # Must-succeed: edit on VIN2 (no fill rows) → 200.
    def test_single_edit_per_car_ok_no_other_rows(self):
        self._add_running_row(VIN2, _NAME_EDIT1_PC)
        status, body = self._edit_call(f'{_NAME_EDIT1_PC}-{VIN2}', list(range(145, 154)))
        self.assertEqual(status, 200, body)
        self.assertEqual(len(self.table.writes), 1)

    # Refusal: VIN1 has 16 fill rows; editing this row to 9 signals × buf 3000 pushes it over.
    def test_single_edit_per_car_refusal_names_car(self):
        """Edit on full VIN1 → 400, SAMPLE_MEMORY_OVER_FWE_LIMIT, VIN1 in message.

        Numbers: 16 × 9 × 3000 × 48 = 20,736,000 B + 9 × 3000 × 48 = 1,296,000 B
        → 22,032,000 B > 20,971,520 B (20 MiB).
        """
        self._add_fill_rows(VIN1)
        self._add_running_row(VIN1, _NAME_EDIT1_PC)
        writes_before = list(self.table.writes)
        status, body = self._edit_call(f'{_NAME_EDIT1_PC}-{VIN1}', list(range(145, 154)))
        self.assertEqual(status, 400, body)
        errors = body.get('errors', [])
        self.assertEqual([e['code'] for e in errors], ['SAMPLE_MEMORY_OVER_FWE_LIMIT'], errors)
        self.assertIn(VIN1, errors[0]['message'])
        self.assertEqual(self.table.writes, writes_before, 'refused edit must not write')


# ---------------------------------------------------------------------------
# C2: all-cars vehicle loop + per-car check (M-ALLCARS-NO-VEHICLE-LOOP)
# Suggestion 1: with all_cars the refusal does not name the specific VIN.
#
# Setup: template has 'all' assignment; VIN1 also has vehicle: rows filling it up.
# The all-only set (no vehicle: rows) stays under limit; VIN1's combined total is over.
#
# Numbers:
#   VIN1 vehicle: fill rows: 16 × 9 × 3000 × 48 = 20,736,000 B
#   New 'all' template: 9 × 3000 × 48                =  1,296,000 B
#   VIN1 total:                                        22,032,000 B > 20,971,520 B
#   All-only set (no vehicle: rows, only the new 'all' row):
#       9 × 3000 × 48 = 1,296,000 B < limit   → all-only check passes
#
# Mutant M-ALLCARS-NO-VEHICLE-LOOP: skip vehicle: loop in _buffer_cap_errors_for_cars
#   (~1789-1792) → only the all-only set is checked → no refusal (wrong).
# Suggestion 1 test: refusal message does NOT contain VIN1 (all_cars path).
# ---------------------------------------------------------------------------

_NAME_ALLCARS_VLOOP = 'cms-fleet-telemetry-allcars-vloop'


class TestAllCarsVehicleLoop(unittest.TestCase):
    """C2: template edit with 'all' assignment; vehicle: car pushes the total over.

    Also covers Suggestion 1: the refusal message does not name the specific VIN
    (the failing car may be in another fleet).

    Mutant M-ALLCARS-NO-VEHICLE-LOOP: skip vehicle: loop in _buffer_cap_errors_for_cars →
        test_allcars_vehicle_car_refused fails (only the all-only set is checked).
    Suggestion 1 mutant: use `f'vehicle {vin[:32]}'` in all_cars loop →
        test_allcars_refusal_does_not_name_vin fails.
    """

    def setUp(self):
        import campaign_validation as _cv
        self.table = FakeCampaigns([])
        self._patches = [
            patch.object(api, 'campaigns_table', self.table),
            patch.object(api, 'signal_catalog_table', _catalog_with_signals(list(range(1, 220)))),
            patch.object(api, 'decoder_table', _decoder_with_signals(list(range(1, 220)))),
            patch.object(api, '_resolve_vin_to_vehicle_id', lambda vin: f'veh-{vin}'),
            patch.object(_cv, '_AGENT_CFG', AGENT_CFG),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def _add_fill_rows(self, vin):
        """Add 16 RUNNING vehicle: rows on vin (20,736,000 B)."""
        for k in range(16):
            ids = list(range(1 + 9 * k, 10 + 9 * k))
            scheme = {'type': 'TIME_BASED', 'periodMs': 30000,
                      'signalOptions': {str(i): {'maxSampleCount': 3000} for i in ids}}
            r = _row(f'cms-fleet-telemetry-fill-{k}-{vin}', f'cms-fleet-telemetry-fill-{k}',
                     f'vehicle:{vin}', 'RUNNING', scheme, signals=ids)
            self.table.rows[r['campaignId']] = r

    def _setup_template_with_all(self, name, new_ids):
        """Add template + 'all' assignment for name."""
        scheme = {'type': 'TIME_BASED', 'periodMs': 30000,
                  'signalOptions': {str(i): {'maxSampleCount': 3000} for i in new_ids}}
        self.table.rows[name] = _row(name, name, 'template', 'ACTIVE', scheme, signals=new_ids)
        all_row = {
            'campaignId': f'{name}-all',
            'campaignName': name,
            'targetArn': 'all',
            'status': 'RUNNING',
            'collectionScheme': scheme,
            'signalsToCollect': new_ids,
            'owner': 'platform',
        }
        self.table.rows[all_row['campaignId']] = all_row

    def _edit_call(self, campaign_id, new_ids):
        scheme = {'type': 'TIME_BASED', 'periodMs': 30000,
                  'signalOptions': {str(i): {'maxSampleCount': 3000} for i in new_ids}}
        resp = api.update_campaign({
            'httpMethod': 'PUT',
            'path': '/api/v1/campaigns',
            'queryStringParameters': {},
            'body': json.dumps({
                'campaignId': campaign_id,
                'collectionScheme': scheme,
                'signalsToCollect': new_ids,
            }),
            'requestContext': {
                'authorizer': {'claims': {'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': 'connected-services', 'sub': 't'}}
            },
        })
        return resp['statusCode'], json.loads(resp['body'])

    # Must-succeed: no vehicle: rows at all, only 'all' rows — the all-only set is small.
    def test_allcars_no_vehicle_rows_ok(self):
        new_ids = list(range(145, 154))  # 9 signals × 3000 = 1,296,000 B well under limit
        self._setup_template_with_all(_NAME_ALLCARS_VLOOP, new_ids)
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'):
            status, body = self._edit_call(_NAME_ALLCARS_VLOOP, new_ids)
        self.assertEqual(status, 200, body)

    # Refusal: VIN1's vehicle: rows push it over when the 'all' campaign is added.
    def test_allcars_vehicle_car_refused(self):
        """VIN1 has 16 fill rows; adding the 'all' campaign pushes it over 20 MiB.

        Numbers: 20,736,000 + 1,296,000 = 22,032,000 B > 20,971,520 B.
        All-only set alone: 1,296,000 B < limit.
        """
        new_ids = list(range(145, 154))
        self._setup_template_with_all(_NAME_ALLCARS_VLOOP, new_ids)
        self._add_fill_rows(VIN1)
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'):
            status, body = self._edit_call(_NAME_ALLCARS_VLOOP, new_ids)
        self.assertEqual(status, 400, body)
        errors = body.get('errors', [])
        self.assertEqual([e['code'] for e in errors], ['SAMPLE_MEMORY_OVER_FWE_LIMIT'], errors)
        # Suggestion 1: with all_cars, the specific VIN is NOT named in the message.
        self.assertNotIn(VIN1, errors[0]['message'], errors)
        self.assertEqual(self.table.writes, [], 'refused edit must not write')

    def test_allcars_refusal_does_not_name_vin(self):
        """Suggestion 1: all_cars refusal uses a generic label, not the specific VIN.

        Mutant: use `f'vehicle {vin[:32]}'` in all_cars loop in _buffer_cap_errors_for_cars →
            this test fails (VIN found in message).
        """
        new_ids = list(range(145, 154))
        self._setup_template_with_all(_NAME_ALLCARS_VLOOP + '-s1', new_ids)
        self._add_fill_rows(VIN1)
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'):
            status, body = self._edit_call(_NAME_ALLCARS_VLOOP + '-s1', new_ids)
        self.assertEqual(status, 400, body)
        errors = body.get('errors', [])
        # VIN1 must not appear in any error message.
        for err in errors:
            self.assertNotIn(VIN1, err.get('message', ''), err)


# ---------------------------------------------------------------------------
# W3: M-NAME-EXCL — own-campaign exclusion prevents double-counting on edit
#
# Setup:
#   VIN1 vehicle: row X: 400 signals × buffer 1000 × 48 B = 19,200,000 B
#   VIN1 vehicle: row A (old assignment of cms-fleet-tel-excl):
#                           30 signals × buffer 1000 × 48 B =  1,440,000 B
#   New content B:          10 signals × buffer 1000 × 48 B =    480,000 B
#
#   X + B = 19,680,000 B < 20,971,520 B → passes (edit should succeed)
#   X + A = 20,640,000 B < limit         → passes
#   X + A + B = 21,120,000 B > limit     → fails (double-counted, mutant behaviour)
#
# Mutant M-NAME-EXCL: drop `if rname == campaign_name: continue` →
#   _other_entries returns [X, A]; check is X + A + B = 21,120,000 B > limit → edit refused.
#   This test asserts status == 200, so it fails for the mutant.
# ---------------------------------------------------------------------------

_NAME_EXCL_X = 'cms-fleet-telemetry-excl-x'
_NAME_EXCL_EDIT = 'cms-fleet-telemetry-excl-edit'

# X: 400 signals × buffer 1000, signal IDs 1..400
_X_SIGS = list(range(1, 401))
_X_SCHEME = {
    'type': 'TIME_BASED', 'periodMs': 30000,
    'signalOptions': {str(s): {'maxSampleCount': 1000} for s in _X_SIGS},
}

# A (old assignment content): 30 signals × buffer 1000, IDs 401..430
_A_SIGS = list(range(401, 431))
_A_SCHEME = {
    'type': 'TIME_BASED', 'periodMs': 30000,
    'signalOptions': {str(s): {'maxSampleCount': 1000} for s in _A_SIGS},
}

# B (new content): 10 signals × buffer 1000, IDs 431..440
_B_SIGS = list(range(431, 441))
_B_SCHEME = {
    'type': 'TIME_BASED', 'periodMs': 30000,
    'signalOptions': {str(s): {'maxSampleCount': 1000} for s in _B_SIGS},
}

_ALL_EXCL_SIGS = _X_SIGS + _A_SIGS + _B_SIGS


class TestNameExclusionEdit(unittest.TestCase):
    """W3 M-NAME-EXCL: editing a template does not double-count the existing assignment row.

    With the exclusion: other entries = [X]; check = X + B = 19,680,000 B < limit → 200.
    Without exclusion: other entries = [X, A]; check = X + A + B = 21,120,000 B > limit → 400.

    Mutant M-NAME-EXCL: drop `if rname == campaign_name: continue` in _other_entries →
        test_name_exclusion_prevents_double_edit_refusal fails (returns 400 instead of 200).
    """

    def setUp(self):
        import campaign_validation as _cv
        # Template row + assignment row A for VIN1 + X row for VIN1.
        rows = [
            # Template (campaignId == campaignName for template lookup).
            _row(_NAME_EXCL_EDIT, _NAME_EXCL_EDIT, 'template', 'ACTIVE', _A_SCHEME, signals=_A_SIGS),
            # Assignment row (the old A content).
            _row(f'{_NAME_EXCL_EDIT}-{VIN1}', _NAME_EXCL_EDIT, f'vehicle:{VIN1}', 'RUNNING',
                 _A_SCHEME, signals=_A_SIGS),
            # Unrelated row X filling up most of VIN1's memory.
            _row(f'{_NAME_EXCL_X}-{VIN1}', _NAME_EXCL_X, f'vehicle:{VIN1}', 'RUNNING',
                 _X_SCHEME, signals=_X_SIGS),
        ]
        self.table = FakeCampaigns(rows)
        self._patches = [
            patch.object(api, 'campaigns_table', self.table),
            patch.object(api, 'signal_catalog_table', _catalog_n(_ALL_EXCL_SIGS)),
            patch.object(api, 'decoder_table', _decoder_n(_ALL_EXCL_SIGS)),
            patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'),
            patch.object(_cv, '_AGENT_CFG', AGENT_CFG),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def test_name_exclusion_prevents_double_edit_refusal(self):
        """Edit template A→B: X+B < limit; X+A+B > limit; exclusion ensures X+B is checked."""
        # Verify numbers: X=19,200,000; A=1,440,000; B=480,000; limit=20,971,520.
        # X+B=19,680,000 (passes); X+A+B=21,120,000 (would refuse without exclusion).
        resp = api.update_campaign({
            'httpMethod': 'PUT',
            'path': '/api/v1/campaigns',
            'queryStringParameters': {},
            'body': json.dumps({
                'campaignId': _NAME_EXCL_EDIT,
                'collectionScheme': _B_SCHEME,
                'signalsToCollect': _B_SIGS,
            }),
            'requestContext': {
                'authorizer': {'claims': {'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': 'connected-services', 'sub': 't'}}
            },
        })
        status, body = resp['statusCode'], json.loads(resp['body'])
        self.assertEqual(status, 200, body)


# ---------------------------------------------------------------------------
# W3: _valid_body dead asserts extracted into a real test
# (The assertions after `return` in TestEstimateEndpoint._valid_body never ran.)
# ---------------------------------------------------------------------------

class TestEstimateResponseShape(unittest.TestCase):
    """W3: _valid_body in TestEstimateEndpoint had response-shape assertions after return.

    Those assertions never ran; this test makes them real.

    Mutant: remove one of the assertIn checks → this test fails.
    """

    def setUp(self):
        import campaign_validation as _cv
        self.table = _ReadOnlyFakeCampaigns([])
        self._patches = [
            patch.object(api, 'campaigns_table', self.table),
            patch.object(api, 'signal_catalog_table', _catalog()),
            patch.object(api, 'decoder_table', _decoder()),
            patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'),
            patch.object(_cv, '_AGENT_CFG', AGENT_CFG),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def test_estimate_response_shape(self):
        """All top-level keys and nested keys are present in a valid estimate response."""
        body = {
            'campaignName': _EST_NAME,
            'collectionScheme': _scheme_with_buffers(1),
            'signalsToCollect': [1, 2],
        }
        resp = api.estimate_campaign(_estimate_event(body))
        status, rbody = resp['statusCode'], json.loads(resp['body'])
        self.assertEqual(status, 200, rbody)
        self.assertIn('lakeEnabled', rbody, rbody)
        self.assertIn('sampleBufferCap', rbody, rbody)
        self.assertIn('campaign', rbody, rbody)
        self.assertIn('estimate', rbody['campaign'], rbody)
        self.assertIn('refusals', rbody['campaign'], rbody)
        self.assertIn('warnings', rbody['campaign'], rbody)
        self.assertIn('cars', rbody, rbody)
        self.assertIn('refusals', rbody, rbody)
        self.assertEqual(rbody['cars'], [], rbody)


# ---------------------------------------------------------------------------
# W3: M-ESTIMATE-NO-OTHERS — per-VIN estimate includes the car's other rows
#
# Numbers (same arithmetic):
#   VIN1 existing rows: 16 × 9 × 3000 × 48 = 20,736,000 B
#   New campaign: 9 × 3000 × 48             =  1,296,000 B
#   Total:                                    22,032,000 B > 20,971,520 B → SAMPLE_MEMORY_OVER_FWE_LIMIT
#
# Mutant M-ESTIMATE-NO-OTHERS: the per-VIN estimate ignores the car's other RUNNING rows
#   (~2459 in estimate_campaign) → no refusal for VIN1 → test fails.
# ---------------------------------------------------------------------------


class TestEstimateWithOtherRows(unittest.TestCase):
    """W3 M-ESTIMATE-NO-OTHERS: per-VIN estimate in /estimate includes other RUNNING rows."""

    def setUp(self):
        import campaign_validation as _cv
        self.table = _ReadOnlyFakeCampaigns([])
        self._patches = [
            patch.object(api, 'campaigns_table', self.table),
            patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'),
            patch.object(_cv, '_AGENT_CFG', AGENT_CFG),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def _add_fill_rows(self):
        for k in range(16):
            ids = list(range(1 + 9 * k, 10 + 9 * k))
            scheme = {'type': 'TIME_BASED', 'periodMs': 30000,
                      'signalOptions': {str(i): {'maxSampleCount': 3000} for i in ids}}
            r = _row(f'cms-fleet-telemetry-fill-{k}-{VIN1}', f'cms-fleet-telemetry-fill-{k}',
                     f'vehicle:{VIN1}', 'RUNNING', scheme, signals=ids)
            self.table.rows[r['campaignId']] = r

    def test_estimate_per_vin_includes_other_rows(self):
        """VIN1's other rows push the total over 20 MiB; estimate reports the refusal.

        Numbers: 16 × 9 × 3000 × 48 = 20,736,000 B + 9 × 3000 × 48 = 1,296,000 B
        → 22,032,000 B > 20,971,520 B.
        aggregate.fwe_sample_memory_bytes must equal 22,032,000.
        """
        self._add_fill_rows()
        new_ids = list(range(145, 154))
        body = {
            'campaignName': 'cms-fleet-telemetry-est-others',
            'collectionScheme': {
                'type': 'TIME_BASED', 'periodMs': 30000,
                'signalOptions': {str(i): {'maxSampleCount': 3000} for i in new_ids},
            },
            'signalsToCollect': new_ids,
            'vins': [VIN1],
        }
        with patch.object(api, 'signal_catalog_table', _catalog_with_signals(list(range(1, 200)))), \
             patch.object(api, 'decoder_table', _decoder_with_signals(list(range(1, 200)))):
            resp = api.estimate_campaign(_estimate_event(body))
        status, rbody = resp['statusCode'], json.loads(resp['body'])
        self.assertEqual(status, 200, rbody)
        cars = rbody.get('cars', [])
        self.assertEqual(len(cars), 1, rbody)
        car = cars[0]
        self.assertEqual(car['vin'], VIN1, car)
        car_codes = [r['code'] for r in car.get('refusals', [])]
        self.assertIn('SAMPLE_MEMORY_OVER_FWE_LIMIT', car_codes, car)
        # Exact memory: (16 × 9 + 9) × 3000 × 48 = 153 × 3000 × 48 = 22,032,000 B.
        self.assertEqual(car['aggregate']['fwe_sample_memory_bytes'], 22_032_000, car)


# ---------------------------------------------------------------------------
# Suggestion 2: skip-and-log for unreadable rows in _buffer_cap_errors_for_cars
#
# A RUNNING row on VIN1 with TIME_BASED but no periodMs (upload_interval_s = 0)
# would cause _fce.estimate to raise ValueError.  The fix skips it with one
# WARNING log line (campaign name only) and continues the per-car check.
#
# Mutant MUTANT-SKIP-LOG: re-raise instead of warning → assignment returns 500.
# ---------------------------------------------------------------------------

_NAME_UNREADABLE = 'cms-fleet-telemetry-unreadable'
_NAME_SKIP_ASSIGN = 'cms-fleet-telemetry-skip-assign'


class TestSkipUnreadableRow(_Base):
    """Suggestion 2: a stored RUNNING row that the estimator can't read is skipped + logged.

    This class tests the upload_interval_s <= 0 path (TIME_BASED with no periodMs).
    The try/except path (non-integer signal ID) is tested in TestSkipNonIntegerSignalId.

    Mutant for this class: re-raise in the ui <= 0 branch (remove the second warning+continue
    block in _other_entries) → test_unreadable_row_skipped_not_500 returns 500.
    """

    rows = [
        # Unreadable: TIME_BASED with no periodMs → upload_interval_s=0 → skipped in _other_entries
        # (uses signal 3 so catalog/decoder for the new campaign only need signals 1 and 2).
        _row(f'{_NAME_UNREADABLE}-{VIN1}', _NAME_UNREADABLE, f'vehicle:{VIN1}', 'RUNNING',
             {'type': 'TIME_BASED', 'signalOptions': {'3': {'maxSampleCount': 2}}},
             signals=[3]),
        # Template for the campaign being assigned.
        _row(_NAME_SKIP_ASSIGN, _NAME_SKIP_ASSIGN, 'template', 'ACTIVE',
             _scheme_with_buffers(2), signals=[1, 2]),
    ]

    # Must-succeed: assigning to VIN1 (which has an unreadable row) succeeds; row skipped.
    def test_unreadable_row_skipped_not_500(self):
        """The unreadable row is skipped with a WARNING; the assignment proceeds normally."""
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'), \
             self.assertLogs('data_processing_api', level='WARNING') as log_ctx:
            status, body = self.call(api.assign_campaign, 'POST', '/api/v1/campaigns/assign',
                                     {'campaignName': _NAME_SKIP_ASSIGN, 'vehicles': [VIN1]})
        self.assertEqual(status, 200, body)
        # Exactly one WARNING, containing the campaign name but NOT the VIN.
        warnings = [line for line in log_ctx.output if 'WARNING' in line]
        self.assertEqual(len(warnings), 1, log_ctx.output)
        self.assertIn(_NAME_UNREADABLE, warnings[0], warnings[0])
        self.assertNotIn(VIN1, warnings[0], warnings[0])


# ---------------------------------------------------------------------------
# Suggestion 3: per-car pass returns only SAMPLE_MEMORY_OVER_FWE_LIMIT
#
# An existing RUNNING row with maxSampleCount > cap (a row written past the API
# or before the cap was lowered) would cause the per-car estimate to report
# SAMPLE_BUFFER_OVER_CAP.  That refusal is NOT the per-car pass's job (it
# belongs to the campaign-alone check) and must not block unrelated writes.
#
# Setup: VIN1 has an existing row with 2 signals × buffer 5000 (> cap 3000).
#   Memory: 2 × 5000 × 48 = 480,000 B — well under 20 MiB.
#   The per-car estimate would return SAMPLE_BUFFER_OVER_CAP for that row.
#
# Mutant MUTANT-PERCAR-ALL-CODES: return all non-MULTI_SAMPLE refusals (remove
#   the `if code != 'SAMPLE_MEMORY_OVER_FWE_LIMIT': continue` filter) →
#   test_percar_pass_does_not_return_buffer_over_cap fails (SAMPLE_BUFFER_OVER_CAP
#   blocks the assignment).
# ---------------------------------------------------------------------------

_NAME_OVERCAP_ROW = 'cms-fleet-telemetry-overcap-row'
_NAME_PERCAR_FILTER = 'cms-fleet-telemetry-percar-filter'


class TestPerCarOnlySampleMemoryRefusal(_Base):
    """Suggestion 3: per-car pass returns only SAMPLE_MEMORY_OVER_FWE_LIMIT.

    Mutant MUTANT-PERCAR-ALL-CODES: return all non-MULTI_SAMPLE refusals in _check →
        test_percar_pass_does_not_return_buffer_over_cap fails.
    """

    rows = [
        # Existing row with buffer 5000 (over the 3000 cap but tiny memory: 2×5000×48=480,000 B).
        _row(f'{_NAME_OVERCAP_ROW}-{VIN1}', _NAME_OVERCAP_ROW, f'vehicle:{VIN1}', 'RUNNING',
             {'type': 'TIME_BASED', 'periodMs': 30000,
              'signalOptions': {'1': {'maxSampleCount': 5000}, '2': {'maxSampleCount': 5000}}},
             signals=[1, 2]),
        # Template for the new campaign: signals=[1, 2], buffer=2 (matches _catalog/_decoder).
        _row(_NAME_PERCAR_FILTER, _NAME_PERCAR_FILTER, 'template', 'ACTIVE',
             _scheme_with_buffers(2), signals=[1, 2]),
    ]

    # Must-succeed: assigning to VIN1 (which has an over-cap row) must succeed.
    def test_percar_pass_does_not_return_buffer_over_cap(self):
        """SAMPLE_BUFFER_OVER_CAP from an unrelated existing row must not block this write."""
        with patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'):
            status, body = self.call(api.assign_campaign, 'POST', '/api/v1/campaigns/assign',
                                     {'campaignName': _NAME_PERCAR_FILTER, 'vehicles': [VIN1]})
        self.assertEqual(status, 200, body)
        self.assertTrue(len(self.table.writes) >= 1)

# ---------------------------------------------------------------------------
# C2: template edit with vehicle: assignment where the car is over the FWE
#     sample memory limit (M-TMPL-NO-VINS)
#
# A template with a RUNNING vehicle:{VIN1} assignment; VIN1 is filled to
# 20,736,000 B by other RUNNING rows; the edit adds 1,296,000 B.
#
# Numbers (same as test_per_car_memory_refusal_names_car):
#   16 fill rows × 9 distinct signals × buffer 3000 × 48 B = 20,736,000 B
#   Edit: 9 signals × buffer 3000 × 48 B                  =  1,296,000 B
#   Total on VIN1:                                           22,032,000 B > 20,971,520 B (limit)
#   Alone (VIN2, no fill rows):                              1,296,000 B < limit
#
# Mutant M-TMPL-NO-VINS: template edit passes vins=() to _buffer_cap_errors_for_cars
#   → vehicle: cars are never checked → test_template_edit_vehicle_vin_refusal_names_vin1
#     fails (200 returned instead of 400).
# ---------------------------------------------------------------------------

_NAME_TMPL_VIN = 'cms-fleet-telemetry-tmplvin'
_TMPL_VIN_NEW_IDS = list(range(145, 154))  # 9 signals × buffer 3000 = 1,296,000 B


class TestTemplateEditVehicleVin(unittest.TestCase):
    """C2: template edit is refused when a RUNNING vehicle: car is over the FWE memory limit.

    Numbers:
      16 RUNNING fill rows × 9 signals × buffer 3000 × 48 B = 20,736,000 B on VIN1
      Edit adds 9 signals × buffer 3000 × 48 B              =  1,296,000 B
      Total:                                                   22,032,000 B > 20,971,520 B

    Control leg first: same edit with VIN2 assignment only (no fill rows) → 200.

    Mutant M-TMPL-NO-VINS: template edit passes vins=() to _buffer_cap_errors_for_cars →
        test_template_edit_vehicle_vin_refusal_names_vin1 fails (car not checked, 200 returned).
    """

    def setUp(self):
        import campaign_validation as _cv
        self.table = FakeCampaigns([])
        self._patches = [
            patch.object(api, 'campaigns_table', self.table),
            patch.object(api, '_resolve_vin_to_vehicle_id', lambda vin: f'veh-{vin}'),
            patch.object(_cv, '_AGENT_CFG', AGENT_CFG),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def _add_fill_rows(self, vin):
        """Add 16 RUNNING fill rows on vin totalling 20,736,000 B."""
        for k in range(16):
            ids = list(range(1 + 9 * k, 10 + 9 * k))
            scheme = {'type': 'TIME_BASED', 'periodMs': 30000,
                      'signalOptions': {str(i): {'maxSampleCount': 3000} for i in ids}}
            r = _row(f'cms-fleet-telemetry-fill-{k}-{vin}', f'cms-fleet-telemetry-fill-{k}',
                     f'vehicle:{vin}', 'RUNNING', scheme, signals=ids)
            self.table.rows[r['campaignId']] = r

    def _setup_template_with_vehicle(self, vin):
        """Add template + RUNNING vehicle: assignment row for vin."""
        new_scheme = {'type': 'TIME_BASED', 'periodMs': 30000,
                      'signalOptions': {str(i): {'maxSampleCount': 3000} for i in _TMPL_VIN_NEW_IDS}}
        self.table.rows[_NAME_TMPL_VIN] = _row(
            _NAME_TMPL_VIN, _NAME_TMPL_VIN, 'template', 'ACTIVE',
            new_scheme, signals=_TMPL_VIN_NEW_IDS)
        self.table.rows[f'{_NAME_TMPL_VIN}-{vin}'] = _row(
            f'{_NAME_TMPL_VIN}-{vin}', _NAME_TMPL_VIN, f'vehicle:{vin}',
            'RUNNING', _scheme_buf1(), signals=[1])

    def _edit_call(self):
        new_scheme = {'type': 'TIME_BASED', 'periodMs': 30000,
                      'signalOptions': {str(i): {'maxSampleCount': 3000} for i in _TMPL_VIN_NEW_IDS}}
        all_sigs = list(range(1, 200))
        with patch.object(api, 'signal_catalog_table', _catalog_with_signals(all_sigs)), \
             patch.object(api, 'decoder_table', _decoder_with_signals(all_sigs)), \
             patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'):
            resp = api.update_campaign({
                'httpMethod': 'PUT',
                'path': '/api/v1/campaigns',
                'queryStringParameters': {},
                'body': json.dumps({
                    'campaignId': _NAME_TMPL_VIN,
                    'collectionScheme': new_scheme,
                    'signalsToCollect': _TMPL_VIN_NEW_IDS,
                }),
                'requestContext': {
                    'authorizer': {'claims': {'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': 'connected-services', 'sub': 't'}}
                },
            })
        return resp['statusCode'], json.loads(resp['body'])

    # Must-succeed: VIN2 assignment, no fill rows → 1,296,000 B alone < limit → 200.
    def test_template_edit_vehicle_vin_ok_vin2(self):
        """Control leg: VIN2 has no other rows; edit to 9 × 3000 × 48 = 1,296,000 B passes."""
        self._setup_template_with_vehicle(VIN2)
        status, body = self._edit_call()
        self.assertEqual(status, 200, body)
        self.assertTrue(len(self.table.writes) >= 1)

    # Refusal: VIN1 has fill rows totalling 20,736,000 B; edit adds 1,296,000 B.
    def test_template_edit_vehicle_vin_refusal_names_vin1(self):
        """VIN1 is full; edit adds 1,296,000 B → 22,032,000 B > 20,971,520 B → 400.

        Numbers: 16 × 9 × 3000 × 48 = 20,736,000 B + 9 × 3000 × 48 = 1,296,000 B
        → 22,032,000 B > 20,971,520 B (20 MiB).
        Control leg (VIN2, no fill rows): test_template_edit_vehicle_vin_ok_vin2.
        Mutant M-TMPL-NO-VINS: template edit passes vins=() to _buffer_cap_errors_for_cars →
            this test fails (VIN1 not checked, 200 returned instead of 400).
        """
        self._add_fill_rows(VIN1)
        self._setup_template_with_vehicle(VIN1)
        status, body = self._edit_call()
        self.assertEqual(status, 400, body)
        errors = body.get('errors', [])
        self.assertEqual([e['code'] for e in errors], ['SAMPLE_MEMORY_OVER_FWE_LIMIT'], errors)
        self.assertIn(VIN1, errors[0]['message'], errors)
        self.assertEqual(self.table.writes, [], 'refused template edit must not write')


# ---------------------------------------------------------------------------
# Skip-and-log: a RUNNING row with a non-integer signal ID is skipped
# (write succeeds, one WARNING log) on a buffered write AND on /estimate.
#
# A non-integer signal ID in signalsToCollect causes campaign_options.estimator_groups
# to raise ValueError (int(sig_id) fails).  The try/except in _other_entries
# (data_processing_api._buffer_cap_errors_for_cars) and in estimate_campaign
# catches this and emits a WARNING instead of propagating the exception.
#
# Mutant M-SKIP-TRY: remove the try/except from _buffer_cap_errors_for_cars._other_entries →
#     test_noninteger_signal_id_skipped_on_assign returns 500 instead of 200.
# Mutant M-ESTIMATE-NO-SKIP: remove the try/except from estimate_campaign's per-VIN loop →
#     test_noninteger_signal_id_skipped_on_estimate returns 500 instead of 200.
# ---------------------------------------------------------------------------

_NAME_NONINT_ROW = 'cms-fleet-telemetry-nonint-row'
_NAME_NONINT_ASSIGN = 'cms-fleet-telemetry-nonint-assign'


class TestSkipNonIntegerSignalId(unittest.TestCase):
    """Skip-and-log: a RUNNING row with a non-integer signal ID is skipped with one WARNING.

    The existing TestSkipUnreadableRow tests the upload_interval_s <= 0 branch; this
    class tests the try/except branch triggered by a non-integer signal ID.

    Mutant M-SKIP-TRY: remove try/except in _buffer_cap_errors_for_cars._other_entries →
        test_noninteger_signal_id_skipped_on_assign returns 500.
    Mutant M-ESTIMATE-NO-SKIP: remove try/except in estimate_campaign per-VIN loop →
        test_noninteger_signal_id_skipped_on_estimate returns 500.
    """

    # Row whose signalsToCollect contains a non-integer ID ('xyz').
    # estimator_groups does int(sig_id) → raises ValueError → caught by try/except.
    _nonint_row = {
        'campaignId': f'{_NAME_NONINT_ROW}-{VIN1}',
        'campaignName': _NAME_NONINT_ROW,
        'targetArn': f'vehicle:{VIN1}',
        'status': 'RUNNING',
        'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 30000,
                             'signalOptions': {'xyz': {'maxSampleCount': 2}}},
        'signalsToCollect': ['xyz'],
        'owner': 'platform',
    }

    def setUp(self):
        import campaign_validation as _cv
        rows = [
            # The unreadable row on VIN1.
            self._nonint_row,
            # Template for the campaign being assigned or estimated (uses signal 1 and 2).
            _row(_NAME_NONINT_ASSIGN, _NAME_NONINT_ASSIGN, 'template', 'ACTIVE',
                 _scheme_with_buffers(2), signals=[1, 2]),
        ]
        self.table = FakeCampaigns(rows)
        self._patches = [
            patch.object(api, 'campaigns_table', self.table),
            patch.object(api, 'signal_catalog_table', _catalog()),
            patch.object(api, 'decoder_table', _decoder()),
            patch.object(api, '_resolve_vin_to_vehicle_id', lambda vin: f'veh-{vin}'),
            patch.object(api, '_FWE_LAKE_ENABLED_ENV', 'true'),
            patch.object(_cv, '_AGENT_CFG', AGENT_CFG),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def test_noninteger_signal_id_skipped_on_assign(self):
        """Buffered assign to VIN1 (non-integer signal ID row present) succeeds; one WARNING logged.

        Mutant M-SKIP-TRY: remove try/except in _buffer_cap_errors_for_cars._other_entries →
            ValueError propagates → 500.
        """
        with self.assertLogs('data_processing_api', level='WARNING') as log_ctx:
            resp = api.assign_campaign(_event(
                'POST', '/api/v1/campaigns/assign',
                {'campaignName': _NAME_NONINT_ASSIGN, 'vehicles': [VIN1]},
            ))
        status, body = resp['statusCode'], json.loads(resp['body'])
        self.assertEqual(status, 200, body)
        warnings = [line for line in log_ctx.output if 'WARNING' in line]
        self.assertEqual(len(warnings), 1, log_ctx.output)
        self.assertIn(_NAME_NONINT_ROW, warnings[0], warnings[0])

    def test_noninteger_signal_id_skipped_on_estimate(self):
        """POST /campaigns/estimate with VIN1 (non-integer signal ID row present) → 200; one WARNING.

        Mutant M-ESTIMATE-NO-SKIP: remove try/except in estimate_campaign per-VIN loop →
            ValueError propagates → 500.
        """
        body = {
            'campaignName': _NAME_NONINT_ASSIGN,
            'collectionScheme': _scheme_with_buffers(2),
            'signalsToCollect': [1, 2],
            'vins': [VIN1],
        }
        with self.assertLogs('data_processing_api', level='WARNING') as log_ctx:
            resp = api.estimate_campaign(_estimate_event(body))
        status, rbody = resp['statusCode'], json.loads(resp['body'])
        self.assertEqual(status, 200, rbody)
        warnings = [line for line in log_ctx.output if 'WARNING' in line]
        self.assertEqual(len(warnings), 1, log_ctx.output)
        self.assertIn(_NAME_NONINT_ROW, warnings[0], warnings[0])



# ---------------------------------------------------------------------------
# Retire CMS-FLEET-MODEL T6.2c, mutant M4 (spec 2026-12-07-retire-cms-fleet-model D4 "Legacy decoderManifestId"):
# estimate with decoderManifestId cms-fleet-v3 → 400 MANIFEST_ID_UNSUPPORTED naming restrictToDecoderManifest, no
# deprecated note; the read-only campaigns fake raises on any write. RED until T7.4b.
# ---------------------------------------------------------------------------

class TestRetireEstimateLegacyManifestIdRefused(unittest.TestCase):

    setUp = TestEstimateEndpoint.setUp
    tearDown = TestEstimateEndpoint.tearDown
    _call = TestEstimateEndpoint._call

    def _body_with(self, **kw):
        return {'campaignName': _EST_NAME, 'collectionScheme': _scheme_with_buffers(1),
                'signalsToCollect': [1, 2], **kw}

    def test_retire_estimate_cms_fleet_v3_refused(self):
        status, resp = self._call(self._body_with(decoderManifestId='cms-fleet-v3'))
        self.assertEqual(status, 400, resp)
        errs = resp.get('errors', [])
        self.assertIn('MANIFEST_ID_UNSUPPORTED', [e.get('code') for e in errs], resp)
        self.assertTrue(any('restrictToDecoderManifest' in e.get('message', '') for e in errs), resp)
        self.assertNotIn('deprecated', resp)

    def test_retire_estimate_control_without_field_ok(self):
        status, resp = self._call(self._body_with())
        self.assertEqual(status, 200, resp)


# prompt 302: connected-services grants need a CS-portal ID token; claims above carry its aud.
import os as _p302_os  # noqa: E402
from unittest.mock import patch as _p302_patch  # noqa: E402

_CS_PORTAL_ENV = _p302_patch.dict(_p302_os.environ, {'CS_PORTAL_CLIENT_ID': 'cs-portal-client-test'})


def setUpModule():
    _CS_PORTAL_ENV.start()


def tearDownModule():
    _CS_PORTAL_ENV.stop()
