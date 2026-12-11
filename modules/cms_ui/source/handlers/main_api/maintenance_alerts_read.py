# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Index reads for the maintenance-alert lists.

issues/2026-10-05-fleet-alert-routes-scan (Fleet health PRD, Must Have 1). The
fleet-wide list (``GET /api/v1/maintenance-alerts``) and the per-vehicle list
(``GET /api/v1/vehicles/{id}/maintenance-alerts``) read the alerts table with
scans. They now read through indexes:

* per vehicle: ``vehicleId-timestamp-index`` (partition ``vehicleId``);
* fleet-wide for an unscoped caller: ``severity-timestamp-index`` (partition
  ``severity``), one partition per severity, merged.

Scope is decided by the route (which vehicle ids a caller may read); this module
only reads and pages a given set of index partitions. A page is the merged list
of every partition's rows, newest first by ``(timestamp, alertId)``, cut at
``(page - 1) * limit``. Each partition reads its newest ``page * limit`` rows plus
the rest of the tie group at that boundary (DynamoDB doesn't define the order of
index items sharing a sort key, so a cut inside the group could keep a smaller
alertId and drop a larger one). The total is the sum of ``Select=COUNT`` queries
with the same conditions.

Every response is checked to be DynamoDB-shaped, so a misconfigured client fails
instead of looping.

Fleet scale (issues/2026-10-05-maintenance-alerts-fleet-scale). The per-vehicle
summary table (``<alerts table>-latest``, one row per vehicle: ``latestTs`` and one
counter per (severity, status), kept exact by the storage stack's stream updater)
removes the two costs that grew with the fleet:

* ``latest_first_page``: a scoped list queries vehicles newest ``latestTs`` first and
  stops once the page is full and no remaining vehicle can reach it, instead of
  querying every vehicle;
* ``summary_total`` / ``summary_stats``: totals and stats are sums of counters instead
  of COUNT queries (or, for ``/stats``, a table scan).

``load_summary`` returns None unless the backfill's ``#backfill`` marker row exists and
every row reads cleanly; the routes then fall back to the reads above.
"""
from __future__ import annotations

import heapq
import os
import re
from decimal import Decimal

BY_VEHICLE_INDEX = 'vehicleId-timestamp-index'
BY_SEVERITY_INDEX = 'severity-timestamp-index'
#: Every writer sets severity to one of these (Flink, the historical injector, the
#: UI's MaintenanceAlert type). Rows with another value are not listed fleet-wide.
SEVERITIES = ('CRITICAL', 'HIGH', 'MEDIUM', 'LOW')

DEFAULT_LIMIT = 20
MAX_LIMIT = 100
#: page * limit beyond this is refused: each partition would read that many rows.
MAX_DEPTH = 10_000
_MAX_QUERY_LIMIT = 1000
_STATUS_RE = re.compile(r'[A-Za-z_]{1,32}')


def parse_paging(raw_limit, raw_page):
    """``(limit, page)`` from query parameters. Raises ValueError on a bad value."""
    limit = DEFAULT_LIMIT if raw_limit in (None, '') else int(str(raw_limit).strip())
    page = 1 if raw_page in (None, '') else int(str(raw_page).strip())
    limit = max(1, min(limit, MAX_LIMIT))
    if page < 1:
        raise ValueError('page must be 1 or more')
    if page * limit > MAX_DEPTH:
        raise ValueError(f'page * limit must be at most {MAX_DEPTH}')
    return limit, page


def parse_time_range(raw_start, raw_end):
    """``(lo, hi)`` in epoch milliseconds, or None when either bound is absent.

    Alert rows store ``timestamp`` in epoch milliseconds (every writer; all 9,270
    staging rows on 2026-10-05). A bound of 10 digits or fewer is read as seconds
    and multiplied by 1000. The old route did the reverse (divided milliseconds
    by 1000), so a time range matched nothing. An end bound in seconds covers that
    whole second (``* 1000 + 999``). Raises ValueError on a non-integer.
    """
    if not raw_start or not raw_end:
        return None
    def _ms(raw, end=False):
        s = str(raw).strip()
        value = int(s)
        if len(s.lstrip('-')) <= 10:
            return value * 1000 + (999 if end else 0)
        return value
    lo, hi = _ms(raw_start), _ms(raw_end, end=True)
    if lo > hi:
        raise ValueError('startTime must not be after endTime')
    return lo, hi


def parse_severity(raw):
    """None, or one of SEVERITIES (exact). Raises ValueError otherwise."""
    if raw in (None, ''):
        return None
    if raw not in SEVERITIES:
        raise ValueError('severity must be one of ' + ', '.join(SEVERITIES))
    return raw


def parse_status(raw):
    """None, or a status word. Raises ValueError otherwise."""
    if raw in (None, ''):
        return None
    if not isinstance(raw, str) or not _STATUS_RE.fullmatch(raw):
        raise ValueError('status must be a word of letters and underscores')
    return raw


def vehicle_partitions(vehicle_ids):
    return [(BY_VEHICLE_INDEX, 'vehicleId', v) for v in sorted(vehicle_ids)]


def severity_partitions(severity=None):
    return [(BY_SEVERITY_INDEX, 'severity', s) for s in ((severity,) if severity else SEVERITIES)]


def _query_kwargs(index, key_attr, key_value, time_range, filters):
    names = {'#pk': key_attr}
    values = {':pk': key_value}
    condition = '#pk = :pk'
    if time_range is not None:
        names['#ts'] = 'timestamp'
        values[':lo'], values[':hi'] = time_range
        condition += ' AND #ts BETWEEN :lo AND :hi'
    kwargs = {'IndexName': index, 'KeyConditionExpression': condition}
    clauses = []
    for i, (attr, value) in enumerate(sorted(filters.items())):
        names[f'#f{i}'] = attr
        values[f':f{i}'] = value
        clauses.append(f'#f{i} = :f{i}')
    if clauses:
        kwargs['FilterExpression'] = ' AND '.join(clauses)
    kwargs['ExpressionAttributeNames'] = names
    kwargs['ExpressionAttributeValues'] = values
    return kwargs


def _checked(resp):
    if not isinstance(resp, dict):
        raise TypeError('alerts query returned a non-DynamoDB response')
    if 'LastEvaluatedKey' in resp and not isinstance(resp['LastEvaluatedKey'], dict):
        raise TypeError('alerts query returned a non-DynamoDB LastEvaluatedKey')
    return resp


def _sort_key(item):
    return int(item['timestamp']), str(item['alertId'])


def _partition_top(table, partition, wanted, time_range, filters):
    """The partition's ``wanted`` newest rows by (timestamp, alertId), tie group whole."""
    index, key_attr, key_value = partition
    kwargs = _query_kwargs(index, key_attr, key_value, time_range, filters)
    kwargs['ScanIndexForward'] = False
    rows = []
    boundary = None
    while True:
        need = max(wanted - len(rows), 0)
        # DynamoDB applies Limit before FilterExpression, so with a filter a small
        # Limit could take one round trip per few matching rows: read full pages.
        filtered = 'FilterExpression' in kwargs
        kwargs['Limit'] = (_MAX_QUERY_LIMIT if boundary is not None or filtered
                           else min(need + 1, _MAX_QUERY_LIMIT))
        resp = _checked(table.query(**kwargs))
        done = False
        for item in resp.get('Items', []):
            if 'timestamp' not in item or 'alertId' not in item:
                continue
            ts = int(item['timestamp'])
            if boundary is not None and ts < boundary:
                done = True  # newest first: nothing later belongs to the top
                break
            rows.append(item)
            if boundary is None and len(rows) >= wanted:
                boundary = ts
        if done or 'LastEvaluatedKey' not in resp:
            break
        kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']
    rows.sort(key=_sort_key, reverse=True)
    return rows[:wanted]


def _partition_count(table, partition, time_range, filters):
    index, key_attr, key_value = partition
    kwargs = _query_kwargs(index, key_attr, key_value, time_range, filters)
    kwargs['Select'] = 'COUNT'
    total = 0
    while True:
        resp = _checked(table.query(**kwargs))
        count = resp.get('Count', 0)
        if isinstance(count, bool) or not isinstance(count, int):
            raise TypeError('alerts count query returned a non-integer Count')
        total += count
        if 'LastEvaluatedKey' not in resp:
            return total
        kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']


def newest_first_page(table, partitions, page, limit, time_range=None, filters=None, count=True):
    """``(alerts, total)`` for one page of the partitions' rows, newest first.

    No partitions reads nothing and returns ``([], 0)``. ``filters`` maps an
    attribute name to the exact value it must have (e.g. ``{'status': 'OPEN'}``).
    With ``count=False`` no COUNT query runs and ``total`` is None (the caller has
    the total from the summary table).
    """
    filters = dict(filters or {})
    wanted = page * limit
    merged = []
    total = 0 if count else None
    for partition in partitions:
        merged.extend(_partition_top(table, partition, wanted, time_range, filters))
        if count:
            total += _partition_count(table, partition, time_range, filters)
    merged.sort(key=_sort_key, reverse=True)
    return merged[(page - 1) * limit:wanted], total


def count_vehicles(table, vehicle_ids, time_range=None, filters=None):
    """Sum of COUNT queries on each vehicle's partition (no rows read)."""
    filters = dict(filters or {})
    return sum(_partition_count(table, p, time_range, filters) for p in vehicle_partitions(vehicle_ids))


# ── Per-vehicle summary table (fleet scale) ───────────────────────────────────
#
# Written by services/data_processing/lambda/maintenance_alerts_latest/handler.py
# (stream updater) and deployment/scripts/backfill_maintenance_alerts_latest.py (the
# only writer of the marker row). The counter naming below must match the updater's
# `counter_name`; test_maintenance_alerts_fleet_scale.py pins the two together.

SUMMARY_MARKER = '#backfill'
COUNTER_PREFIX = 'c#'
OTHER = '~'
#: One row per vehicle with alerts (~100-300 bytes): one 1 MB scan page per several
#: thousand vehicles. More pages than this means something is wrong with the table;
#: fall back instead of paying for the scan on every request.
MAX_SUMMARY_PAGES = 40
_UNKNOWN = Decimal('Infinity')


class SummaryTooLarge(RuntimeError):
    """The summary table needs more than MAX_SUMMARY_PAGES scan pages."""


class VehicleSummary:
    """One vehicle's summary row: newest alert time and {(severity, status): count}."""

    __slots__ = ('latest', 'counts')

    def __init__(self, latest, counts):
        self.latest, self.counts = latest, counts


def summary_table_name(alerts_table_name, env=os.environ):
    """``MAINTENANCE_ALERTS_LATEST_TABLE_NAME`` if set, else ``<alerts table>-latest``.

    storage_stack.py names the table that way; deployment/stacks/
    test_maintenance_alerts_latest.py pins the two together. The Lambda has no env var
    for it, like the safety-events latest table.
    """
    return env.get('MAINTENANCE_ALERTS_LATEST_TABLE_NAME') or f'{alerts_table_name}-latest'


def _as_latest(value):
    if isinstance(value, bool):
        return _UNKNOWN
    if isinstance(value, Decimal) and value.is_finite():
        return value
    if isinstance(value, int):
        return Decimal(value)
    return _UNKNOWN


def _counter(attr, value):
    """((severity, status), n) for a counter attribute, None for another attribute.

    Raises ValueError on a malformed counter or a negative / non-integer count: the
    caller then falls back to the COUNT queries rather than serve a wrong total.
    """
    if not attr.startswith(COUNTER_PREFIX):
        return None
    parts = attr[len(COUNTER_PREFIX):].split('#')
    if len(parts) != 2 or not all(parts):
        raise ValueError('malformed counter name')
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise ValueError('non-numeric counter')
    if value < 0 or value != int(value):
        raise ValueError('counter is negative or not an integer')
    return (parts[0], parts[1]), int(value)


def load_summary(table):
    """{vehicleId: VehicleSummary} from the summary table, or None not to use it.

    None when the completion marker is absent. Raises SummaryTooLarge when the scan
    needs more than MAX_SUMMARY_PAGES pages, and on an unexpected response or a
    malformed counter; the routes log the error type and fall back.
    """
    summary, marker = {}, False
    kwargs = {}
    for _ in range(MAX_SUMMARY_PAGES):
        resp = _checked(table.scan(**kwargs))
        items = resp.get('Items', [])
        if not isinstance(items, list):
            raise TypeError('summary scan returned non-list Items')
        for item in items:
            vid = item.get('vehicleId') if isinstance(item, dict) else None
            if not isinstance(vid, str):
                continue
            if vid == SUMMARY_MARKER:
                marker = True
                continue
            counts = {}
            for attr, value in item.items():
                parsed = _counter(attr, value)
                if parsed is not None and parsed[1]:
                    counts[parsed[0]] = counts.get(parsed[0], 0) + parsed[1]
            summary[vid] = VehicleSummary(_as_latest(item.get('latestTs')), counts)
        lek = resp.get('LastEvaluatedKey')
        if not lek:
            return summary if marker else None
        kwargs['ExclusiveStartKey'] = lek
    # Raised, not None: the routes log the type, so a table past the cap isn't reported
    # as a missing marker (review cycle 2 S5).
    raise SummaryTooLarge(f'summary table needs more than {MAX_SUMMARY_PAGES} scan pages')


def summary_total(summary, vehicle_ids=None, severity=None, status=None, standard_only=False):
    """Sum of counters over `vehicle_ids` (every vehicle when None).

    `standard_only` counts only the four SEVERITIES, as the unscoped list does (it reads
    the severity index, which holds only those).
    """
    ids = summary.keys() if vehicle_ids is None else vehicle_ids
    total = 0
    for vid in ids:
        row = summary.get(vid)
        if row is None:
            continue
        for (sev, st), n in row.counts.items():
            if standard_only and sev not in SEVERITIES:
                continue
            if severity is not None and sev != severity:
                continue
            if status is not None and st != status:
                continue
            total += n
    return total


def summary_stats(summary, vehicle_ids=None):
    """(bySeverity, byStatus) over `vehicle_ids` (every vehicle when None).

    A value counted under OTHER (missing or not a word) is reported as 'UNKNOWN', the
    name the scan-based stats used for a missing value.
    """
    ids = summary.keys() if vehicle_ids is None else vehicle_ids
    by_severity, by_status = {}, {}
    for vid in ids:
        row = summary.get(vid)
        if row is None:
            continue
        for (sev, st), n in row.counts.items():
            sev = 'UNKNOWN' if sev == OTHER else sev
            st = 'UNKNOWN' if st == OTHER else st
            by_severity[sev] = by_severity.get(sev, 0) + n
            by_status[st] = by_status.get(st, 0) + n
    return by_severity, by_status


def latest_first_page(table, vehicle_ids, summary, page, limit, time_range=None, filters=None,
                      skip_uncounted=False):
    """``(alerts, stats)``: the same page as ``newest_first_page`` over the vehicles'
    partitions, reading only the vehicles that can reach it.

    Vehicles without a summary row have no alerts and are skipped, as are vehicles whose
    ``latestTs`` is below the time range. The rest are queried newest ``latestTs`` first
    (vehicle id breaking ties) until ``page * limit`` rows are held and the next vehicle's
    ``latestTs`` is strictly below the oldest held row's timestamp: every row of that
    vehicle and of the ones after it then sorts below every held row. Strict, because a
    row with an equal timestamp and a larger alertId still belongs on the page. Exact as
    long as ``latestTs`` is at or above each vehicle's newest indexed alert, which the
    updater (raise-only) and the backfill's marker guarantee.

    With ``skip_uncounted`` (a severity/status filter and no time range), a vehicle whose
    counters hold no row matching ``filters`` is skipped too: the counters are exact, and
    without this a rare filter value queried every vehicle in scope.

    Only ids in ``vehicle_ids`` are ever queried; the summary only orders them.
    """
    filters = dict(filters or {})
    wanted = page * limit
    lo = time_range[0] if time_range is not None else None

    def _can_hold(v):
        if v not in summary or (lo is not None and summary[v].latest < lo):
            return False
        if skip_uncounted and not summary_total(summary, [v], severity=filters.get('severity'),
                                                status=filters.get('status')):
            return False
        return True

    order = sorted((v for v in vehicle_ids if _can_hold(v)),
                   key=lambda v: (-summary[v].latest, v))
    stats = {'vehicles': len(vehicle_ids), 'withAlerts': len(order), 'queried': 0}
    held = []  # min-heap of the `wanted` best sort keys read so far
    merged = []
    for vid in order:
        if len(held) >= wanted and summary[vid].latest < held[0][0]:
            break
        rows = _partition_top(table, (BY_VEHICLE_INDEX, 'vehicleId', vid), wanted, time_range, filters)
        stats['queried'] += 1
        merged.extend(rows)
        for row in rows:
            key = _sort_key(row)
            if len(held) < wanted:
                heapq.heappush(held, key)
            elif key > held[0]:
                heapq.heapreplace(held, key)
    merged.sort(key=_sort_key, reverse=True)
    return merged[(page - 1) * limit:wanted], stats
