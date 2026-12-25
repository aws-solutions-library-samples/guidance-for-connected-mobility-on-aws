# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Precomputed dashboard aggregates (spec 2026-10-04-cms-adp-convergence-stage2 D12, task 2.1).

The dashboard and trip-count routes used to scan trips, safety events and
maintenance alerts on every request. At fleet scale those scans pass API
Gateway's 29 s. A scheduled refresher (``refresh_handler``) now reads every row
and writes a few figures per scope; a request reads one manifest item and one
item per scope it needs. This is the Fleet Intelligence lifecycle-cache shape
(``services/fleet_intelligence/lifecycle_cache.py``), kept in DynamoDB because
the payload is a handful of scalars.

Items live in ``DASHBOARD_METRICS_CACHE_TABLE`` (partition key ``metricKey``),
which the safety-alerts route also uses; these keys never collide with its own:

* ``dashboard_metrics_manifest`` -- the published generation. Written LAST.
* ``dashboard_metrics#<generationId>#<scope>`` -- one per scope, where scope is
  ``all`` or a fleetId.

A request never mixes generations: it reads the manifest, then only that
generation's items. Anything missing, old, malformed or unreadable raises
``AggregateUnavailable`` with one of ``REASONS``; the route answers 503. A
missing figure is never reported as 0.
"""

from __future__ import annotations

MANIFEST_KEY = 'dashboard_metrics_manifest'
ITEM_PREFIX = 'dashboard_metrics#'
ALL_SCOPE = 'all'

# Refresh runs every 15 minutes (ui_stack.py DashboardAggregatesRefreshRule).
# Six missed runs (90 minutes) make the figures stale. User decision 2026-10-07.
MAX_AGE_S = 5400
# A manifest dated more than this far ahead of the reader's clock is wrong.
# Clock skew, not cadence: unchanged by the schedule.
MAX_FUTURE_SKEW_S = 300

REASONS = ('not_computed', 'stale', 'unexpected_shape', 'read_failed')

SEVERITIES = ('critical', 'high', 'medium', 'low')
SAFETY_RANGES = ('1h', '7d', '30d')

# EMF emission constants.  Pinned by the stack test (alarm Namespace/MetricName)
# and by refresh_handler tests (EMF record shape).
_EMF_NAMESPACE             = 'CMS/DashboardAggregates'
_METRIC_REFRESH_SUCCEEDED  = 'RefreshSucceeded'
_METRIC_REFRESH_FAILED     = 'RefreshFailed'
_METRIC_SCOPES_NOT_COMPUTED = 'ScopesNotComputed'
_METRIC_DIMENSION          = 'Stage'

# Required numeric fields on every computed scope item.
_SCALAR_FIELDS = ('totalTrips', 'totalMiles', 'maintenanceAlerts',
                  'totalVehicles', 'activeVehicles')
# Required map fields and the keys each must carry.
_MAP_FIELDS = {'safety30d': SEVERITIES, 'safetyCounts': SAFETY_RANGES}


class AggregateUnavailable(Exception):
    """A figure could not be served. ``reason`` is one of ``REASONS``."""

    def __init__(self, reason: str, scope: str, aggregate: str, detail: str = ''):
        assert reason in REASONS, reason
        super().__init__(f'{reason}: scope={scope} aggregate={aggregate} {detail}'.strip())
        self.reason = reason
        self.scope = scope
        self.aggregate = aggregate
        self.detail = detail


def item_key(generation_id: str, scope: str) -> str:
    """Partition key of one scope's item in one generation."""
    return f'{ITEM_PREFIX}{generation_id}#{scope}'


def _is_number(value) -> bool:
    # DynamoDB returns Decimal; bool is an int subclass and is not a figure.
    if isinstance(value, bool):
        return False
    try:
        float(value)
    except (TypeError, ValueError):
        return False
    return not isinstance(value, str)



def _get(table, key: str, scope: str, aggregate: str):
    try:
        return table.get_item(Key={'metricKey': key}).get('Item')
    except Exception as exc:  # noqa: BLE001 -- any read failure is a 503, never a 0
        raise AggregateUnavailable('read_failed', scope, aggregate, type(exc).__name__) from exc


def read_manifest(table, now_s: float) -> dict:
    """The published manifest, checked for shape and freshness."""
    manifest = _get(table, MANIFEST_KEY, 'manifest', 'manifest')
    if not manifest:
        raise AggregateUnavailable('not_computed', 'manifest', 'manifest')
    generation_id = manifest.get('generationId')
    refreshed_at = manifest.get('refreshedAt')
    if not isinstance(generation_id, str) or not generation_id or not _is_number(refreshed_at):
        raise AggregateUnavailable('unexpected_shape', 'manifest', 'manifest',
                                   'generationId or refreshedAt')
    # Both lists must be present and contain only strings; any other shape
    # means the manifest was written by a different version of this code.
    for field in ('scopes', 'notComputed'):
        lst = manifest.get(field)
        if not isinstance(lst, list) or not all(isinstance(s, str) for s in lst):
            raise AggregateUnavailable('unexpected_shape', 'manifest', field)
    refreshed_at = float(refreshed_at)
    if now_s - refreshed_at > MAX_AGE_S:
        raise AggregateUnavailable('stale', 'manifest', 'manifest',
                                   f'age={int(now_s - refreshed_at)}s')
    if refreshed_at - now_s > MAX_FUTURE_SKEW_S:
        raise AggregateUnavailable('stale', 'manifest', 'manifest',
                                   f'future_skew={int(refreshed_at - now_s)}s')
    return manifest


def _check_item(item: dict, generation_id: str, scope: str) -> None:
    if item.get('notComputed'):
        raise AggregateUnavailable('not_computed', scope, 'scope', str(item.get('error', '')))
    if item.get('generationId') != generation_id:
        raise AggregateUnavailable('unexpected_shape', scope, 'generationId')
    for field in _SCALAR_FIELDS:
        if not _is_number(item.get(field)):
            raise AggregateUnavailable('unexpected_shape', scope, field)
    for field, keys in _MAP_FIELDS.items():
        value = item.get(field)
        if not isinstance(value, dict) or not all(_is_number(value.get(k)) for k in keys):
            raise AggregateUnavailable('unexpected_shape', scope, field)
    # Scope-specific required fields (W1).
    if scope == ALL_SCOPE:
        if not _is_number(item.get('totalFleets')):
            raise AggregateUnavailable('unexpected_shape', scope, 'totalFleets')
        fp = item.get('fleetPerformance')
        if not isinstance(fp, dict):
            raise AggregateUnavailable('unexpected_shape', scope, 'fleetPerformance')
        for fid, fv in fp.items():
            if not isinstance(fv, dict) or not _is_number(fv.get('totalVehicles')):
                raise AggregateUnavailable('unexpected_shape', scope,
                                           f'fleetPerformance.{fid}.totalVehicles')
            # The route serves `name` as read; a missing one would be a KeyError (500).
            if not isinstance(fv.get('name'), str):
                raise AggregateUnavailable('unexpected_shape', scope,
                                           f'fleetPerformance.{fid}.name')
    else:
        if not isinstance(item.get('fleetName'), str):
            raise AggregateUnavailable('unexpected_shape', scope, 'fleetName')


def read_scopes(table, scopes, now_s: float, *, skip_unlisted: bool = True):
    """Return ``(manifest, {scope: item})`` for one generation, or raise.

    ``ALL_SCOPE`` is always fetched.  A fleet scope that the manifest lists in
    neither ``scopes`` nor ``notComputed`` was not seen by the refresher in this
    generation (deleted fleet, new fleet, or a typo in ``custom:fleetIds``). With
    ``skip_unlisted`` true (the default) it is skipped, rather than turning the
    caller's whole dashboard into a 503. With ``skip_unlisted`` false it raises
    ``not_computed``: ``/safety-alerts`` passes false when ``?fleetId=`` names one
    fleet, so a named fleet the refresher has not seen reads as unavailable, not 0
    (spec 2026-10-04-cms-adp-convergence-stage2, decisions "Group 2 review cycle
    2", decision 1). A scope the manifest lists whose item is missing, marked not
    computed, from another generation or malformed always raises
    ``AggregateUnavailable``.
    """
    manifest = read_manifest(table, now_s)
    generation_id = manifest['generationId']
    known = set(manifest['scopes']) | set(manifest['notComputed'])
    items = {}
    for scope in scopes:
        if scope != ALL_SCOPE and scope not in known:
            if skip_unlisted:
                print(f'dashboard_aggregates: scope {scope!r} not in manifest; skipping')
                continue
            raise AggregateUnavailable('not_computed', scope, 'scope')
        item = _get(table, item_key(generation_id, scope), scope, 'scope')
        if not item:
            raise AggregateUnavailable('not_computed', scope, 'scope')
        _check_item(item, generation_id, scope)
        items[scope] = item
    return manifest, items


def unavailable_body(exc: AggregateUnavailable) -> dict:
    """The 503 body for a figure that could not be served."""
    return {
        'error': 'Dashboard figures are not available right now.',
        'reason': exc.reason,
        'scope': exc.scope,
        'aggregate': exc.aggregate,
    }


def caller_scopes(has_unscoped_access: bool, fleet_ids: list) -> list:
    """The scope list a caller reads from the cache.

    An unscoped caller (platform-admin, fleet-viewer) reads the single
    ``all`` item.  A scoped caller reads only their claimed fleets, with
    duplicates removed in order and ``ALL_SCOPE`` stripped so a fleet named
    ``all`` in free-form claims never reads the platform item.
    """
    if has_unscoped_access:
        return [ALL_SCOPE]
    return [s for s in dict.fromkeys(fleet_ids) if s != ALL_SCOPE]



def _num(value):
    value = float(value)
    return int(value) if value.is_integer() else value


def combine(items: dict) -> dict:
    """Sum the figures of several scope items (a multi-fleet caller's fleets).

    Fleets are disjoint: a vehicle row has one ``fleetId``, and the refresher
    assigns every trip, safety event and alert to its vehicle's fleet, so the
    sum counts each row once.
    """
    total = {field: 0 for field in _SCALAR_FIELDS}
    maps = {field: {k: 0 for k in keys} for field, keys in _MAP_FIELDS.items()}
    for item in items.values():
        for field in _SCALAR_FIELDS:
            total[field] += _num(item[field])
        for field in _MAP_FIELDS:
            # Extra keys are summed too: safety30d carries `other` for severities
            # outside the four named ones, which the old route counted in its total.
            for k, v in item[field].items():
                if _is_number(v):
                    maps[field][k] = maps[field].get(k, 0) + _num(v)
    total.update(maps)
    return total



# ─────────────────────── write / refresh side ────────────────────────────────

import json as _json
import os as _os
import time as _time
from decimal import Decimal as _Decimal

# main_api modules import each other flat (the Lambda's root is this folder).
from trip_units import trip_miles as _trip_miles

# Numeric safety-event severities, on the event catalog's scale: SafetyProcessor copies
# the catalog's `severity` (higher = worse, paired with severity_hint P0..P3) and
# GeofenceProcessor writes '3' / '1'. Same scale as the frontend's severityLabel.
# issues/2026-10-18-safety-alerts-time-range-and-severity
_NUMERIC_SEVERITY = {1: 'low', 2: 'medium', 3: 'high', 4: 'critical'}


def severity_name(raw):
    """Bucket a stored safety-event severity: one of SEVERITIES, or 'other'.

    Named values ('HIGH', 'low', ...) keep their name; the numbers 1-4 (string or
    number) map by the catalog scale; a missing/empty value counts as 'medium' (as
    before); anything else is 'other', never guessed into a named bucket.

    The Safety screen's `normaliseSafetySeverity` agrees on every stored value (the four
    names and 1-4). Outside that they differ, for example: '0' and below, 5 and above,
    'P0'-'P3' and 'MED' are 'other' here, where the screen reads them as LOW, CRITICAL,
    named and MEDIUM; the number 0 is 'medium' here (falsy, like a missing value) and LOW
    there.
    """
    if not raw:
        return 'medium'
    text = str(raw).strip().lower()
    if text in SEVERITIES:
        return text
    try:
        number = _Decimal(text)
    except Exception:
        return 'other'
    if not number.is_finite() or number != number.to_integral_value():
        return 'other'
    # Only 1-4 map. The size is checked before int(): int() of a huge exponent
    # (Decimal('9e999999')) takes seconds and more, so one stored value like it would
    # stall every refresh.
    if number.adjusted() > 1:
        return 'other'
    return _NUMERIC_SEVERITY.get(int(number), 'other')


def compute(vehicles, fleets, trips, safety_events, alerts, now_s):
    """Pure function. Returns ``(items, failed)``; no metricKey/generationId in items."""
    vehicles = list(vehicles)
    fleets   = list(fleets)

    v2f = {v.get('vehicleId'): v.get('fleetId')
           for v in vehicles if v.get('vehicleId') and v.get('fleetId')}
    fn  = {f.get('fleetId'): (f.get('name') if isinstance(f.get('name'), str) and f.get('name')
                              else str(f.get('fleetId')))
           for f in fleets if f.get('fleetId') and f.get('fleetId') != ALL_SCOPE}
    all_scopes = {ALL_SCOPE} | set(fn) | set(v2f.values())

    def _new():
        return {'totalTrips': 0, 'totalMiles': 0.0, 'maintenanceAlerts': 0,
                'totalVehicles': 0, 'activeVehicles': 0,
                'safety30d':    {s: 0 for s in list(SEVERITIES) + ['other']},
                'safetyCounts': {r: 0 for r in SAFETY_RANGES}}

    accs:   dict[str, dict] = {s: _new() for s in all_scopes}
    failed: dict[str, str]  = {}

    def _ss(row):
        try:
            vid = row.get('vehicleId')
        except Exception:
            vid = None
        fid = v2f.get(vid) if vid else None
        return {ALL_SCOPE} | ({fid} if fid else set())

    def _fail(ss, exc):
        name = type(exc).__name__
        for s in ss:
            if s not in failed:
                failed[s] = name

    for v in vehicles:
        ss = _ss(v)
        try:
            for s in ss:
                if s in accs:
                    accs[s]['totalVehicles'] += 1
                    if v.get('status') == 'active':
                        accs[s]['activeVehicles'] += 1
        except Exception as exc:
            _fail(ss, exc)

    for trip in trips:
        ss = _ss(trip)
        try:
            m = _trip_miles(trip)
            for s in ss:
                if s in accs:
                    accs[s]['totalTrips'] += 1
                    accs[s]['totalMiles'] += m
        except Exception as exc:
            _fail(ss, exc)

    c30, c7, c1 = now_s - 30 * 86400, now_s - 7 * 86400, now_s - 3600
    for ev in safety_events:
        ss = _ss(ev)
        try:
            raw = ev.get('timestamp')
            ts  = float(raw) if raw is not None else None
            if ts is not None and ts > 1e12:
                ts /= 1000.0
            rs  = ev.get('severity')
            sev = severity_name(rs)
            for s in ss:
                if s in accs and ts is not None and ts >= c30:
                    accs[s]['safety30d'][sev] += 1
                    accs[s]['safetyCounts']['30d'] += 1
                    if ts >= c7:
                        accs[s]['safetyCounts']['7d'] += 1
                    if ts >= c1:
                        accs[s]['safetyCounts']['1h'] += 1
        except Exception as exc:
            _fail(ss, exc)

    for alert in alerts:
        ss = _ss(alert)
        try:
            for s in ss:
                if s in accs:
                    accs[s]['maintenanceAlerts'] += 1
        except Exception as exc:
            _fail(ss, exc)

    items: dict[str, dict] = {}
    for scope, acc in accs.items():
        if scope in failed:
            continue
        row = dict(acc)
        if scope == ALL_SCOPE:
            row['totalFleets'] = len(fn)
            row['fleetPerformance'] = {
                fid: {'fleetId': fid, 'name': n,
                      'totalVehicles': accs.get(fid, {}).get('totalVehicles', 0)}
                for fid, n in fn.items()
            }
        else:
            # A fleet only vehicles reference (no fleet row) is named by its id,
            # as a string: the read side requires a string `fleetName`.
            row['fleetName'] = fn.get(scope) or str(scope)
        items[scope] = row

    return items, failed



def scan_all(table, **kwargs):
    """Yield every item from all pages of a DynamoDB scan."""
    resp = table.scan(**kwargs)
    yield from resp.get('Items', [])
    while 'LastEvaluatedKey' in resp:
        resp = table.scan(ExclusiveStartKey=resp['LastEvaluatedKey'], **kwargs)
        yield from resp.get('Items', [])


# Trip fields compute reads (trip_units.trip_miles + membership). Aliased: the
# expression never depends on which of them are DynamoDB reserved words.
_TRIP_NAMES = {'#v': 'vehicleId', '#td': 'totalDistance', '#d': 'distance', '#dm': 'durationMs'}
_TRIP_QUERY_WORKERS = 8
_TRIP_QUERY_CHUNK = 64


def _plain(av):
    """A DynamoDB attribute value as a plain value, for the four trip fields read here.

    S -> str, N -> Decimal (as a resource Table returns), BOOL, NULL -> None. Any
    other type (a list or map where a number belongs) -> None, which trip_miles
    treats as absent: 0 miles, as it treats any non-numeric distance.
    """
    if 'S' in av:
        return av['S']
    if 'N' in av:
        return _Decimal(av['N'])
    if 'BOOL' in av:
        return av['BOOL']
    return None


def query_trips_by_vehicle(client, table_name, index_name, vehicle_ids, *,
                           workers=_TRIP_QUERY_WORKERS, read_units=None):
    """Yield the trip rows of every vehicle in ``vehicle_ids`` (all pages, every vehicle).

    One Query per vehicle on the thin totals index (spec 2026-12-19-cost-defects-f1-f2,
    F1); never a Scan. ``client`` is a low-level DynamoDB client (thread-safe, unlike a
    resource Table), so the queries run ``workers`` at a time; vehicles are submitted in
    chunks so at most one chunk of results is held. Rows come back as plain values
    (numbers as Decimal), as a resource Table returns them.

    Any error raises: a vehicle whose trips can't be read must fail the run, never be
    published as zero trips. ``read_units`` (a one-item list) accumulates the consumed
    read capacity reported by DynamoDB, for the run log.
    """
    from concurrent.futures import ThreadPoolExecutor

    def _one(vid):
        rows, units = [], 0.0
        kwargs = {
            'TableName': table_name,
            'IndexName': index_name,
            'KeyConditionExpression': '#v = :v',
            'ExpressionAttributeNames': _TRIP_NAMES,
            'ExpressionAttributeValues': {':v': {'S': vid}},
            'ProjectionExpression': ', '.join(_TRIP_NAMES),
            'ReturnConsumedCapacity': 'TOTAL',
        }
        while True:
            resp = client.query(**kwargs)
            units += float((resp.get('ConsumedCapacity') or {}).get('CapacityUnits') or 0)
            rows.extend({k: _plain(v) for k, v in item.items()}
                        for item in resp.get('Items', []))
            last = resp.get('LastEvaluatedKey')
            if not last:
                return rows, units
            kwargs['ExclusiveStartKey'] = last

    ids = sorted({v for v in vehicle_ids if isinstance(v, str) and v})
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        for i in range(0, len(ids), _TRIP_QUERY_CHUNK):
            for rows, units in ex.map(_one, ids[i:i + _TRIP_QUERY_CHUNK]):
                if read_units is not None:
                    read_units[0] += units
                yield from rows


def publish(table, items, failed, generation_id, now_s):
    """Write scope items → failed markers → manifest (last); prune generation N-2."""
    def _to_ddb(v):
        if isinstance(v, float):
            return _Decimal(str(v))
        if isinstance(v, dict):
            return {k: _to_ddb(val) for k, val in v.items()}
        return v

    # 1. scope items — a put error propagates; no manifest is written
    for scope, figures in items.items():
        row = {k: _to_ddb(v) for k, v in figures.items()}
        row['metricKey']    = item_key(generation_id, scope)
        row['generationId'] = generation_id
        row['scope']        = scope
        table.put_item(Item=row)

    # 2. failed markers
    for scope, err in failed.items():
        table.put_item(Item={
            'metricKey':    item_key(generation_id, scope),
            'generationId': generation_id,
            'scope':        scope,
            'notComputed':  True,
            'error':        err,
        })

    # 3. read old manifest; write new manifest LAST
    # Not swallowed: a cache that cannot be read is not written to either, and a
    # lost `previous` would leave generation N-1 unpruned for good.
    old = table.get_item(Key={'metricKey': MANIFEST_KEY}).get('Item')

    previous = None
    if old:
        previous = {
            'generationId': old.get('generationId'),
            'scopes': list(old.get('scopes', [])) + list(old.get('notComputed', [])),
        }

    table.put_item(Item={
        'metricKey':    MANIFEST_KEY,
        'generationId': generation_id,
        'refreshedAt':  int(now_s),
        'scopes':       sorted(items.keys()),
        'notComputed':  sorted(failed.keys()),
        'previous':     previous,
    })

    # 4. prune generation N-2 (old manifest's previous field)
    if old:
        n2 = old.get('previous') or {}
        if isinstance(n2, dict):
            n2_gen = n2.get('generationId')
            for scope in n2.get('scopes', []):
                try:
                    table.delete_item(Key={'metricKey': item_key(n2_gen, scope)})
                except Exception as exc:
                    print(f'prune delete error {scope}: {exc}')



def refresh_handler(event, context):
    """EventBridge Scheduler entry-point: read all tables → compute → publish.

    Trips are read by a Query per vehicle on the thin totals index, not a Scan
    (spec 2026-12-19-cost-defects-f1-f2, F1). A trip with no vehicleId, or whose
    vehicleId has no vehicle row, is therefore not counted in ``all`` (1 of
    1,364,475 trips on staging, 2026-12-19); every other figure is unchanged.
    """
    import boto3
    ddb = boto3.resource('dynamodb')
    ddb_client = boto3.client('dynamodb')

    def _t(name):
        return ddb.Table(_os.environ[name])

    vehicles_table = _t('VEHICLES_TABLE_NAME')
    fleets_table   = _t('FLEETS_TABLE_NAME')
    trips_table    = _os.environ['TRIPS_TABLE_NAME']
    trips_index    = _os.environ['TRIPS_TOTALS_INDEX_NAME']
    safety_table   = _t('SAFETY_EVENTS_TABLE_NAME')
    alerts_table   = _t('MAINTENANCE_ALERTS_TABLE_NAME')
    cache_table    = _t('DASHBOARD_METRICS_CACHE_TABLE')

    t0     = _time.time()
    stage  = _os.environ.get('DEPLOYMENT_STAGE', 'unknown')
    gen_id = f'g{int(t0 * 1000)}'
    trips_ru = [0.0]

    try:
        # Vehicles and fleets are small and needed first (membership, and the
        # vehicle ids the trips Query runs over). Trips, safety events and alerts
        # are streamed page by page with only the fields compute reads.
        vehicles = list(scan_all(vehicles_table, ProjectionExpression='vehicleId, fleetId, #s',
                                 ExpressionAttributeNames={'#s': 'status'}))
        fleets   = list(scan_all(fleets_table, ProjectionExpression='fleetId, #n',
                                 ExpressionAttributeNames={'#n': 'name'}))
        trips    = query_trips_by_vehicle(ddb_client, trips_table, trips_index,
                                          [v.get('vehicleId') for v in vehicles],
                                          read_units=trips_ru)
        safety   = scan_all(safety_table, ProjectionExpression='vehicleId, severity, #ts',
                            ExpressionAttributeNames={'#ts': 'timestamp'})
        alerts   = scan_all(alerts_table, ProjectionExpression='vehicleId')

        items, failed_s = compute(vehicles, fleets, trips, safety, alerts, t0)
        print(f'trips_read_units={trips_ru[0]:.1f} vehicles={len(vehicles)}')
        publish(cache_table, items, failed_s, gen_id, t0)
        _emit_emf(stage, 1, 0, len(failed_s), _time.time() - t0)
    except Exception:
        _emit_emf(stage, 0, 1, 0, _time.time() - t0)
        raise


def _emit_emf(stage, succeeded, failed_count, scopes_not_computed, elapsed):
    try:
        record = {
            '_aws': {
                'Timestamp': int(_time.time() * 1000),
                'CloudWatchMetrics': [{
                    'Namespace': _EMF_NAMESPACE,
                    'Dimensions': [[_METRIC_DIMENSION]],
                    'Metrics': [
                        {'Name': _METRIC_REFRESH_SUCCEEDED,    'Unit': 'Count'},
                        {'Name': _METRIC_REFRESH_FAILED,       'Unit': 'Count'},
                        {'Name': _METRIC_SCOPES_NOT_COMPUTED,  'Unit': 'Count'},
                        {'Name': 'RefreshSeconds',             'Unit': 'Seconds'},
                    ],
                }],
            },
            'RefreshSeconds': round(elapsed, 3),
        }
        record[_METRIC_DIMENSION]          = stage
        record[_METRIC_REFRESH_SUCCEEDED]  = succeeded
        record[_METRIC_REFRESH_FAILED]     = failed_count
        record[_METRIC_SCOPES_NOT_COMPUTED] = scopes_not_computed
        print(_json.dumps(record))
    except Exception:
        pass
