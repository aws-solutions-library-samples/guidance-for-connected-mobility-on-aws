# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Paging for GET /api/v1/trips (the fleet-wide list, no ``driverId``).

issues/2026-10-04-trips-list-no-fleet-scope/

The route decides scope (which fleets or vehicle a caller may read, and which
vehicle rows a scoped caller's trips must belong to); this module pages trips and
parses and builds the cursors. Three kinds of page, each with its own cursor:

- **One vehicle** (``newest_first_page`` over one vehicle id): queries on
  ``vehicleId-startTime-index``, newest first. Seek cursor ``{"t": startTime,
  "id": tripId}`` of the last trip RETURNED; the next page seeks strictly past it.
- **One fleet** (``single_fleet_page``): a scoped caller holding exactly one
  fleet. One query on ``fleetId-startTime-index`` per request; the cursor is that
  query's ``LastEvaluatedKey`` ``{"tripId", "fleetId", "startTime"}`` and must
  name the caller's fleet.
- **Several fleets** (``fleets_newest_first_page``): a scoped caller holding
  several fleets, and unscoped callers over every fleet in the fleets table. A
  seek merge with one partition per fleet, the per-vehicle merge's algorithm, and
  the same ``{"t", "id"}`` cursor. A cursor carries no fleet or vehicle id, so it
  cannot widen the set the route recomputes from claims on every request.

A malformed cursor raises ``ValueError``; the route answers 400.

The fleet index holds only trips stamped with ``fleetId`` when written (the trip
writers stamp it from the vehicle row; a move restamps; ADP stage 2 task S6). A
stamp can be stale (a move that skipped the restamp), so for scoped callers the
route keeps only trips whose ``vehicleId`` is a vehicle row in their fleets.
"""
from __future__ import annotations

import json

TRIPS_BY_VEHICLE_INDEX = 'vehicleId-startTime-index'
TRIPS_BY_FLEET_INDEX = 'fleetId-startTime-index'
# Queries one fleet's partition may make for one page of the merge. Ordinary data
# needs one; only many stale stamps (rows the vehicle-row filter drops) read deeper.
MAX_FLEET_PARTITION_CALLS = 32
DEFAULT_LIMIT = 50
MAX_LIMIT = 500
_MAX_QUERY_LIMIT = 1000  # DynamoDB caps a page at 1 MB anyway; keep each call small
_MAX_ID_LEN = 512
# startTime is epoch milliseconds; 10**15 is the year 33658. A larger cursor value
# would only fail later in DynamoDB's number validation (38 digits) as a 500.
_MAX_START_TIME = 10 ** 15


def parse_limit(raw, default=DEFAULT_LIMIT, maximum=MAX_LIMIT):
    """``?limit=`` as an int clamped to [1, maximum]. Non-integers raise ValueError."""
    if raw is None or raw == '':
        return default
    value = int(str(raw).strip())  # ValueError for 'abc', '1.5'
    return max(1, min(value, maximum))


def _load_cursor(raw):
    if raw is None or raw == '':
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        raise ValueError('cursor is not valid JSON')
    if not isinstance(value, dict):
        raise ValueError('cursor must be an object')
    return value


def _valid_id(value):
    return isinstance(value, str) and 0 < len(value) <= _MAX_ID_LEN


def parse_seek_cursor(raw):
    """Cursor of a seek-merge page: ``(startTime, tripId)`` of the last trip returned, or None."""
    value = _load_cursor(raw)
    if value is None:
        return None
    if set(value) != {'t', 'id'}:
        raise ValueError('cursor must have exactly the keys t and id')
    t, trip_id = value['t'], value['id']
    if isinstance(t, bool) or not isinstance(t, int) or not 0 <= t <= _MAX_START_TIME:
        raise ValueError('cursor t must be an integer between 0 and %d' % _MAX_START_TIME)
    if not _valid_id(trip_id):
        raise ValueError('cursor id must be a non-empty string')
    return t, trip_id


# ── GET /api/v1/trips?driverId= (cms-adp-convergence-stage2 task 2.2) ──────────
# A query on `driverId-index` (HASH driverId, RANGE startTime N), newest first.
# Its LastEvaluatedKey holds the table key and the index keys:
# {"tripId", "driverId", "startTime"}. The cursor is that key, checked here: a
# cursor naming another driver is refused, so it cannot be replayed against a
# driver the caller was not authorized for (the route checks the driver named in
# the query string, not the one in the cursor).
TRIPS_BY_DRIVER_INDEX = 'driverId-index'
DRIVER_DEFAULT_LIMIT = 100


def parse_driver_cursor(raw, driver_id):
    """``ExclusiveStartKey`` for the next driver page, or None. Malformed raises ValueError."""
    value = _load_cursor(raw)
    if value is None:
        return None
    if set(value) != {'tripId', 'driverId', 'startTime'}:
        raise ValueError('cursor must have exactly the keys tripId, driverId and startTime')
    if not _valid_id(value['tripId']):
        raise ValueError('cursor tripId must be a non-empty string')
    if value['driverId'] != driver_id:
        raise ValueError('cursor is for another driver')
    t = value['startTime']
    if isinstance(t, bool) or not isinstance(t, int) or not 0 <= t <= _MAX_START_TIME:
        raise ValueError('cursor startTime must be an integer between 0 and %d' % _MAX_START_TIME)
    return {'tripId': value['tripId'], 'driverId': driver_id, 'startTime': t}


def encode_driver_cursor(last_evaluated_key):
    """The driver page's cursor; ``startTime`` as an int (DynamoDB returns a Decimal)."""
    return json.dumps({
        'tripId': str(last_evaluated_key['tripId']),
        'driverId': str(last_evaluated_key['driverId']),
        'startTime': int(last_evaluated_key['startTime']),
    })


def _sort_key(item):
    return int(item['startTime']), str(item['tripId'])


class ReadBudgetExceeded(Exception):
    """A fleet's partition needed more than ``MAX_FLEET_PARTITION_CALLS`` queries for one page.

    Only rows the vehicle-row filter drops can make a fleet read that deep: trips
    stamped with a fleet their vehicle has since left, by a move that skipped the
    PUT restamp. The route answers 503 rather than a silent short page or a 29 s
    timeout; ``deployment/scripts/restamp_trip_fleet_ids.py`` repairs the stamps.
    """

    def __init__(self, partition):
        super().__init__(partition)
        self.partition = partition


def _vehicle_rows(table, vehicle_id, wanted, after, base_kwargs):
    """The vehicle's ``wanted`` newest trips strictly older than ``after``, in (startTime, tripId) order."""
    return _partition_rows(table, TRIPS_BY_VEHICLE_INDEX, 'vehicleId', ':_tl_v', vehicle_id,
                           wanted, after, base_kwargs)


def _partition_rows(table, index_name, key_attr, key_ref, key_value, wanted, after, base_kwargs,
                    keep=None, max_calls=None):
    """One index partition's ``wanted`` newest kept trips strictly older than ``after``,
    in (startTime, tripId) order.

    Follows LastEvaluatedKey until the partition has given ``wanted`` rows AND the
    group of trips tied on the last row's startTime is complete, or has none left.
    The tie group has to be read whole because DynamoDB doesn't define the order of
    index items that share a sort key: truncating inside it could keep a smaller
    tripId and drop a larger one, and the next page's cursor would then skip it.

    ``keep``: a row it rejects is skipped but still read past, so the page still
    fills. ``max_calls``: past that many queries with rows still needed, raise
    ``ReadBudgetExceeded`` (``None``: no bound, as for one vehicle).
    """
    kwargs = dict(base_kwargs)
    values = {key_ref: key_value}
    condition = f'{key_attr} = {key_ref}'
    if after is not None:
        # `<=`, not `<`: trips of this vehicle sharing the cursor's startTime but
        # with a smaller tripId still belong after the cursor. They are kept or
        # dropped by the (startTime, tripId) comparison below.
        condition += ' AND startTime <= :_tl_t'
        values[':_tl_t'] = after[0]
    kwargs.update(IndexName=index_name, KeyConditionExpression=condition,
                  ExpressionAttributeValues=values, ScanIndexForward=False)
    rows = []
    boundary = None  # startTime of the wanted-th row, once reached
    done = False
    extra = 0  # 0 on the first call, then 1, 2, 4, ...
    calls = 0
    while not done:
        if max_calls is not None and calls >= max_calls:
            raise ReadBudgetExceeded(key_value)
        calls += 1
        # One more than still needed, so the call usually also shows whether the
        # boundary's tie group continues; one more again for the cursor's own row.
        # Later calls happen when DynamoDB cut the page short (its 1 MB limit) or
        # inside a run of trips tied on startTime (rows at or before the cursor
        # being skipped, or the boundary's group being finished). `extra` grows so
        # a long tie, which only bad data has, takes a few calls instead of one per
        # row; after a short page it can over-read by about one page.
        need = max(wanted - len(rows), 0)
        kwargs['Limit'] = min(need + 1 + (1 if after is not None else 0) + extra, _MAX_QUERY_LIMIT)
        extra = extra * 2 or 1
        resp = table.query(**kwargs)
        if not isinstance(resp, dict):
            raise TypeError('trips query returned a non-DynamoDB response')
        for item in resp.get('Items', []):
            if 'startTime' not in item or 'tripId' not in item:
                continue
            if after is not None and _sort_key(item) >= after:
                continue
            if boundary is not None and int(item['startTime']) < boundary:
                done = True  # newest first, so nothing later can belong to the page
                break
            # After the boundary test, so a rejected older row still ends the read.
            if keep is not None and not keep(item):
                continue
            rows.append(item)
            if boundary is None and len(rows) == wanted:
                boundary = int(item['startTime'])
        if 'LastEvaluatedKey' not in resp:
            break
        if not isinstance(resp['LastEvaluatedKey'], dict):
            raise TypeError('trips query returned a non-DynamoDB LastEvaluatedKey')
        kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']
    rows.sort(key=_sort_key, reverse=True)
    return rows[:wanted]


def _base_kwargs(projection, names):
    base = {}
    if projection:
        base['ProjectionExpression'] = projection
    if names:
        base['ExpressionAttributeNames'] = dict(names)
    return base


def _merge_page(merged, limit):
    """Newest ``limit`` of ``merged`` (each partition's ``limit + 1`` newest rows past
    the cursor), whether more exist, and the seek cursor of the last row returned."""
    merged.sort(key=_sort_key, reverse=True)
    page = merged[:limit]
    has_more = len(merged) > limit
    cursor = None
    if has_more:
        last = page[-1]
        cursor = json.dumps({'t': int(last['startTime']), 'id': str(last['tripId'])})
    return page, has_more, cursor


def newest_first_page(table, vehicle_ids, limit, after=None, projection=None, names=None):
    """One page of the vehicles' trips, newest first.

    Returns ``(items, has_more, cursor)``. ``cursor`` is the string to pass back as
    ``last_key`` for the next page, or None on the last page. An empty
    ``vehicle_ids`` reads nothing and returns an empty last page.
    """
    base = _base_kwargs(projection, names)
    merged = []
    for vehicle_id in sorted(vehicle_ids):
        # limit + 1 from each vehicle is enough to fill the page and to know
        # whether another page exists.
        merged.extend(_vehicle_rows(table, vehicle_id, limit + 1, after, base))
    return _merge_page(merged, limit)


def fleets_newest_first_page(table, fleet_ids, limit, after=None, keep=None,
                             projection=None, names=None):
    """One page of the fleets' trips from ``fleetId-startTime-index``, newest first.

    The same seek merge as ``newest_first_page``, one partition per fleet: each
    fleet resumes strictly after the last trip RETURNED (the cursor), never after
    the last row it fetched, so a row a fleet fetched but the page did not return
    is fetched again next time. ``keep`` drops rows (the vehicle-row filter) while
    the read goes on past them. Each fleet is held to ``MAX_FLEET_PARTITION_CALLS``
    queries; past that ``ReadBudgetExceeded``. Returns ``(items, has_more, cursor)``
    with a ``{"t", "id"}`` cursor. An empty ``fleet_ids`` reads nothing.
    """
    base = _base_kwargs(projection, names)
    merged = []
    for fleet_id in sorted(fleet_ids):
        merged.extend(_partition_rows(table, TRIPS_BY_FLEET_INDEX, 'fleetId', ':_tl_f', fleet_id,
                                      limit + 1, after, base, keep=keep,
                                      max_calls=MAX_FLEET_PARTITION_CALLS))
    return _merge_page(merged, limit)


# ── One fleet: the index query's own LastEvaluatedKey as the cursor ────────────
# A scoped caller with exactly one fleet reads one query per request. The
# index's LastEvaluatedKey holds the table key and the index keys:
# {"tripId", "fleetId", "startTime"}. A cursor naming another fleet is refused,
# so it cannot be replayed to read a fleet the caller does not hold.

def parse_fleet_cursor(raw, fleet_id):
    """``ExclusiveStartKey`` for the next one-fleet page, or None. Malformed raises ValueError."""
    value = _load_cursor(raw)
    if value is None:
        return None
    if set(value) != {'tripId', 'fleetId', 'startTime'}:
        raise ValueError('cursor must have exactly the keys tripId, fleetId and startTime')
    if not _valid_id(value['tripId']):
        raise ValueError('cursor tripId must be a non-empty string')
    if value['fleetId'] != fleet_id:
        raise ValueError('cursor is for another fleet')
    t = value['startTime']
    if isinstance(t, bool) or not isinstance(t, int) or not 0 <= t <= _MAX_START_TIME:
        raise ValueError('cursor startTime must be an integer between 0 and %d' % _MAX_START_TIME)
    return {'tripId': value['tripId'], 'fleetId': fleet_id, 'startTime': t}


def encode_fleet_cursor(last_evaluated_key):
    """The one-fleet page's cursor; ``startTime`` as an int (DynamoDB returns a Decimal)."""
    return json.dumps({
        'tripId': str(last_evaluated_key['tripId']),
        'fleetId': str(last_evaluated_key['fleetId']),
        'startTime': int(last_evaluated_key['startTime']),
    })


def single_fleet_page(table, fleet_id, limit, start_key=None, keep=None, projection=None, names=None):
    """One query on ``fleetId-startTime-index``, newest first, ``Limit = limit``.

    Returns ``(items, has_more, cursor)``. ``keep`` drops rows from the page (the
    vehicle-row filter), so a page can be short or empty while ``has_more`` is
    true; the cursor still advances past every row read, so none is skipped.
    """
    kwargs = _base_kwargs(projection, names)
    kwargs.update(IndexName=TRIPS_BY_FLEET_INDEX, KeyConditionExpression='fleetId = :_tl_f',
                  ExpressionAttributeValues={':_tl_f': fleet_id}, ScanIndexForward=False,
                  Limit=limit)
    if start_key is not None:
        kwargs['ExclusiveStartKey'] = start_key
    resp = table.query(**kwargs)
    if not isinstance(resp, dict):
        raise TypeError('trips query returned a non-DynamoDB response')
    items = [item for item in resp.get('Items', []) if keep is None or keep(item)]
    lek = resp.get('LastEvaluatedKey')
    if lek is None:
        return items, False, None
    if not isinstance(lek, dict):
        raise TypeError('trips query returned a non-DynamoDB LastEvaluatedKey')
    return items, True, encode_fleet_cursor(lek)




def count_for_vehicles(table, vehicle_ids):
    """Number of trips of ``vehicle_ids``: one ``Select=COUNT`` query per vehicle on
    ``vehicleId-startTime-index``, following every page. Used by
    ``GET /api/v1/trips/count`` for scoped callers
    (issues/2026-10-05-trips-count-unscoped), so the total counts the same trips
    the scoped list pages through. An empty set reads nothing and returns 0.
    """
    total = 0
    for vehicle_id in sorted(vehicle_ids):
        kwargs = {
            'IndexName': TRIPS_BY_VEHICLE_INDEX,
            'KeyConditionExpression': 'vehicleId = :_tl_v',
            'ExpressionAttributeValues': {':_tl_v': vehicle_id},
            'Select': 'COUNT',
        }
        while True:
            resp = table.query(**kwargs)
            if not isinstance(resp, dict):
                raise TypeError('trips count query returned a non-DynamoDB response')
            count = resp.get('Count', 0)
            if isinstance(count, bool) or not isinstance(count, int):
                raise TypeError('trips count query returned a non-integer Count')
            total += count
            if 'LastEvaluatedKey' not in resp:
                break
            if not isinstance(resp['LastEvaluatedKey'], dict):
                raise TypeError('trips count query returned a non-DynamoDB LastEvaluatedKey')
            kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']
    return total



# ── PUT /api/v1/vehicles/{id} moving a vehicle to another fleet (S6.5) ───────
def restamp_vehicle_trips(table, vehicle_id, fleet_id):
    """Give every trip of ``vehicle_id`` the stamp ``fleet_id``, or remove the stamp
    when ``fleet_id`` is not a non-empty string (a GSI key cannot be empty).

    Reads ``vehicleId-startTime-index`` to its end (tripId only), then one
    conditional ``UpdateItem`` per trip that never creates a row
    (``attribute_exists(tripId)``); a trip deleted meanwhile is skipped. Returns
    the number of trips updated. Any other failure propagates: the caller logs
    ``TRIP_RESTAMP_INCOMPLETE`` and ``deployment/scripts/restamp_trip_fleet_ids.py``
    repairs what is left; until then the route's vehicle-row filter keeps every
    stale stamp from any scoped caller.
    """
    stamped = isinstance(fleet_id, str) and fleet_id != ''
    update = {'UpdateExpression': 'SET fleetId = :_rs_f', 'ExpressionAttributeValues': {':_rs_f': fleet_id}} \
        if stamped else {'UpdateExpression': 'REMOVE fleetId'}
    kwargs = {
        'IndexName': TRIPS_BY_VEHICLE_INDEX,
        'KeyConditionExpression': 'vehicleId = :_rs_v',
        'ExpressionAttributeValues': {':_rs_v': vehicle_id},
        'ProjectionExpression': 'tripId',
    }
    updated = 0
    while True:
        resp = table.query(**kwargs)
        if not isinstance(resp, dict):
            raise TypeError('trips query returned a non-DynamoDB response')
        for item in resp.get('Items', []):
            trip_id = item.get('tripId')
            if not _valid_id(trip_id):
                continue
            try:
                table.update_item(Key={'tripId': trip_id}, ConditionExpression='attribute_exists(tripId)', **update)
            except Exception as e:  # noqa: BLE001 — only the condition failure is skipped
                if _is_conditional_check_failure(e):
                    continue
                raise
            updated += 1
        if 'LastEvaluatedKey' not in resp:
            return updated
        if not isinstance(resp['LastEvaluatedKey'], dict):
            raise TypeError('trips query returned a non-DynamoDB LastEvaluatedKey')
        kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']


def _is_conditional_check_failure(error):
    """True for botocore's ConditionalCheckFailedException (a ClientError)."""
    response = getattr(error, 'response', None)
    return isinstance(response, dict) and (response.get('Error') or {}).get('Code') == 'ConditionalCheckFailedException'
