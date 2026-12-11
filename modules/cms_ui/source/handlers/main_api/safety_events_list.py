
"""Paginated GET /api/v1/safety-events helpers.

Three request shapes:
  - ?vehicleId=  — query on vehicleId-timestamp-index, newest first
  - scoped (no vehicle) — fleet-keyed query on fleetId-timestamp-index for each
    caller fleet, newest-first merge, with a vehicle-row filter to drop stale
    stamps (ADP spec 2026-10-04-cms-adp-convergence-stage2 Fix Group 7)
  - unscoped (no vehicle) — scan(Limit=limit)

Fix Group 7 (2026-10-13) replaced the old scoped scan-with-vehicleId-filter.
Before: 16 scan pages until the caller's 50th event was found; a caller whose
fleet carried few events (the rental operator — 3 of ~2,938 live events) read
every page, 1,539 ms after the field chunk, predicted ~5.4 s after delivery.
Now: one Query per caller fleet on ``fleetId-timestamp-index``, merged
newest-first; each returned event's ``vehicleId`` must still be in the caller's
scoped set (drops stale stamps from vehicles that have since changed fleets).

Cursor shape:
  - vehicleId request → ``{eventId, vehicleId, timestamp}`` (unchanged)
  - scoped request    → ``{"byFleet": {<fleetId>: {fleetId, timestamp, eventId}}}``
    (one entry per still-live fleet; fleets not in the dict are exhausted)
  - unscoped request  → ``{eventId}`` (unchanged)

A legacy scoped ``{eventId}`` cursor raises ValueError for a scoped caller;
the UI treats a 400 as a fresh-fetch signal (no silent half-results).
"""

import json

# 16 pages at 50 000 rows fits the 3 s API-GW budget: used by the unscoped
# scan path. The scoped path no longer scans, so the per-fleet query is
# bounded by its own ``Limit`` + at most one follow-up page.
MAX_SCAN_PAGES = 16

_MAX_ID_LEN = 512


# ── shared helpers ────────────────────────────────────────────────────────────

def _valid_id(value):
    return isinstance(value, str) and 0 < len(value) <= _MAX_ID_LEN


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


def _valid_ts(ts):
    return not isinstance(ts, bool) and isinstance(ts, int) and 0 <= ts <= 10**15


# ── vehicle cursor ── shape: {eventId, vehicleId, timestamp} ─────────────────

def parse_vehicle_cursor(raw, expected_vehicle_id):
    """Return the ExclusiveStartKey dict or None.  Raises ValueError on error."""
    value = _load_cursor(raw)
    if value is None:
        return None
    if set(value) != {'eventId', 'vehicleId', 'timestamp'}:
        raise ValueError(
            'vehicle cursor must have exactly keys eventId, vehicleId, timestamp')
    if not _valid_id(value['eventId']):
        raise ValueError('cursor eventId must be a non-empty string')
    if not _valid_id(value['vehicleId']):
        raise ValueError('cursor vehicleId must be a non-empty string')
    if not _valid_ts(value['timestamp']):
        raise ValueError(
            'cursor timestamp must be an integer between 0 and %d' % 10**15)
    if value['vehicleId'] != expected_vehicle_id:
        raise ValueError('cursor is for another vehicle')
    return {'eventId': value['eventId'],
            'vehicleId': value['vehicleId'],
            'timestamp': value['timestamp']}


def encode_vehicle_cursor(last_evaluated_key):
    """Encode a vehicleId-timestamp-index LastEvaluatedKey."""
    return json.dumps({
        'eventId': last_evaluated_key['eventId'],
        'vehicleId': last_evaluated_key['vehicleId'],
        'timestamp': int(last_evaluated_key['timestamp']),
    })


# ── scan cursor ── shape: {eventId} ──────────────────────────────────────────

def parse_scan_cursor(raw):
    """Return None or ``{"eventId": str}``.  Raises ValueError if malformed."""
    value = _load_cursor(raw)
    if value is None:
        return None
    if set(value) != {'eventId'} or not _valid_id(value.get('eventId', '')):
        raise ValueError('scan cursor must be {"eventId": "<id>"}')
    return {'eventId': value['eventId']}


def encode_scan_cursor(event_id):
    return json.dumps({'eventId': event_id})


# ── fleet cursor ── shape: {"byFleet": {<fleetId>: {fleetId, timestamp, eventId}}} ──

def parse_fleet_cursor(raw, caller_fleets):
    """Return a dict ``{fleet_id: ExclusiveStartKey, ...}`` or an empty dict.

    Raises ValueError when the cursor shape is wrong or names a fleet the caller
    does not hold. A missing (``None`` / ``''``) cursor returns ``{}``.
    """
    value = _load_cursor(raw)
    if value is None:
        return {}
    if set(value) != {'byFleet'} or not isinstance(value['byFleet'], dict):
        raise ValueError('fleet cursor must be {"byFleet": {<fleetId>: {...}}}')
    out = {}
    caller_fleets_set = set(caller_fleets or ())
    for fleet_id, start_key in value['byFleet'].items():
        if not _valid_id(fleet_id):
            raise ValueError('fleet cursor fleetId must be a non-empty string')
        if fleet_id not in caller_fleets_set:
            raise ValueError('fleet cursor names a fleet the caller does not hold')
        if not isinstance(start_key, dict) \
                or set(start_key) != {'fleetId', 'timestamp', 'eventId'}:
            raise ValueError(
                'fleet cursor entry must have exactly keys fleetId, timestamp, eventId')
        if start_key['fleetId'] != fleet_id:
            raise ValueError('fleet cursor entry fleetId does not match its key')
        if not _valid_id(start_key['eventId']):
            raise ValueError('fleet cursor eventId must be a non-empty string')
        if not _valid_ts(start_key['timestamp']):
            raise ValueError(
                'fleet cursor timestamp must be an integer between 0 and %d' % 10**15)
        out[fleet_id] = {
            'fleetId': fleet_id,
            'timestamp': start_key['timestamp'],
            'eventId': start_key['eventId'],
        }
    return out


def encode_fleet_cursor(by_fleet):
    """Encode ``{fleet_id: ExclusiveStartKey, ...}`` as JSON, or return None when empty."""
    if not by_fleet:
        return None
    return json.dumps({'byFleet': {
        fid: {'fleetId': sk['fleetId'],
              'timestamp': int(sk['timestamp']),
              'eventId': sk['eventId']}
        for fid, sk in sorted(by_fleet.items())
    }})


# ── restamp on vehicle fleet move (7F.6) ──────────────────────────────────────

SAFETY_BY_VEHICLE_INDEX = 'vehicleId-timestamp-index'


def restamp_vehicle_safety_events(table, vehicle_id, fleet_id):
    """Give every safety event of ``vehicle_id`` the stamp ``fleet_id``, or
    remove the stamp when ``fleet_id`` is not a non-empty string (a GSI key
    cannot be empty).

    Mirrors ``trips_list.restamp_vehicle_trips`` (S6.5). Reads
    ``vehicleId-timestamp-index`` to its end (``eventId`` only), then one
    conditional ``UpdateItem`` per event that never creates a row
    (``attribute_exists(eventId)``); an event deleted meanwhile is skipped.
    Returns the number of events updated. Any other failure propagates: the
    caller logs ``SAFETY_RESTAMP_INCOMPLETE`` and the restamp script
    (``deployment/scripts/restamp_safety_event_fleet_ids.py``) repairs what
    is left; until then the route's vehicle-row filter keeps every stale
    stamp from a scoped caller.
    """
    stamped = isinstance(fleet_id, str) and fleet_id != ''
    update = (
        {'UpdateExpression': 'SET fleetId = :_rs_f',
         'ExpressionAttributeValues': {':_rs_f': fleet_id}}
        if stamped
        else {'UpdateExpression': 'REMOVE fleetId'}
    )
    kwargs = {
        'IndexName': SAFETY_BY_VEHICLE_INDEX,
        'KeyConditionExpression': 'vehicleId = :_rs_v',
        'ExpressionAttributeValues': {':_rs_v': vehicle_id},
        'ProjectionExpression': 'eventId',
    }
    updated = 0
    while True:
        resp = table.query(**kwargs)
        if not isinstance(resp, dict):
            raise TypeError('safety-events query returned a non-DynamoDB response')
        for item in resp.get('Items', []):
            event_id = item.get('eventId')
            if not _valid_id(event_id):
                continue
            try:
                table.update_item(
                    Key={'eventId': event_id},
                    ConditionExpression='attribute_exists(eventId)',
                    **update,
                )
            except Exception as e:  # noqa: BLE001 — only the condition failure is skipped
                if _is_conditional_check_failure(e):
                    continue
                raise
            updated += 1
        if 'LastEvaluatedKey' not in resp:
            return updated
        if not isinstance(resp['LastEvaluatedKey'], dict):
            raise TypeError('safety-events query returned a non-DynamoDB LastEvaluatedKey')
        kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']


def _is_conditional_check_failure(error):
    """True for botocore's ConditionalCheckFailedException (a ClientError)."""
    response = getattr(error, 'response', None)
    return isinstance(response, dict) and (response.get('Error') or {}).get('Code') == 'ConditionalCheckFailedException'


# ── public entry point ────────────────────────────────────────────────────────

def list_safety_events(safety_tbl, *, vehicle_id, scoped_ids, limit, raw_cursor,
                       caller_fleets=None):
    """Fetch safety events; return ``(items, has_more, next_cursor_str|None)``.

    Routing rules (Fix Group 7):
      - ``vehicle_id`` set → vehicleId-timestamp-index query (unchanged).
      - ``vehicle_id`` None and ``scoped_ids`` not None → fleet-keyed scoped
        read via ``fleetId-timestamp-index``. ``caller_fleets`` MUST be a
        non-``None`` iterable of fleetIds the caller holds (``[]`` is OK: the
        caller has no fleets and sees nothing without any DynamoDB call).
      - ``vehicle_id`` None and ``scoped_ids`` None → unscoped scan.

    Raises ValueError on a malformed or wrong-type cursor (caller returns 400).
    A caller that passes ``scoped_ids`` without ``caller_fleets`` is a bug —
    the function raises TypeError rather than silently falling back to a scan.
    """
    if vehicle_id:
        # A scan-shape or fleet-shape cursor in a vehicle request is malformed
        _reject_wrong_cursor_shape(raw_cursor, expected='vehicle')
        start_key = parse_vehicle_cursor(raw_cursor, vehicle_id)
        return _list_by_vehicle(safety_tbl, vehicle_id=vehicle_id,
                                limit=limit, start_key=start_key)

    if scoped_ids is not None:
        # Fleet-keyed scoped read.
        if caller_fleets is None:
            raise TypeError(
                'scoped_ids requires caller_fleets (Fix Group 7); '
                'pass caller_fleets=list(user_fleet_ids) at the call site')
        _reject_wrong_cursor_shape(raw_cursor, expected='fleet')
        start_key_by_fleet = parse_fleet_cursor(raw_cursor, caller_fleets)
        return _list_scoped_by_fleet(
            safety_tbl,
            caller_fleets=caller_fleets,
            scoped_ids=scoped_ids,
            limit=limit,
            start_key_by_fleet=start_key_by_fleet,
        )

    # Unscoped — scan cursor
    _reject_wrong_cursor_shape(raw_cursor, expected='scan')
    start_key = parse_scan_cursor(raw_cursor)
    return _list_unscoped(safety_tbl, limit=limit, start_key=start_key)


def _reject_wrong_cursor_shape(raw_cursor, *, expected):
    """Raise ValueError if raw_cursor has the wrong shape for the request type.

    ``expected`` is one of ``'vehicle'``, ``'fleet'``, ``'scan'``. Each shape
    is identified by its key set alone.
    """
    if not raw_cursor:
        return
    try:
        parsed = _load_cursor(raw_cursor)
    except ValueError:
        return  # caught by the subsequent parse_* call
    if parsed is None:
        return
    keys = set(parsed)
    shape = None
    if keys == {'eventId', 'vehicleId', 'timestamp'}:
        shape = 'vehicle'
    elif keys == {'byFleet'}:
        shape = 'fleet'
    elif keys == {'eventId'}:
        shape = 'scan'
    if shape is None or shape == expected:
        return
    raise ValueError(
        f'{shape} cursor cannot be used with a {expected} request')


# ── per-vehicle query ─────────────────────────────────────────────────────────

def _list_by_vehicle(safety_tbl, *, vehicle_id, limit, start_key):
    kwargs = dict(
        IndexName='vehicleId-timestamp-index',
        KeyConditionExpression='vehicleId = :v',
        ExpressionAttributeValues={':v': vehicle_id},
        ScanIndexForward=False,
        Limit=limit,
    )
    if start_key:
        kwargs['ExclusiveStartKey'] = start_key
    resp = safety_tbl.query(**kwargs)
    items = resp.get('Items', [])
    lek = resp.get('LastEvaluatedKey')
    next_cursor = encode_vehicle_cursor(lek) if lek else None
    return items, lek is not None, next_cursor


# ── scoped read via fleetId-timestamp-index ───────────────────────────────────
#
# One Query per caller fleet on ``fleetId-timestamp-index`` (HASH fleetId,
# RANGE timestamp, projection ALL), newest first. The pages are k-way merged
# in memory by (timestamp desc, eventId desc for tie-break stability). Each
# emitted event's ``vehicleId`` must still be in ``scoped_ids`` — otherwise
# the stamp is stale (the vehicle has since changed fleets) and we drop it.
#
# Mutation targets (each pinned by a test):
#   M1: remove IndexName=fleetId-timestamp-index  (reverts to full-table scan)
#   M2: remove the vehicle-row filter             (stale stamps leak)
#   M3: revert to Scan                            (table-wide read)
#   M4: drop the KeyConditionExpression           (DDB rejects, caller 500s)
#   M5: break the merge order (ScanIndexForward)  (older rows mixed in first)

def _list_scoped_by_fleet(safety_tbl, *, caller_fleets, scoped_ids, limit,
                          start_key_by_fleet):
    """Fleet-keyed scoped read. Returns (items, has_more, cursor_str|None).

    A fresh request (no cursor) queries every caller fleet. A resume request
    (``start_key_by_fleet`` non-empty) queries only the fleets still in the
    cursor — a fleet omitted from the cursor on a prior response is exhausted
    and must not be re-queried from the top. The cursor is the only resume
    state the server owns.
    """
    all_fleets = [f for f in caller_fleets if isinstance(f, str) and f]
    if not all_fleets:
        return [], False, None

    is_resume = bool(start_key_by_fleet)
    if is_resume:
        # Resume: only fleets still named in the cursor.
        fleets = [f for f in all_fleets if f in start_key_by_fleet]
        if not fleets:
            return [], False, None
    else:
        fleets = all_fleets

    # Fetch the first page per fleet.
    pages = {}
    for fleet_id in fleets:
        pages[fleet_id] = _fetch_fleet_page(
            safety_tbl, fleet_id=fleet_id, limit=limit,
            start_key=start_key_by_fleet.get(fleet_id),
        )

    collected = []
    while len(collected) < limit:
        best_fleet = _pick_newest(pages, fleets)
        if best_fleet is None:
            # All in-memory pages exhausted. Re-page any fleet that still has a LEK.
            replenished = False
            for fleet_id in fleets:
                p = pages[fleet_id]
                if p['cursor'] >= len(p['items']) and p['lek'] is not None:
                    pages[fleet_id] = _fetch_fleet_page(
                        safety_tbl, fleet_id=fleet_id, limit=limit, start_key=p['lek'])
                    replenished = True
            if not replenished:
                break
            continue
        p = pages[best_fleet]
        item = p['items'][p['cursor']]
        p['cursor'] += 1
        # Vehicle-row filter: a stale stamp leaks if we skip this.
        if item.get('vehicleId') not in scoped_ids:
            continue
        collected.append(item)

    # Compute the next cursor: for each fleet that still has rows (either in
    # the current page past ``cursor``, or a LEK on the current page), encode
    # a resume start key. A fleet with no more rows is omitted (exhausted).
    next_sk_by_fleet = {}
    for fleet_id in fleets:
        p = pages[fleet_id]
        if p['cursor'] < len(p['items']):
            # There are still fetched rows we did not consume; resume AFTER the
            # last consumed row in this fleet. If we consumed none, resume at
            # the fleet's original start key (if any).
            if p['cursor'] == 0:
                prev = start_key_by_fleet.get(fleet_id)
                if prev is not None:
                    next_sk_by_fleet[fleet_id] = {
                        'fleetId': fleet_id,
                        'timestamp': int(prev['timestamp']),
                        'eventId': prev['eventId'],
                    }
                # else: nothing consumed and no prior cursor — the page itself
                # is live; omitting the fleet from the cursor would skip it on
                # a resume. In practice this only happens when the page's rows
                # ALL fail the vehicle-row filter, which the merge handles
                # before we reach here (len(items) == 0 vs cursor == 0). The
                # == 0 case with items present means the caller asked for 0
                # new items; we should carry the fleet. Use the first item's
                # keys as a conservative "before" key: not perfect for 0-limit
                # resume semantics, but 0 is not a documented limit (route
                # clamps to >= 1).
                else:
                    first = p['items'][0]
                    next_sk_by_fleet[fleet_id] = {
                        'fleetId': fleet_id,
                        'timestamp': int(first['timestamp']) + 1,
                        'eventId': first['eventId'],
                    }
            else:
                last = p['items'][p['cursor'] - 1]
                next_sk_by_fleet[fleet_id] = {
                    'fleetId': fleet_id,
                    'timestamp': int(last['timestamp']),
                    'eventId': last['eventId'],
                }
        elif p['lek'] is not None:
            next_sk_by_fleet[fleet_id] = {
                'fleetId': fleet_id,
                'timestamp': int(p['lek']['timestamp']),
                'eventId': p['lek']['eventId'],
            }
        # else: fleet exhausted — omit.

    has_more = bool(next_sk_by_fleet)
    return collected, has_more, encode_fleet_cursor(next_sk_by_fleet)


def _fetch_fleet_page(safety_tbl, *, fleet_id, limit, start_key):
    """One Query page against ``fleetId-timestamp-index``."""
    kwargs = dict(
        IndexName='fleetId-timestamp-index',
        KeyConditionExpression='fleetId = :f',
        ExpressionAttributeValues={':f': fleet_id},
        ScanIndexForward=False,  # newest first
        Limit=limit,
    )
    if start_key:
        kwargs['ExclusiveStartKey'] = start_key
    resp = safety_tbl.query(**kwargs)
    return {
        'items': list(resp.get('Items', [])),
        'lek': resp.get('LastEvaluatedKey'),
        'cursor': 0,
    }


def _pick_newest(pages, fleets):
    """The fleet with the newest unconsumed event. Ties: eventId desc for stability."""
    best_fleet = None
    best_ts = None
    best_eid = None
    for fleet_id in fleets:
        p = pages[fleet_id]
        if p['cursor'] >= len(p['items']):
            continue
        head = p['items'][p['cursor']]
        ts = int(head.get('timestamp', 0))
        eid = str(head.get('eventId', ''))
        if (best_ts is None
                or ts > best_ts
                or (ts == best_ts and eid > best_eid)):
            best_fleet, best_ts, best_eid = fleet_id, ts, eid
    return best_fleet


# ── unscoped scan ─────────────────────────────────────────────────────────────

def _list_unscoped(safety_tbl, *, limit, start_key):
    kwargs = {'Limit': limit}
    if start_key:
        kwargs['ExclusiveStartKey'] = start_key
    resp = safety_tbl.scan(**kwargs)
    items = resp.get('Items', [])
    lek = resp.get('LastEvaluatedKey')
    next_cursor = encode_scan_cursor(lek['eventId']) if lek else None
    return items, lek is not None, next_cursor
