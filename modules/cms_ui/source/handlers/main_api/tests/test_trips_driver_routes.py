# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Driver trip routes (cms-adp-convergence-stage2 task 2.2, driver part).

- ``GET /api/v1/trips?driverId=``: one query on ``driverId-index``, newest first,
  ``Limit`` = the page size, and a cursor that is the query's LastEvaluatedKey,
  refused when it names another driver.
- ``GET /api/v1/drivers/{driverId}/trips``: a scoped caller is refused when the
  driver has no row or no ``fleetId``
  (issues/2026-10-07-driver-trips-route-skips-scope-without-driver-row).

Every refusal test sends the authorized request first and asserts it reads trips.
Reuses the harness of ``test_trips_routes_scale.py`` (same fakes, AWS stripped).
"""
from __future__ import annotations

import json
from decimal import Decimal

from test_trips_routes_scale import (  # noqa: F401  (_env is an autouse fixture)
    _CallRecord,
    _Tables,
    _admin_event,
    _env,
    _operator_event,
    _run,
)

_LEK = {'tripId': 'TRIP-9', 'driverId': 'DRV-001', 'startTime': Decimal('1700000000000')}


class _DriverTrips(_CallRecord):
    """Trips fake: the first page carries a LastEvaluatedKey, a page asked for
    with ExclusiveStartKey is the last (the driver tab reads to the end)."""

    def query(self, **kw):
        self.query_calls.append(kw)
        if len(self.query_calls) > 5:
            raise AssertionError('runaway paging loop')
        page = {'Items': [{'tripId': 'TRIP-9', 'vehicleId': 'VEH-T-001',
                           'driverId': 'DRV-001', 'startTime': Decimal('1700000000000')}]}
        if 'ExclusiveStartKey' not in kw:
            page['LastEvaluatedKey'] = dict(_LEK)
        return page


def _tables(driver_row=None):
    tables = _Tables()
    tables.trips = _DriverTrips('trs-trips')
    tables._by_name['trs-trips'] = tables.trips
    row = {'driverId': 'DRV-001', 'fleetId': 'FLEET-T'} if driver_row is None else driver_row
    def _recording_get_item(**kw):
        tables.drivers.get_item_calls.append(kw)
        return {'Item': row} if row else {}
    tables.drivers.get_item = _recording_get_item
    return tables


def _driver_list(tables, qs, event=_operator_event):
    resp = _run(event('/api/v1/trips', qs=qs), tables)
    return resp['statusCode'], json.loads(resp['body'])


# ── /api/v1/trips?driverId= ─────────────────────────────────────────────────

def test_query_shape_newest_first_with_page_limit():
    tables = _tables()
    status, body = _driver_list(tables, {'driverId': 'DRV-001', 'limit': '25'})
    assert status == 200, body
    assert not tables.trips.scan_calls
    (call,) = tables.trips.query_calls
    assert call['IndexName'] == 'driverId-index'
    assert call['KeyConditionExpression'] == 'driverId = :driverId'
    assert call['ExpressionAttributeValues'] == {':driverId': 'DRV-001'}
    assert call['ScanIndexForward'] is False
    assert call['Limit'] == 25
    assert 'ExclusiveStartKey' not in call
    assert [t['tripId'] for t in body['trips']] == ['TRIP-9']


def test_cursor_round_trip():
    tables = _tables()
    status, body = _driver_list(tables, {'driverId': 'DRV-001'})
    assert status == 200 and body['hasMore'] is True, body
    assert json.loads(body['lastKey']) == {'tripId': 'TRIP-9', 'driverId': 'DRV-001',
                                           'startTime': 1700000000000}
    tables2 = _tables()
    status2, body2 = _driver_list(tables2, {'driverId': 'DRV-001', 'last_key': body['lastKey']})
    assert status2 == 200
    assert tables2.trips.query_calls[0]['ExclusiveStartKey'] == {
        'tripId': 'TRIP-9', 'driverId': 'DRV-001', 'startTime': 1700000000000}
    # Page 2 is the last page: hasMore must be False and no cursor returned.
    # Catches mutant M5 (hasMore always True).
    assert body2['hasMore'] is False
    assert body2['lastKey'] is None


def test_cursor_for_another_driver_is_refused():
    # Control: the same cursor for its own driver is accepted.
    own = json.dumps({'tripId': 'TRIP-9', 'driverId': 'DRV-001', 'startTime': 1})
    tables = _tables()
    assert _driver_list(tables, {'driverId': 'DRV-001', 'last_key': own})[0] == 200
    assert tables.trips.query_calls
    # Variant: a cursor naming DRV-OTHER, replayed under the authorized DRV-001.
    other = json.dumps({'tripId': 'TRIP-9', 'driverId': 'DRV-OTHER', 'startTime': 1})
    tables = _tables()
    status, body = _driver_list(tables, {'driverId': 'DRV-001', 'last_key': other})
    assert status == 400, body
    assert 'another driver' in body['error']
    assert not tables.trips.query_calls and not tables.trips.scan_calls


def test_malformed_cursor_is_400_and_reads_nothing():
    for bad in ('not-json', '[]', json.dumps({'tripId': 'T'}),
                json.dumps({'tripId': 'T', 'driverId': 'DRV-001', 'startTime': '1'})):
        tables = _tables()
        status, _ = _driver_list(tables, {'driverId': 'DRV-001', 'last_key': bad})
        assert status == 400, bad
        assert not tables.trips.query_calls, bad


def test_scoped_caller_on_driver_without_row_is_refused():
    tables = _tables()
    assert _driver_list(tables, {'driverId': 'DRV-001'})[0] == 200  # control
    tables = _tables(driver_row={})
    status, _ = _driver_list(tables, {'driverId': 'DRV-001'})
    assert status == 403
    assert not tables.trips.query_calls and not tables.trips.scan_calls


def test_unscoped_caller_needs_no_driver_row():
    tables = _tables(driver_row={})
    status, body = _driver_list(tables, {'driverId': 'DRV-001'}, event=_admin_event)
    assert status == 200, body
    assert tables.trips.query_calls[0]['IndexName'] == 'driverId-index'


# ── /api/v1/drivers/{driverId}/trips ────────────────────────────────────────

def _driver_tab(tables, driver_id='DRV-001'):
    resp = _run(_operator_event(f'/api/v1/drivers/{driver_id}/trips'), tables)
    return resp['statusCode']


def test_driver_tab_refuses_driver_without_row():
    tables = _tables()
    assert _driver_tab(tables) == 200  # control: driver row in the caller's fleet
    assert tables.trips.query_calls
    tables = _tables(driver_row={})
    assert _driver_tab(tables) == 403
    assert not tables.trips.query_calls and not tables.trips.scan_calls


def test_driver_tab_refuses_driver_without_fleet():
    # Control: driver with fleet is allowed.
    tables = _tables()
    assert _driver_tab(tables) == 200
    assert tables.trips.query_calls
    # Variant: driver row lacks fleetId → 403.
    tables = _tables(driver_row={'driverId': 'DRV-001'})
    assert _driver_tab(tables) == 403
    assert not tables.trips.query_calls and not tables.trips.scan_calls


def test_driver_tab_refuses_driver_in_another_fleet():
    # Control: driver in caller's fleet is allowed.
    tables = _tables()
    assert _driver_tab(tables) == 200
    assert tables.trips.query_calls
    # Variant: driver in another fleet → 403.
    tables = _tables(driver_row={'driverId': 'DRV-001', 'fleetId': 'FLEET-OTHER'})
    assert _driver_tab(tables) == 403
    assert not tables.trips.query_calls and not tables.trips.scan_calls


# ── /api/v1/trips?driverId= with empty value ────────────────────────────────

def test_empty_driver_id_is_400():
    """?driverId= with an empty value is a 400 before any read (S8).

    N3: check moved after the scoped driver-row read → 500 live, not 400.
    The recording _tables() wrapper lets us assert no get_item ran.
    """
    tables = _tables()
    status, body = _driver_list(tables, {'driverId': ''})
    assert status == 400, body
    assert not tables.trips.query_calls and not tables.trips.scan_calls
    assert not tables.drivers.get_item_calls, 'no driver-row read before the 400'
    # An unscoped caller too: its empty value would reach the index query
    # (cycle 3 area B S1, mutant P2).
    tables_a = _tables()
    status_a, body_a = _driver_list(tables_a, {'driverId': ''}, event=_admin_event)
    assert status_a == 400, body_a
    assert not tables_a.trips.query_calls and not tables_a.trips.scan_calls
    # control: non-empty driver id is accepted
    tables2 = _tables()
    status2, _ = _driver_list(tables2, {'driverId': 'DRV-001'})
    assert status2 == 200
    assert tables2.trips.query_calls
