# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Fix Group 7 task 7F.6: safety events restamp when a vehicle moves fleets.

ADP spec ``2026-10-04-cms-adp-convergence-stage2``. Mirror of S6.5 for trips.
The scoped ``/api/v1/safety-events`` reads ``fleetId-timestamp-index``, which
holds only stamped events. When a vehicle is moved from fleet A to fleet B
via ``PUT /api/v1/vehicles/{id}``, every one of its existing events must be
restamped so a fleet-B operator sees them and a fleet-A operator does not.

The restamp is best-effort post-write: a failure part-way does NOT fail the
move (the move already succeeded in DynamoDB); the handler logs
``SAFETY_RESTAMP_INCOMPLETE`` and the restamp script catches up on its next
run. The route's vehicle-row filter keeps a stale stamp from every scoped
caller until the restamp lands.

Tests cover the pure ``restamp_vehicle_safety_events`` function (no handler).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_HANDLER_DIR = _HERE.parent
sys.path.insert(0, str(_HANDLER_DIR))

# Stubs for the module's import-time requirements.
os.environ.setdefault('AWS_REGION', 'us-east-1')
os.environ.setdefault('REDIS_ENDPOINT', '')

import safety_events_list  # noqa: E402


class _ConditionFailed(Exception):
    response = {'Error': {'Code': 'ConditionalCheckFailedException'}}


class _Table:
    """A table fake for the restamp path:
       - ``query`` returns a paged list of {eventId: id} items
       - ``update_item`` applies the write; raises _ConditionFailed when the
         event is marked missing
    """

    def __init__(self, pages, missing=()):
        """pages: iterable of lists of eventIds; each list is one page.
        missing: eventIds that update_item raises _ConditionFailed on."""
        self.pages = [list(p) for p in pages]
        self.missing = set(missing)
        self.query_calls: list[dict] = []
        self.updates: list[dict] = []
        self.failure_at = None  # if set to a page index, raise RuntimeError on that page

    def query(self, **kw):
        self.query_calls.append(kw)
        if 'ExclusiveStartKey' in kw:
            # Resume: find the page after the one carrying the LEK's eventId.
            lek_eid = kw['ExclusiveStartKey'].get('eventId')
            page_i = None
            for i, p in enumerate(self.pages):
                if any(eid == lek_eid for eid in p):
                    page_i = i + 1
                    break
            if page_i is None or page_i >= len(self.pages):
                return {'Items': []}
            page = self.pages[page_i]
        else:
            page_i = 0
            page = self.pages[0] if self.pages else []
        if self.failure_at is not None and page_i == self.failure_at:
            raise RuntimeError('simulated page-boundary failure')
        out = {'Items': [{'eventId': e} for e in page]}
        if page_i < len(self.pages) - 1 and self.pages[page_i]:
            out['LastEvaluatedKey'] = {'eventId': page[-1]}
        return out

    def update_item(self, **kw):
        self.updates.append(kw)
        if kw['Key']['eventId'] in self.missing:
            raise _ConditionFailed()
        return {}


# ── happy path ────────────────────────────────────────────────────────────────

def test_restamps_every_event_with_the_new_fleet():
    """One UpdateItem per event; SET fleetId; condition attribute_exists(eventId)."""
    t = _Table(pages=[['E1', 'E2'], ['E3']])
    n = safety_events_list.restamp_vehicle_safety_events(t, 'VEH-A', 'FLEET-B')
    assert n == 3
    assert len(t.updates) == 3
    for u, eid in zip(t.updates, ['E1', 'E2', 'E3']):
        assert u['Key'] == {'eventId': eid}
        assert u['ConditionExpression'] == 'attribute_exists(eventId)'
        assert u['UpdateExpression'] == 'SET fleetId = :_rs_f'
        assert u['ExpressionAttributeValues'] == {':_rs_f': 'FLEET-B'}
    assert len(t.query_calls) == 2  # two pages
    # The query hits the vehicleId-timestamp-index with vehicleId = 'VEH-A'.
    first = t.query_calls[0]
    assert first['IndexName'] == 'vehicleId-timestamp-index'
    assert first['KeyConditionExpression'] == 'vehicleId = :_rs_v'
    assert first['ExpressionAttributeValues'] == {':_rs_v': 'VEH-A'}


def test_empty_fleet_removes_the_attribute():
    """A target fleet that is None or ``''`` removes the attribute entirely —
    a GSI key cannot be empty. Mirrors trips_list.restamp_vehicle_trips."""
    for empty in (None, ''):
        t = _Table(pages=[['E1']])
        n = safety_events_list.restamp_vehicle_safety_events(t, 'VEH-A', empty)
        assert n == 1
        (u,) = t.updates
        assert u['UpdateExpression'] == 'REMOVE fleetId'
        assert 'ExpressionAttributeValues' not in u \
            or ':_rs_f' not in u.get('ExpressionAttributeValues', {})


# ── graceful handling of deleted events ──────────────────────────────────────

def test_an_event_deleted_meanwhile_is_skipped_not_fatal():
    """A ConditionalCheckFailedException on one event does not abort the walk."""
    t = _Table(pages=[['E1', 'E2', 'E3']], missing=['E2'])
    n = safety_events_list.restamp_vehicle_safety_events(t, 'VEH-A', 'FLEET-B')
    assert n == 2  # E1 and E3 restamped; E2 skipped


# ── failure semantics ────────────────────────────────────────────────────────

def test_other_errors_propagate_to_the_caller():
    """Any non-ConditionalCheckFailedException propagates — the caller logs
    ``SAFETY_RESTAMP_INCOMPLETE`` and the move still returns 200."""
    t = _Table(pages=[['E1', 'E2'], ['E3']])
    t.failure_at = 1  # error on the second page
    with pytest.raises(RuntimeError, match='simulated page-boundary failure'):
        safety_events_list.restamp_vehicle_safety_events(t, 'VEH-A', 'FLEET-B')
    # The first page's writes still happened.
    assert len(t.updates) == 2


# ── zero-events case ──────────────────────────────────────────────────────────

def test_vehicle_with_no_events_is_a_no_op_single_query():
    t = _Table(pages=[[]])
    n = safety_events_list.restamp_vehicle_safety_events(t, 'VEH-NEW', 'FLEET-B')
    assert n == 0
    assert len(t.updates) == 0
    assert len(t.query_calls) == 1  # one query to confirm no events


# ── invalid event ids are skipped, not written ───────────────────────────────

def test_invalid_event_ids_are_skipped():
    """A row with no eventId or an empty eventId is skipped silently
    (``_valid_id`` returns False); no UpdateItem is issued."""
    t = _Table(pages=[['', 'E-OK', 'x' * 10_000]])
    # Patch the Items list after construction to inject the bad rows:
    def _bad_query(**kw):
        t.query_calls.append(kw)
        return {'Items': [
            {'eventId': ''},
            {'eventId': 'E-OK'},
            {'eventId': 'x' * 10_000},  # too long per _MAX_ID_LEN
            {},                          # missing eventId
        ]}
    t.query = _bad_query  # type: ignore[method-assign]
    n = safety_events_list.restamp_vehicle_safety_events(t, 'VEH-A', 'FLEET-B')
    assert n == 1
    assert [u['Key']['eventId'] for u in t.updates] == ['E-OK']
