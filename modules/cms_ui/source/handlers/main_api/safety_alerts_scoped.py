"""Page reader for a scoped caller's GET /api/v1/safety-alerts.

issues/2026-10-01-safety-alerts-operator-scan (sections "Investigation and approach"
and "Fleet scale").

A scoped caller's events come from `vehicleId-timestamp-index`, one query per vehicle,
because event rows carry `vehicleId` and no `fleetId`. Each query asks for the
vehicle's newest events, as many as this page plus one row needs.

Run against every vehicle, that is one query per vehicle the caller holds: about
6.6 ms each live, mostly boto3 CPU, so threads do not help (~20 s for 3,000 vehicles).
The latest-event table (`<safety-events table>-latest`, one row per vehicle with
`latestTs` = the newest `timestamp` the stream updater has seen) lets the read query
vehicles newest first and stop once no remaining vehicle can reach the page. The
answer is the same as querying every vehicle, provided `latestTs` is at or above each
vehicle's newest indexed event. The stream updater only raises it, and the backfill
writes the marker row (`LATEST_MARKER`) after checking every vehicle is covered.
Without the marker, or if the table cannot be read, `load_latest` returns None and
`read_page` queries every vehicle as before.

Authorization does not depend on the table: only ids in `vehicle_ids` (the caller's
`_scoped_vehicle_ids`) are ever queried.
"""

from __future__ import annotations

import heapq
import os
from decimal import Decimal

INDEX_NAME = 'vehicleId-timestamp-index'
LATEST_MARKER = '#backfill'
# At most 1,000 rows a call, so a deep `page` never sends DynamoDB a huge Limit
# (issues/2026-10-01-safety-alerts-operator-scan, review cycle 2).
MAX_CALL_LIMIT = 1000
# The latest-event table is ~50 bytes a vehicle, one 1 MB scan page per ~20,000
# vehicles. More pages than this means something is wrong with it; query every
# vehicle instead of paying for the scan on each request.
MAX_LATEST_PAGES = 20
# A latest-event value we cannot read as a number: query that vehicle, first.
_UNKNOWN = Decimal('Infinity')


def latest_table_name(safety_events_table_name, env=os.environ):
    """Name of the latest-event table.

    `SAFETY_EVENTS_LATEST_TABLE_NAME` if set, else `<safety-events table>-latest`
    (storage_stack.py names it that way; deployment/stacks/test_safety_events_latest.py
    pins the two together). The Lambda has no env var for it today, because adding one
    needs a `cms-{stage}-ui` deploy.
    """
    return env.get('SAFETY_EVENTS_LATEST_TABLE_NAME') or f'{safety_events_table_name}-latest'


def _as_latest(value):
    if isinstance(value, bool):
        return _UNKNOWN
    if isinstance(value, Decimal) and value.is_finite():
        return value
    if isinstance(value, int):
        return Decimal(value)
    return _UNKNOWN


def load_latest(table):
    """Return {vehicleId: latestTs} from the latest-event table, or None not to use it.

    None when the completion marker is absent or the scan needs more than
    MAX_LATEST_PAGES pages. Errors propagate; the route logs them and queries every
    vehicle. The table has one small row per vehicle that ever had an event (~50 bytes),
    so a full scan is one page for thousands of vehicles. main_api's role has no
    BatchGetItem (docs/tech.md, "Safety alerts at fleet scale").
    """
    latest, marker = {}, False
    kwargs = {}
    for _ in range(MAX_LATEST_PAGES):
        resp = table.scan(**kwargs)
        for item in resp.get('Items', []):
            vid = item.get('vehicleId')
            if not isinstance(vid, str):
                continue
            if vid == LATEST_MARKER:
                marker = True
                continue
            latest[vid] = _as_latest(item.get('latestTs'))
        lek = resp.get('LastEvaluatedKey')
        if not lek:
            return latest if marker else None
        kwargs['ExclusiveStartKey'] = lek
    return None


def _query_vehicle(events_table, vehicle_id, threshold, wanted, stats):
    """The vehicle's newest events in the window, at most `wanted` rows."""
    query = {
        'IndexName': INDEX_NAME,
        'KeyConditionExpression': 'vehicleId = :v AND #ts >= :t',
        'ExpressionAttributeNames': {'#ts': 'timestamp'},
        'ExpressionAttributeValues': {':v': vehicle_id, ':t': threshold},
        'ScanIndexForward': False,
    }
    rows = []
    while len(rows) < wanted:
        resp = events_table.query(Limit=min(wanted - len(rows), MAX_CALL_LIMIT), **query)
        stats['calls'] += 1
        rows.extend(resp.get('Items', []))
        if 'LastEvaluatedKey' not in resp:
            break
        query['ExclusiveStartKey'] = resp['LastEvaluatedKey']
    return rows


def read_page(events_table, vehicle_ids, start, limit, threshold, latest=None):
    """Return (page_rows, has_next_page, stats) for one page, newest first.

    `start` and `limit` are already clamped (start >= 0, limit >= 1). With `latest`
    None, every vehicle is queried. With `latest`, vehicles without a row are skipped
    (no events), as are vehicles whose newest event is older than `threshold`; the
    rest are queried newest `latestTs` first until the page plus one row is filled
    and the next vehicle's `latestTs` is strictly older than the oldest of those rows.
    The stop is strict because rows with equal timestamps sort by vehicle id, so a
    tying vehicle can still belong on the page.

    Rows merge as the per-vehicle loop always did: built in vehicle-id order, then a
    stable newest-first sort. Vehicles not queried hold only rows strictly older than
    every row the page uses, so the page and `has_next_page` are the same either way.
    """
    wanted = start + limit + 1
    stats = {'mode': 'per-vehicle' if latest is None else 'latest', 'vehicles': len(vehicle_ids),
             'hinted': 0, 'queried': 0, 'calls': 0}
    if latest is None:
        order = sorted(vehicle_ids)
    else:
        hinted = [v for v in vehicle_ids if v in latest]
        stats['hinted'] = len(hinted)
        order = sorted((v for v in hinted if latest[v] >= threshold), key=lambda v: (-latest[v], v))

    rows_by_vehicle = {}
    top = []  # min-heap of the `wanted` newest timestamps read so far
    for vid in order:
        if latest is not None and len(top) >= wanted and top[0] > latest[vid]:
            break
        rows = _query_vehicle(events_table, vid, threshold, wanted, stats)
        stats['queried'] += 1
        rows_by_vehicle[vid] = rows
        for row in rows:
            ts = row.get('timestamp', 0)
            if len(top) < wanted:
                heapq.heappush(top, ts)
            elif ts > top[0]:
                heapq.heapreplace(top, ts)

    items = []
    for vid in sorted(rows_by_vehicle):
        items.extend(rows_by_vehicle[vid])
    items.sort(key=lambda x: x.get('timestamp', 0), reverse=True)
    return items[start:start + limit], len(items) > start + limit, stats
