"""Red tests: ground-and-book pairing rule (spec D1), queue field (D2), approve flag (D3).

Spec `2026-11-02-fi-ground-book-return` (AVX repo `.kiro/specs/`), task 1.2. Rewritten by the
architect 2026-11-02 after the coder draft: fixtures now carry AVX's real Finding shapes (needs
under `recommended_action.parameters.needs`, AVX `agents/fi_fleet_health/loop.py`
`_build_booking_item`; top-level `vin` the `by_vin` index keys on, AVX `agents/tier2/writer.py`
projection), every approve goes through `q.route` (so the actions-table wiring is exercised),
the AVX fake answers per Finding with the Action the request asked for, and each refusal has a
must-succeed leg first.

Fails on the base because `fi_ground_book` doesn't exist (pairing tests: "fi_ground_book does not
exist yet"), `decide` refuses the `bookService` key (400 `invalid_body`), and `view=page` items
carry no `pairedBooking`. The no-flag tests pass on the base and must keep passing.

Reason codes (decisions.md 2026-11-02 "Booking reasons"): pairing `not_fleet_health`,
`no_booking_item`, `already_decided`, `no_dealer`, `disclosure_differs`; booking step
`booking_lookup_failed`, `booking_refused` (AVX 4xx), `booking_failed` (AVX 2xx, terminal
non-booked status), `booking_unconfirmed` (AVX 5xx / no answer / bad answer / still
`pending_execution` / anything raised after the lookup).

Run from modules/cms_ui/source/handlers/main_api/:
  env -u AWS_PROFILE -u AWS_SESSION_TOKEN AWS_ACCESS_KEY_ID=testing \\
      AWS_SECRET_ACCESS_KEY=testing AWS_ENDPOINT_URL=http://127.0.0.1:1 \\
      nice -n 19 python3 -m pytest test_fi_ground_book.py -q -p no:cacheprovider
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import unittest
import urllib.error
import urllib.parse
from decimal import Decimal
from unittest.mock import MagicMock
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_fi_action_queue import (  # noqa: E402
    DROP, NOW, STAGE_ENV, T_ACTIONS, T_FINDINGS, T_RULES, T_RUNS, TOKEN,
    FakeDynamo, FakeTable, caller, q,
)

try:
    import fi_ground_book as gb  # type: ignore[import-not-found]
except ImportError:
    gb = None  # type: ignore[assignment]

# ── Constants ──────────────────────────────────────────────────────────────────

NOW_ISO = '2026-10-03T15:00:00Z'          # test_fi_action_queue.NOW
COMPUTED = '2026-10-03T05:00:00Z'
FUTURE, PAST = '2026-10-10T05:00:00Z', '2026-10-03T14:00:00Z'
VIN, OTHER_VIN = 'MRDN0000000000015', 'MRDN0000000000099'
FLEET, OTHER_FLEET = 'FLEET-A', 'FLEET-B'
CODES = ['P0AA6']
DEALER = 'DLR-WEST-01'
DISC = 'Stop driving now. High-voltage isolation fault: the vehicle may not be safe to drive.'
FH = 'agent-fi-fleet-health'
OPERATOR_A = caller()
OPERATOR_B = caller(fleets=('FLEET-B',), sub='sub-operator-b')

# AVX `agents/tier2/schemas/action.schema.json` `status.enum`, read 2026-11-02 at AVX main
# f272bdcc. test_status_enum_matches_avx_schema re-reads it when the AVX repo is reachable.
AVX_ACTION_STATUSES = ('pending_execution', 'executed', 'in_progress', 'completed',
                       'cancelled', 'declined', 'dismissed', 'failed')
BOOKED = ('in_progress', 'executed', 'completed')
TERMINAL_NOT_BOOKED = ('cancelled', 'declined', 'dismissed', 'failed')
AVX_REPO = os.path.expanduser('~/guidance-for-agentic-vehicle-experience-on-aws')

# ── Fixtures: AVX's own shapes ────────────────────────────────────────────────


def _fh_finding(fid, subject_key, rec, *, vin=VIN, fleet=FLEET, disc=DISC,
                computed_at=COMPUTED, **over):
    """A fleet-health Finding as AVX stores it (write.build_finding + tier2 writer projection)."""
    row = {
        'finding_id': fid, 'finding_key': f'k-{fid}', 'agent_id': FH, 'agent_version': '1.0.0',
        'finding_kind': 'fleet.health.service', 'fleet_id': fleet, 'vin': vin,
        'scope': {'vin': vin}, 'severity': 'p0', 'confidence': 'low',
        'headline': f'{fid} headline', 'detail': '', 'computed_at': computed_at,
        'expires_at': FUTURE, 'subject_key': subject_key, 'inputs_hash': 'h',
        'tokens_used': Decimal('0'), 'cost_usd': Decimal('0'), 'audit_trail': [],
        'evidence': [], 'recommended_action': rec, 'disclosure_txt': disc,
    }
    row.update(over)
    return {k: v for k, v in row.items() if v is not DROP and v is not None}


def gfind(fid='GND-001', *, codes=None, vin=VIN, **over):
    """The grounding Finding (writer.build_grounding_item)."""
    rec = {'action_kind': 'ground_vehicle', 'target_system': 'cms',
           'parameters': {'vehicle_vin': vin, 'fault_codes': list(codes or CODES)}}
    return _fh_finding(fid, 'ground/1', over.pop('recommended_action', rec), vin=vin, **over)


def bfind(fid='BKG-001', *, codes=None, vin=VIN, dealer=DEALER, need_ids=None, **over):
    """The booking Finding (loop._build_booking_item): needs live in the action's parameters."""
    codes = list(codes or CODES)
    ids = need_ids if need_ids is not None else [f'fault:{c}' for c in codes]
    params = {'vehicle_vin': vin, 'urgency': 'this_week',
              'needs': [{'need_id': n, 'labor_op': f'LAB-{i}', 'description': n.split(':')[-1],
                         'pay_type': 'customer_pay'} for i, n in enumerate(ids)]}
    if dealer is not None:
        params['dealer_id'] = dealer
    rec = {'action_kind': 'book_fleet_service', 'target_system': 'dms', 'parameters': params}
    return _fh_finding(fid, 'service/1', over.pop('recommended_action', rec), vin=vin, **over)


def decided(fid, status='in_progress', fleet=FLEET, kind='book_fleet_service'):
    """An AVX Action row for a Finding's decision (contract § 4 decision id)."""
    return {'action_id': q.decision_id(fid), 'finding_id': fid, 'fleet_id': fleet,
            'action_kind': kind, 'target_system': 'dms', 'status': status,
            'decision': 'approved', 'decided_by': {'kind': 'operator', 'id': 'sub-operator-a'},
            'created_by': 'sub-operator-a', 'created_at': '2026-10-03T06:00:00Z',
            'updated_at': '2026-10-03T06:00:00Z', 'parameters': {}, 'audit_trail': []}


# ── Fakes ───────────────────────────────────────────────────────────────────────


class QueryFails(FakeTable):
    """get_item works (the grounding read); every query raises."""

    def query(self, **kwargs):  # noqa: D401
        self.queries.append({'IndexName': kwargs.get('IndexName')})
        raise RuntimeError('query failed')


class ReadsFail(FakeTable):
    """Every read raises (an unreadable actions table)."""

    def query(self, **kwargs):
        self.queries.append({'IndexName': kwargs.get('IndexName')})
        raise RuntimeError('query failed')

    def get_item(self, **kwargs):
        self.gets.append(kwargs.get('Key'))
        raise RuntimeError('get failed')


def ddb(findings=(), actions=(), *, page_size=None, findings_cls=FakeTable, actions_cls=FakeTable):
    return FakeDynamo(
        findings_cls(T_FINDINGS, findings, pk='finding_id', page_size=page_size,
                     index_keys={'by_fleet': ('fleet_id', None), 'by_vin': ('vin', None)}),
        actions_cls(T_ACTIONS, actions, pk='action_id',
                    index_keys={'by_fleet': ('fleet_id', 'updated_at')}),
        FakeTable(T_RUNS, (), pk='agent_component', sk='started_at'),
        FakeTable(T_RULES, (), pk='fleet_id', sk='rule_id'),
        FakeTable('test-fleets', [{'fleetId': f} for f in (FLEET, OTHER_FLEET)]),
    )


class Avx:
    """AVX approve, per Finding. Records every request in order.

    An answer is a status string (200 with the Action the REQUEST asked for: its action_kind,
    target_system and parameters echoed back, so nothing here is invented), an int or
    (int, body) for a raw answer, or an exception the opener raises. Unlisted Findings answer
    `completed` for a grounding and `in_progress` for a booking.
    """

    def __init__(self, answers=None):
        self.answers = dict(answers or {})
        self.requests = []

    def __call__(self, request, timeout=None):
        m = re.search(r'/findings/([^/]+)/(approve|decline)$', request.full_url)
        assert m, request.full_url
        fid = urllib.parse.unquote(m.group(1))
        sent = json.loads(request.data) if request.data else None
        self.requests.append({'fid': fid, 'verb': m.group(2), 'method': request.get_method(),
                              'auth': request.get_header('Authorization'), 'body': sent,
                              'timeout': timeout})
        default = 'in_progress' if (sent or {}).get('action_kind') == 'book_fleet_service' else 'completed'
        ans = self.answers.get(fid, default)
        if isinstance(ans, BaseException):
            raise ans
        if isinstance(ans, str):
            status, body = 200, {
                'action_id': q.decision_id(fid), 'finding_id': fid, 'status': ans,
                'decision': 'approved', 'action_kind': sent['action_kind'],
                'target_system': sent['target_system'], 'parameters': sent['parameters'],
                'decided_by': {'kind': 'operator', 'id': 'sub-operator-a'},
                'created_by': 'sub-operator-a', 'created_at': NOW_ISO, 'updated_at': NOW_ISO,
                'audit_trail': []}
        else:
            status, body = (ans, None) if isinstance(ans, int) else ans
        raw = b'' if body is None else json.dumps(body).encode()
        if status >= 400:
            raise urllib.error.HTTPError(request.full_url, status, 'x', {}, io.BytesIO(raw))
        resp = MagicMock()
        resp.status = status
        resp.read.side_effect = lambda n=-1: raw
        resp.__enter__ = lambda s: s
        resp.__exit__ = lambda s, *a: False
        return resp

    @property
    def fids(self):
        return [r['fid'] for r in self.requests]


def approve(fid, body, d, avx, c=OPERATOR_A):
    """POST .../actions/{fid}/approve through q.route, as main_api's index dispatches it."""
    raw = None if body is None else json.dumps(body)
    resp = q.route(method='POST', path=f'{q.ACTIONS_PATH}/{fid}/approve', query={},
                   raw_body=raw, headers={'Authorization': TOKEN}, caller=c, dynamodb=d,
                   environ=STAGE_ENV, opener=avx, now=NOW)
    return resp['statusCode'], (json.loads(resp['body']) if resp['body'] else None)


def by_vin_queries(d):
    return [x for x in d.Table(T_FINDINGS).queries if x.get('IndexName') == 'by_vin']


def pair(grounding, candidates, actions=None):
    assert gb is not None, 'fi_ground_book does not exist yet'
    return gb.pair_booking(grounding, candidates, actions or {}, NOW_ISO)


def acts(*rows):
    """The actions map pair_booking takes: decision id → Action row."""
    return {r['action_id']: r for r in rows}


# ── D1: pairing rule ────────────────────────────────────────────────────────────


class TestPairBooking(unittest.TestCase):
    """`pair_booking(grounding, candidates, actions, now_iso) -> (booking, reason)`.

    reason None → `booking` is the Finding to approve. Otherwise `booking` is the match the
    reason is about (`already_decided`, `no_dealer`, `disclosure_differs`) or None
    (`not_fleet_health`, `no_booking_item`). Candidates are what the `by_vin` read returns, so
    they include the grounding itself.
    """

    def assert_control(self):
        bk, reason = pair(gfind(), [gfind(), bfind()])
        self.assertIsNone(reason)
        self.assertEqual(bk['finding_id'], 'BKG-001')

    def test_control_valid_candidate_pairs(self):
        self.assert_control()

    def test_each_failed_condition_is_no_booking_item(self):
        """One condition broken per case → (None, no_booking_item)."""
        cases = {
            'other_vin': bfind(vin=OTHER_VIN),
            'other_fleet': bfind(fleet_id=OTHER_FLEET),
            'other_agent': bfind(agent_id='agent-fi-recall-warranty'),
            'not_a_booking': bfind(recommended_action={
                'action_kind': 'acknowledge_only', 'target_system': 'none', 'parameters': {}}),
            'recall_booking': bfind(recommended_action={
                'action_kind': 'book_recall_service', 'target_system': 'dms',
                'parameters': {'dealer_id': DEALER}}),
            'expired': bfind(expires_at=PAST),
            'need_for_other_code': bfind(codes=['P0A0D']),
            'need_id_not_fault_form': bfind(need_ids=['pm:P0AA6']),
            'no_needs': bfind(need_ids=[]),
        }
        for name, cand in cases.items():
            with self.subTest(name):
                self.assert_control()
                self.assertEqual(pair(gfind(), [gfind(), cand]), (None, 'no_booking_item'))

    def test_every_grounded_code_must_be_needed(self):
        """Grounding on two codes: a booking needing both (or more) pairs; one needing one doesn't."""
        two = ['P0AA6', 'P0A0D']
        bk, reason = pair(gfind(codes=two), [bfind(codes=two + ['C1234'])])
        self.assertEqual((bk['finding_id'], reason), ('BKG-001', None))
        self.assertEqual(pair(gfind(codes=two), [bfind(codes=['P0AA6'])]), (None, 'no_booking_item'))

    def test_grounding_from_another_agent_is_not_fleet_health(self):
        self.assert_control()
        g = gfind(agent_id='agent-fi-recall-warranty')
        self.assertEqual(pair(g, [g, bfind()]), (None, 'not_fleet_health'))
        self.assertEqual(pair(g, []), (None, 'not_fleet_health'))

    def test_no_candidates_is_no_booking_item(self):
        self.assertEqual(pair(gfind(), [gfind()]), (None, 'no_booking_item'))

    def test_decided_match_is_already_decided_and_named(self):
        self.assert_control()
        bk, reason = pair(gfind(), [bfind()], acts(decided('BKG-001')))
        self.assertEqual(reason, 'already_decided')
        self.assertEqual(bk['finding_id'], 'BKG-001')

    def test_already_decided_is_checked_before_dealer_and_disclosure(self):
        bk, reason = pair(gfind(), [bfind(dealer=None, disclosure_txt='other')],
                          acts(decided('BKG-001')))
        self.assertEqual(reason, 'already_decided')

    def test_undecided_older_pairs_when_newest_is_decided(self):
        old = bfind('BKG-OLD', computed_at='2026-10-02T05:00:00Z')
        new = bfind('BKG-NEW', computed_at='2026-10-03T05:00:00Z')
        bk, reason = pair(gfind(), [old, new], acts(decided('BKG-NEW')))
        self.assertEqual((bk['finding_id'], reason), ('BKG-OLD', None))

    def test_unexpired_older_pairs_when_newest_is_expired(self):
        old = bfind('BKG-OLD', computed_at='2026-10-02T05:00:00Z')
        new = bfind('BKG-NEW', computed_at='2026-10-03T05:00:00Z', expires_at=PAST)
        bk, reason = pair(gfind(), [old, new])
        self.assertEqual((bk['finding_id'], reason), ('BKG-OLD', None))

    def test_no_dealer_on_best_match(self):
        """No dealer_id (absent or blank) on the best match → no_dealer, even if an older match
        has one: the newest recommendation is the one shown, so it's the one booked or not."""
        self.assert_control()
        for dealer in (None, '', '   '):
            with self.subTest(dealer=dealer):
                bk, reason = pair(gfind(), [bfind(dealer=dealer)])
                self.assertEqual((bk['finding_id'], reason), ('BKG-001', 'no_dealer'))
        old = bfind('BKG-OLD', computed_at='2026-10-02T05:00:00Z')
        new = bfind('BKG-NEW', computed_at='2026-10-03T05:00:00Z', dealer=None)
        bk, reason = pair(gfind(), [old, new])
        self.assertEqual((bk['finding_id'], reason), ('BKG-NEW', 'no_dealer'))

    def test_no_dealer_is_checked_before_disclosure(self):
        bk, reason = pair(gfind(), [bfind(dealer=None, disclosure_txt='other')])
        self.assertEqual(reason, 'no_dealer')

    def test_disclosure_must_match_byte_for_byte(self):
        self.assert_control()
        for name, b_disc in (('differs', DISC + ' '), ('other', 'Book service soon.'),
                             ('booking_lacks_it', DROP)):
            with self.subTest(name):
                bk, reason = pair(gfind(), [bfind(disclosure_txt=b_disc)])
                self.assertEqual((bk['finding_id'], reason), ('BKG-001', 'disclosure_differs'))
        bk, reason = pair(gfind(disclosure_txt=DROP), [bfind()])
        self.assertEqual(reason, 'disclosure_differs', 'grounding lacks it, booking has it')
        bk, reason = pair(gfind(disclosure_txt=DROP), [bfind(disclosure_txt=DROP)])
        self.assertEqual((bk['finding_id'], reason), ('BKG-001', None), 'both absent pairs')

    def test_newest_computed_at_wins(self):
        old = bfind('BKG-OLD', computed_at='2026-10-02T05:00:00Z', dealer='DLR-OLD')
        new = bfind('BKG-NEW', computed_at='2026-10-03T05:00:00Z')
        for order in ([old, new], [new, old]):
            bk, reason = pair(gfind(), order)
            self.assertEqual((bk['finding_id'], reason), ('BKG-NEW', None))

    def test_tie_on_computed_at_goes_to_the_greatest_finding_id(self):
        a, z = bfind('BKG-AAA'), bfind('BKG-ZZZ')
        for order in ([a, z], [z, a]):
            bk, _ = pair(gfind(), order)
            self.assertEqual(bk['finding_id'], 'BKG-ZZZ')

    def test_malformed_candidates_are_ignored_not_raised(self):
        """Rows the by_vin read can return that aren't usable bookings never raise."""
        junk = [
            {'finding_id': 'J1'},
            {'finding_id': 'J2', 'agent_id': FH, 'vin': VIN, 'recommended_action': None},
            bfind('J3', recommended_action={'action_kind': 'book_fleet_service',
                                            'target_system': 'dms', 'parameters': None}),
            bfind('J4', recommended_action={'action_kind': 'book_fleet_service',
                                            'target_system': 'dms',
                                            'parameters': {'needs': 'fault:P0AA6'}}),
            bfind('J5', recommended_action={'action_kind': 'book_fleet_service',
                                            'target_system': 'dms',
                                            'parameters': {'needs': [None, 7, {'need_id': 3}]}}),
            bfind('J6', computed_at=DROP),
            bfind('J7', scope=DROP, vin=DROP),
            'not-a-dict', None,
        ]
        self.assertEqual(pair(gfind(), [gfind(), *junk]), (None, 'no_booking_item'))
        bk, reason = pair(gfind(), [*junk, bfind()])
        self.assertEqual((bk['finding_id'], reason), ('BKG-001', None))

# ── D3: approve with bookService ────────────────────────────────────────────────

GROUND_BODY = {'action_kind': 'ground_vehicle', 'target_system': 'cms',
               'parameters': {'vehicle_vin': VIN, 'fault_codes': CODES}}


class TestApproveBookService(unittest.TestCase):

    def ok(self, findings=None, actions=(), answers=None, **ddb_kw):
        """The must-succeed leg: flag set, booking pairs, AVX answers both."""
        d = ddb(findings if findings is not None else [gfind(), bfind()], actions, **ddb_kw)
        avx = Avx(answers)
        status, out = approve('GND-001', {'bookService': True}, d, avx)
        return status, out, avx, d

    def assert_booked_control(self):
        status, out, avx, _ = self.ok()
        self.assertEqual(status, 200, out)
        self.assertEqual(avx.fids, ['GND-001', 'BKG-001'])
        self.assertEqual(out['booking']['status'], 'booked')

    # — today's behaviour —

    def test_no_flag_is_exactly_today(self):
        """Passes on the base: one AVX call with today's body, no `booking` key, no by_vin read."""
        d, avx = ddb([gfind(), bfind()]), Avx()
        status, out = approve('GND-001', {}, d, avx)
        self.assertEqual(status, 200, out)
        self.assertEqual(avx.fids, ['GND-001'])
        self.assertEqual(avx.requests[0]['body'], GROUND_BODY)
        self.assertNotIn('booking', out)
        self.assertEqual(by_vin_queries(d), [])

    def test_false_flag_is_absent(self):
        d, avx = ddb([gfind(), bfind()]), Avx()
        status, out = approve('GND-001', {'bookService': False}, d, avx)
        self.assertEqual(status, 200, out)
        self.assertEqual(avx.fids, ['GND-001'])
        self.assertEqual(avx.requests[0]['body'], GROUND_BODY)
        self.assertNotIn('booking', out)
        self.assertEqual(by_vin_queries(d), [])

    # — where the flag is refused (400 before any AVX call) —

    def test_flag_must_be_a_boolean(self):
        self.assert_booked_control()
        for value in ('true', 1, 0, None, [], {}):
            with self.subTest(value=value):
                d, avx = ddb([gfind(), bfind()]), Avx()
                status, out = approve('GND-001', {'bookService': value}, d, avx)
                self.assertEqual((status, out['error']), (400, 'invalid_body'))
                self.assertEqual(avx.requests, [])

    def test_flag_only_on_a_fleet_health_grounding(self):
        self.assert_booked_control()
        cases = {
            'other_agent_grounding': gfind(agent_id='agent-fi-recall-warranty'),
            'fleet_health_booking': bfind('GND-001'),
            'acknowledge_only': gfind(recommended_action={
                'action_kind': 'acknowledge_only', 'target_system': 'none', 'parameters': {}}),
        }
        for name, f in cases.items():
            with self.subTest(name):
                d, avx = ddb([f, bfind()]), Avx()
                status, out = approve('GND-001', {'bookService': True}, d, avx)
                self.assertEqual((status, out['error']), (400, 'invalid_body'))
                self.assertEqual(avx.requests, [])
                self.assertEqual(by_vin_queries(d), [])

    def test_out_of_scope_caller_is_refused_as_today(self):
        self.assert_booked_control()
        d, avx = ddb([gfind(), bfind()]), Avx()
        status, out = approve('GND-001', {'bookService': True}, d, avx, c=OPERATOR_B)
        self.assertEqual((status, out['error']), (403, 'fleet_not_in_scope'))
        self.assertEqual(avx.requests, [])
        self.assertEqual(by_vin_queries(d), [])

    # — order, token, bodies —

    def test_grounding_first_then_booking_with_the_operators_token(self):
        status, out, avx, d = self.ok()
        self.assertEqual(status, 200, out)
        self.assertEqual([(r['fid'], r['verb'], r['method']) for r in avx.requests],
                         [('GND-001', 'approve', 'POST'), ('BKG-001', 'approve', 'POST')])
        self.assertEqual([r['auth'] for r in avx.requests], [TOKEN, TOKEN])
        self.assertEqual(avx.requests[0]['body'], GROUND_BODY, 'grounding body is today\'s')
        self.assertEqual(avx.requests[1]['body'], {
            'action_kind': 'book_fleet_service', 'target_system': 'dms',
            'parameters': bfind()['recommended_action']['parameters']})
        self.assertEqual(by_vin_queries(d)[0].get('value'), VIN)

    def test_grounding_parameters_override_applies_to_the_grounding_only(self):
        d, avx = ddb([gfind(), bfind()]), Avx()
        params = {'vehicle_vin': VIN, 'fault_codes': CODES, 'note': 'x'}
        status, out = approve('GND-001', {'bookService': True, 'parameters': params}, d, avx)
        self.assertEqual(status, 200, out)
        self.assertEqual(avx.requests[0]['body']['parameters'], params)
        self.assertEqual(avx.requests[1]['body']['parameters'],
                         bfind()['recommended_action']['parameters'])

    def test_every_by_vin_page_is_read(self):
        """The booking is on the last of several by_vin pages."""
        others = [gfind(f'GND-OLD-{i}', computed_at='2026-10-01T05:00:00Z') for i in range(4)]
        status, out, avx, d = self.ok([gfind(), *others, bfind()], page_size=2)
        self.assertEqual(status, 200, out)
        self.assertEqual(avx.fids, ['GND-001', 'BKG-001'])
        self.assertGreaterEqual(len(by_vin_queries(d)), 3)

    # — the grounding's answer decides the response; the booking never changes it —

    def test_grounding_not_2xx_means_no_booking_attempt(self):
        cases = {
            '404': ({'GND-001': (404, {'error': 'not_found'})}, 404, 'not_found'),
            '409': ({'GND-001': (409, {'error': 'already_decided',
                                       'action_id': q.decision_id('GND-001')})}, 409, 'already_decided'),
            '500': ({'GND-001': 500}, 502, 'avx_error'),
            'no_answer': ({'GND-001': TimeoutError('t')}, 504, 'avx_unreachable'),
            'bad_answer': ({'GND-001': (200, {'finding_id': 'SOMETHING-ELSE'})}, 502, 'avx_bad_response'),
        }
        for name, (answers, want_status, want_error) in cases.items():
            with self.subTest(name):
                status, out, avx, d = self.ok(answers=answers)
                self.assertEqual((status, out.get('error')), (want_status, want_error))
                self.assertEqual(avx.fids, ['GND-001'])
                self.assertNotIn('booking', out)
                self.assertEqual(by_vin_queries(d), [])

    def test_grounding_answer_is_the_same_with_or_without_the_booking(self):
        _, plain = approve('GND-001', {}, ddb([gfind(), bfind()]), Avx())
        status, out, _, _ = self.ok()
        self.assertEqual(status, 200)
        self.assertEqual(out['decision'], plain['decision'])
        self.assertEqual(out['item'], plain['item'])
        self.assertEqual(set(out), {'decision', 'item', 'booking'})

    # — not booked: the grounding stands, the reason is reported —

    def assert_not_booked(self, out, reason, finding_id, status=200):
        self.assertEqual(out['booking']['status'], 'not_booked', out)
        self.assertEqual(out['booking']['reason'], reason, out)
        self.assertEqual(out['booking']['findingId'], finding_id, out)
        self.assertEqual(out['decision']['findingId'], 'GND-001')

    def test_pairing_reasons_make_no_booking_call(self):
        self.assert_booked_control()
        cases = {
            'no_booking_item': ([gfind()], (), None),
            'other_fleet_only': ([gfind(), bfind(fleet_id=OTHER_FLEET)], (), None),
            'no_dealer': ([gfind(), bfind(dealer=None)], (), 'BKG-001'),
            'disclosure_differs': ([gfind(), bfind(disclosure_txt='Book service soon.')], (), 'BKG-001'),
            'already_decided': ([gfind(), bfind()], (decided('BKG-001'),), 'BKG-001'),
        }
        for name, (findings, actions, named) in cases.items():
            with self.subTest(name):
                status, out, avx, _ = self.ok(findings, actions)
                self.assertEqual(status, 200, out)
                self.assertEqual(avx.fids, ['GND-001'])
                reason = 'no_booking_item' if name == 'other_fleet_only' else name
                self.assert_not_booked(out, reason, named)
                self.assertIsNone(out['booking']['item'])

    def test_already_decided_reports_the_actions_status(self):
        status, out, _, _ = self.ok(actions=(decided('BKG-001', status='completed'),))
        self.assertEqual(status, 200, out)
        self.assertEqual(out['booking']['decision']['status'], 'completed')
        self.assertEqual(out['booking']['decision']['actionId'], q.decision_id('BKG-001'))

    def test_booking_lookup_failure(self):
        self.assert_booked_control()
        for name, kw in (('findings_query_raises', {'findings_cls': QueryFails}),
                         ('actions_unreadable', {'actions_cls': ReadsFail})):
            with self.subTest(name):
                status, out, avx, _ = self.ok(**kw)
                self.assertEqual(status, 200, out)
                self.assertEqual(avx.fids, ['GND-001'])
                self.assert_not_booked(out, 'booking_lookup_failed', None)

    def test_avx_answers_on_the_booking(self):
        """Each AVX outcome for the booking call, separately: grounding stays 200."""
        self.assert_booked_control()
        cases = {
            '400': (400, 'booking_refused'),
            '403': ((403, {'error': 'fleet_not_in_scope'}), 'booking_refused'),
            '404': ((404, {'error': 'not_found'}), 'booking_refused'),
            '409_already_decided': ((409, {'error': 'already_decided',
                                           'action_id': q.decision_id('BKG-001')}), 'already_decided'),
            '500': (500, 'booking_unconfirmed'),
            '502': ((502, {'error': 'action recorded but not dispatched'}), 'booking_unconfirmed'),
            'timeout': (TimeoutError('timed out'), 'booking_unconfirmed'),
            'url_error': (urllib.error.URLError('dns'), 'booking_unconfirmed'),
            'raises': (RuntimeError('unexpected'), 'booking_unconfirmed'),
            'bad_answer': ((200, {'finding_id': 'SOMETHING-ELSE', 'status': 'in_progress'}),
                           'booking_unconfirmed'),
            'not_json': ((200, None), 'booking_unconfirmed'),
        }
        for name, (answer, reason) in cases.items():
            with self.subTest(name):
                status, out, avx, _ = self.ok(answers={'BKG-001': answer})
                self.assertEqual(status, 200, out)
                self.assertEqual(avx.fids, ['GND-001', 'BKG-001'])
                self.assert_not_booked(out, reason, 'BKG-001')

    def test_booked_means_one_of_three_statuses(self):
        """Every AVX Action status, partitioned: booked / unconfirmed / failed."""
        self.assertEqual(set(BOOKED) | set(TERMINAL_NOT_BOOKED) | {'pending_execution'},
                         set(AVX_ACTION_STATUSES))
        for s in AVX_ACTION_STATUSES:
            with self.subTest(status=s):
                status, out, _, _ = self.ok(answers={'BKG-001': s})
                self.assertEqual(status, 200, out)
                bk = out['booking']
                self.assertEqual(bk['decision']['status'], s)
                if s in BOOKED:
                    self.assertEqual((bk['status'], bk['reason']), ('booked', None))
                    self.assertEqual(bk['item']['findingId'], 'BKG-001')
                else:
                    want = 'booking_unconfirmed' if s == 'pending_execution' else 'booking_failed'
                    self.assertEqual((bk['status'], bk['reason']), ('not_booked', want))

    def test_status_enum_matches_avx_schema(self):
        try:
            raw = subprocess.run(
                ['git', '-C', AVX_REPO, 'show', 'main:agents/tier2/schemas/action.schema.json'],
                capture_output=True, check=True, timeout=30).stdout
        except (OSError, subprocess.SubprocessError):
            self.skipTest('AVX repo not reachable here; AVX_ACTION_STATUSES is the pinned copy')
        enum = json.loads(raw)['properties']['status']['enum']
        self.assertEqual(tuple(enum), AVX_ACTION_STATUSES)

    def test_booked_response_shape(self):
        status, out, _, _ = self.ok()
        self.assertEqual(status, 200, out)
        bk = out['booking']
        self.assertEqual(set(bk), {'status', 'reason', 'findingId', 'decision', 'item'})
        self.assertEqual((bk['status'], bk['reason'], bk['findingId']), ('booked', None, 'BKG-001'))
        self.assertEqual(bk['decision']['actionId'], q.decision_id('BKG-001'))
        self.assertEqual(bk['decision']['actionKind'], 'book_fleet_service')
        self.assertEqual(bk['item']['findingId'], 'BKG-001')
        self.assertEqual(out['decision']['actionId'], q.decision_id('GND-001'))

    def test_failure_log_names_the_reason_never_the_token(self):
        self.assert_booked_control()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            status, out, _, _ = self.ok(answers={'BKG-001': (403, {'error': 'x'})})
        self.assertEqual(status, 200, out)
        logged = buf.getvalue()
        self.assertIn('fi_ground_book: booking not made reason=booking_refused', logged)
        self.assertNotIn(TOKEN, logged)
        self.assertNotIn(TOKEN.split('.')[1], logged)

# ── D2: pairedBooking on view=page grounding items ──────────────────────────────


def _walk_items(node, fid):
    """Every dict in the response that is the queue item for `fid` (items and group members)."""
    found = []
    if isinstance(node, dict):
        if node.get('findingId') == fid and 'queueStatus' in node:
            found.append(node)
        for v in node.values():
            found.extend(_walk_items(v, fid))
    elif isinstance(node, list):
        for v in node:
            found.extend(_walk_items(v, fid))
    return found


def page_items(d, fid, view='page'):
    resp = q.route(method='GET', path=q.ACTIONS_PATH, query={'view': view, 'fleetId': FLEET},
                   raw_body=None, headers={'Authorization': TOKEN}, caller=OPERATOR_A,
                   dynamodb=d, environ=STAGE_ENV, opener=Avx(), now=NOW)
    assert resp['statusCode'] == 200, resp
    found = _walk_items(json.loads(resp['body']), fid)
    assert found, f'{fid} not in the {view} response'
    return found


class TestQueuePairedBooking(unittest.TestCase):

    def paired(self, findings, actions=()):
        items = page_items(ddb(findings, actions), 'GND-001')
        values = [i.get('pairedBooking', 'ABSENT') for i in items]
        self.assertEqual(len({json.dumps(v, sort_keys=True) for v in values}), 1, values)
        return values[0]

    def test_pending_grounding_names_the_booking_it_will_make(self):
        self.assertEqual(self.paired([gfind(), bfind()]),
                         {'findingId': 'BKG-001', 'dealerId': DEALER, 'willBook': True, 'reason': None})

    def test_reasons_when_it_will_not_book(self):
        cases = {
            'no_booking_item': ([gfind()], (), {'findingId': None, 'dealerId': None}),
            'already_decided': ([gfind(), bfind()], (decided('BKG-001'),),
                                {'findingId': 'BKG-001', 'dealerId': DEALER}),
            'no_dealer': ([gfind(), bfind(dealer=None)], (), {'findingId': 'BKG-001', 'dealerId': None}),
            'disclosure_differs': ([gfind(), bfind(disclosure_txt='Book service soon.')], (),
                                   {'findingId': 'BKG-001', 'dealerId': DEALER}),
        }
        for reason, (findings, actions, ids) in cases.items():
            with self.subTest(reason):
                self.assertEqual(self.paired(findings, actions),
                                 {**ids, 'willBook': False, 'reason': reason})

    def test_page_and_approve_pick_the_same_booking(self):
        """The dialog's booking is the one the approve makes (one rule, D1/D2)."""
        findings = [gfind(), bfind('BKG-OLD', computed_at='2026-10-02T05:00:00Z', dealer='DLR-OLD'),
                    bfind('BKG-NEW')]
        self.assertEqual(self.paired(findings),
                         {'findingId': 'BKG-NEW', 'dealerId': DEALER, 'willBook': True, 'reason': None})
        avx = Avx()
        status, out = approve('GND-001', {'bookService': True}, ddb(findings), avx)
        self.assertEqual(status, 200, out)
        self.assertEqual(avx.fids, ['GND-001', 'BKG-NEW'])

    def test_only_pending_fleet_health_groundings_carry_it(self):
        self.assertIsInstance(self.paired([gfind(), bfind()]), dict)  # control: the field exists
        d = ddb([gfind(), bfind()])
        for item in page_items(d, 'BKG-001'):
            self.assertNotIn('pairedBooking', item, 'a booking item')
        decided_ground = page_items(ddb([gfind(), bfind()], (decided('GND-001', status='completed',
                                                                   kind='ground_vehicle'),)),
                                    'GND-001')
        for item in decided_ground:
            self.assertNotIn('pairedBooking', item, 'a decided grounding')

    def test_other_views_unchanged(self):
        """view=full is untouched. view=top carries the field since Group 4 (task 4.1a,
        pinned in test_fi_ground_book_top.py)."""
        self.assertIsInstance(self.paired([gfind(), bfind()]), dict)  # control: the field exists
        for view in ('full',):
            with self.subTest(view):
                for item in page_items(ddb([gfind(), bfind()]), 'GND-001', view=view):
                    self.assertNotIn('pairedBooking', item)


class TestBookingTimeBudget(unittest.TestCase):
    """Architect, Group 2: the booking call gets only the time left before
    BOOKING_DEADLINE_S, so a slow grounding can't push the request past API Gateway's 29 s."""

    def _run(self, ticks):
        clock = iter(ticks)
        d, avx = ddb([gfind(), bfind()]), Avx()
        with unittest.mock.patch.object(q, '_clock', lambda: next(clock)):
            status, out = approve('GND-001', {'bookService': True}, d, avx)
        return status, out, avx

    def test_fast_grounding_leaves_the_booking_most_of_the_budget(self):
        status, out, avx = self._run([100.0, 100.5])
        self.assertEqual((status, out['booking']['status']), (200, 'booked'))
        self.assertEqual(avx.requests[0]['timeout'], q.AVX_TIMEOUT_SECONDS)
        self.assertEqual(avx.requests[1]['timeout'], q.BOOKING_DEADLINE_S - 0.5)

    def test_slow_grounding_shrinks_the_booking_timeout(self):
        status, out, avx = self._run([100.0, 124.0])
        self.assertEqual(status, 200)
        self.assertEqual(avx.requests[1]['timeout'], 2.0)

    def test_budget_spent_still_tries_with_one_second(self):
        status, out, avx = self._run([100.0, 140.0])
        self.assertEqual(status, 200)
        self.assertEqual(avx.requests[1]['timeout'], 1.0)
        self.assertLessEqual(q.AVX_TIMEOUT_SECONDS + 1 + 2, 29, 'grounding + booking floor + lookups')


class TestByVinBackstop(unittest.TestCase):
    """Architect, Group 2: a by_vin read that never stops paging is a lookup failure, never a
    pairing over a partial list."""

    def test_backstop_is_lookup_failed(self):
        d, avx = ddb([gfind(), bfind()]), Avx()
        status, out = approve('GND-001', {'bookService': True}, d, avx)
        self.assertEqual(out['booking']['status'], 'booked')     # control
        d, avx = ddb([gfind(), bfind()]), Avx()
        with unittest.mock.patch.object(q, 'MAX_PAGES', 0):
            status, out = approve('GND-001', {'bookService': True}, d, avx)
        self.assertEqual(status, 200)
        self.assertEqual(out['decision']['findingId'], 'GND-001')
        self.assertEqual((out['booking']['status'], out['booking']['reason']),
                         ('not_booked', 'booking_lookup_failed'))
        self.assertEqual(avx.fids, ['GND-001'])


class TestBookingNeverRaises(unittest.TestCase):
    """Architect, Group 2: anything raised after the lookup (here: building the booked item from
    AVX's answer) is `booking_unconfirmed`, and the grounding's 200 stands."""

    def test_raise_after_avx_answer_is_unconfirmed(self):
        d, avx = ddb([gfind(), bfind()]), Avx()
        status, out = approve('GND-001', {'bookService': True}, d, avx)
        self.assertEqual(out['booking']['status'], 'booked')     # control
        real = q.queue_item

        def boom(finding, *a, **kw):
            if finding.get('finding_id') == 'BKG-001':
                raise ValueError('unexpected AVX shape')
            return real(finding, *a, **kw)

        d, avx = ddb([gfind(), bfind()]), Avx()
        with unittest.mock.patch.object(q, 'queue_item', boom):
            status, out = approve('GND-001', {'bookService': True}, d, avx)
        self.assertEqual(status, 200)
        self.assertEqual(out['decision']['findingId'], 'GND-001')
        self.assertEqual((out['booking']['status'], out['booking']['reason'], out['booking']['findingId']),
                         ('not_booked', 'booking_unconfirmed', 'BKG-001'))


class TestQueueModuleLoadsAlone(unittest.TestCase):
    """Architect, Group 2: CMS's vehicle snapshot Lambda bundles fi_action_queue.py without
    fi_ground_book.py (deployment/stacks/vehicle_snapshot_stack.py), so the module must import
    with nothing else beside it."""

    def test_imports_without_fi_ground_book(self):
        import shutil
        import tempfile
        here = os.path.dirname(os.path.abspath(__file__))
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copy(os.path.join(here, 'fi_action_queue.py'), tmp)
            env = {k: v for k, v in os.environ.items() if k != 'PYTHONPATH'}
            proc = subprocess.run(
                [sys.executable, '-c', 'import sys; sys.path.insert(0, "."); import fi_action_queue'],
                cwd=tmp, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])


class TestPairBookingEmptyKeys(unittest.TestCase):
    """Architect, Group 2 (stricter than 1.2): a missing VIN, fleet or code on the grounding
    never matches a candidate missing the same field (None == None is not a pairing)."""

    def assert_control(self):
        self.assertEqual(pair(gfind(), [bfind()])[1], None)

    def test_no_vin_on_either_side(self):
        self.assert_control()
        self.assertEqual(pair(gfind(vin=None), [bfind(vin=None)]), (None, 'no_booking_item'))

    def test_no_fleet_on_either_side(self):
        self.assert_control()
        self.assertEqual(pair(gfind(fleet=None), [bfind(fleet=None)]), (None, 'no_booking_item'))

    def test_grounding_with_no_fault_codes(self):
        self.assert_control()
        g = gfind(recommended_action={'action_kind': 'ground_vehicle', 'target_system': 'cms',
                                      'parameters': {'vehicle_vin': VIN, 'fault_codes': []}})
        self.assertEqual(pair(g, [bfind()]), (None, 'no_booking_item'))

    def test_candidate_without_finding_id_is_ignored(self):
        self.assert_control()
        self.assertEqual(pair(gfind(), [bfind(finding_id=None)]), (None, 'no_booking_item'))



# ── 3.1c: fleet_health group members carry actionKind + pairedBooking ──────────


def _page_body(findings=(), actions=(), *, view='page'):
    resp = q.route(method='GET', path=q.ACTIONS_PATH, query={'view': view, 'fleetId': FLEET},
                   raw_body=None, headers={'Authorization': TOKEN}, caller=OPERATOR_A,
                   dynamodb=ddb(findings, actions), environ=STAGE_ENV, opener=Avx(), now=NOW)
    assert resp['statusCode'] == 200, resp
    return json.loads(resp['body'])


def _fh_groups(findings=(), actions=()):
    return [g for g in (_page_body(findings, actions).get('groups') or [])
            if g.get('groupType') == 'fleet_health']


class TestPageGroupMembersFleetHealth(unittest.TestCase):
    """3.1c: _compute_page_groups fleet_health members carry actionKind and pairedBooking
    only when the member item has pairedBooking (grounding with paired booking candidate).
    view=top must not expose either field in its group member shapes.
    """

    def test_control_booking_group_members_carry_neither_field(self):
        """Must-succeed control: two book_fleet_service items share codes+dealer → one group.
        Their members have no pairedBooking (booking items are not groundings), so the new
        fields must be absent."""
        b2 = bfind('BKG-002', vin=OTHER_VIN)
        groups = _fh_groups([bfind(), b2])
        self.assertEqual(len(groups), 1, groups)
        for m in groups[0]['members']:
            self.assertNotIn('pairedBooking', m, m)
            self.assertNotIn('actionKind', m, m)

    def test_grounding_with_booking_candidate_carries_actionKind_and_pairedBooking(self):
        g2 = gfind('GND-002', vin=OTHER_VIN)
        b2 = bfind('BKG-002', vin=OTHER_VIN)
        groups = _fh_groups([gfind(), g2, bfind(), b2])
        # Two fleet_health groups form: one ground_vehicle, one book_fleet_service.
        gnd_groups = [g for g in groups if 'GND-001' in g['memberIds']]
        self.assertEqual(len(gnd_groups), 1, groups)
        members = gnd_groups[0]['members']
        self.assertEqual(len(members), 2, members)
        for m in members:
            self.assertIn('actionKind', m, m)
            self.assertEqual(m['actionKind'], 'ground_vehicle')
            self.assertIn('pairedBooking', m, m)
            self.assertIsInstance(m['pairedBooking'], dict)

    def test_grounding_without_booking_candidate_still_carries_both_fields(self):
        # pairedBooking is still set (willBook=False, reason=no_booking_item), so the
        # member dict carries it too.
        g2 = gfind('GND-002', vin=OTHER_VIN)
        groups = _fh_groups([gfind(), g2])   # no bfind → reason=no_booking_item
        self.assertEqual(len(groups), 1, groups)
        for m in groups[0]['members']:
            self.assertIn('actionKind', m, m)
            self.assertEqual(m['actionKind'], 'ground_vehicle')
            self.assertIn('pairedBooking', m, m)
            self.assertFalse(m['pairedBooking']['willBook'])

    def test_view_top_group_members_carry_both_fields(self):
        # Group 4 (task 4.1a): view=top attaches pairedBooking before grouping, so its grounding
        # group members carry both fields, as view=page's do (test_fi_ground_book_top.py).
        g2 = gfind('GND-002', vin=OTHER_VIN)
        b2 = bfind('BKG-002', vin=OTHER_VIN)
        body = _page_body([gfind(), g2, bfind(), b2], view='top')
        top_items = body.get('items', [])
        # Find the row whose .group is set (the lead item of the collapsed group).
        group_rows = [i for i in top_items if isinstance(i.get('group'), dict)]
        self.assertTrue(group_rows, 'no group row in view=top items')
        for row in group_rows:
            grounding = row['group'].get('actionKind') == 'ground_vehicle'
            for m in row['group'].get('members', []):
                self.assertEqual('pairedBooking' in m, grounding, m)
                self.assertEqual('actionKind' in m, grounding, m)

    def test_pairedBooking_in_group_members_matches_item_level_pairedBooking(self):
        # The group member's pairedBooking comes from the same pairing as view=page items.
        # Here: all four VINs form two pairs, each member's pairedBooking.willBook is True.
        g2 = gfind('GND-002', vin=OTHER_VIN)
        b2 = bfind('BKG-002', vin=OTHER_VIN)
        groups = _fh_groups([gfind(), g2, bfind(), b2])
        gnd_groups = [g for g in groups if 'GND-001' in g['memberIds']]
        self.assertEqual(len(gnd_groups), 1, groups)
        for m in gnd_groups[0]['members']:
            # Each grounding has a paired booking candidate so willBook must be True.
            self.assertTrue(m['pairedBooking']['willBook'], m)
            # The pairedBooking findingId must be a booking for the same VIN.
            fid = m['pairedBooking']['findingId']
            # GND-001 pairs with BKG-001; GND-002 with BKG-002.
            self.assertIn(fid, ('BKG-001', 'BKG-002'), m)


if __name__ == '__main__':
    unittest.main()
