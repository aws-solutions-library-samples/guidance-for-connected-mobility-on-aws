"""Cross-layer contract for the action-queue panel's ground-and-book path (Fix Group 6-1 F4).

Review cycle 1 frontend W6: the panel and group-card tests built the `view=page` answer and the
approve answer's `booking` by hand, and the 3.1b defect shipped past green UI tests on exactly that
path. This file writes main_api's own answers to
`frontend/src/components/fleet-intelligence/action-queue/groundBookPageContract.json`; the vitest
`action-queue/__tests__/groundBookPageContract.test.tsx` drives `ActionQueuePanel` from it.

Regenerate with REGENERATE_GROUND_BOOK_PAGE_CONTRACT=1.

Corpora:
- `single`: GND-001 (lone grounding, will book at DLR-WEST-01) and BKG-001 (its booking).
- `group`: GND-002 + GND-003 (a grounding group: GND-002 will book, GND-003's booking has no
  dealer) and their bookings BKG-002, BKG-003 (single items: different dealers).
- `lone_no_dealer` (Fix Group 6-2 G2 W1): GND-004, a lone grounding whose booking BKG-004 has no
  dealer, so it is grounded and not booked.
- `bookings` (G2): BKG-005 + BKG-006, a booking group (same fault, same dealer), no groundings.
- `paired_booking_group` (G2 W4): GND-007, a lone grounding whose booking BKG-007 sits in a booking
  group with BKG-008 (same fault, same dealer).
Approve answers (bookService: true), keyed by finding id: GND-001, GND-002, GND-003 as AVX answers
by default (grounding `completed`, booking `in_progress`); `GND-001-not-made`: GND-001 when AVX
answers the grounding `declined` (CMS refused it), so no booking is attempted. GND-004: grounded,
`not_booked` / `no_dealer`. BKG-005, BKG-006: plain approves (no flag) of the booking group.
`GND-003-not-made`: GND-003 when AVX answers its grounding `declined` (a group member not grounded).
`GND-003-pending` (Fix Group 6-3, review cycle 3 frontend W1): GND-003 when AVX answers its grounding
`pending_execution` (recorded, not yet made): the item reads `approved` and the booking
`grounding_not_made`, so the card must not count it as grounded.
`errors` (G2 W2): `GND-003-unreachable` is main_api's answer (status and body) when AVX can't be
reached for GND-003's grounding.
"""
from __future__ import annotations

import json
import os
import sys
import unittest
import urllib.error
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_fi_ground_book import Avx, OTHER_VIN, _page_body, approve, bfind, ddb, gfind  # noqa: E402

CONTRACT_PATH = (Path(__file__).parent / '../../frontend/src/components/fleet-intelligence/action-queue/'
                 'groundBookPageContract.json').resolve()
VIN_3 = 'MRDN00000000000CD'
VIN_4, VIN_5, VIN_6 = 'MRDN00000000000CE', 'MRDN00000000000CF', 'MRDN00000000000DA'
VIN_7, VIN_8 = 'MRDN00000000000DB', 'MRDN00000000000DC'


def single_corpus() -> list:
    return [gfind('GND-001'), bfind('BKG-001')]


def group_corpus() -> list:
    return [gfind('GND-002', vin=OTHER_VIN), gfind('GND-003', vin=VIN_3),
            bfind('BKG-002', vin=OTHER_VIN),
            bfind('BKG-003', vin=VIN_3, dealer=None)]


def lone_no_dealer_corpus() -> list:
    return [gfind('GND-004', vin=VIN_4), bfind('BKG-004', vin=VIN_4, dealer=None)]


def bookings_corpus() -> list:
    return [bfind('BKG-005', vin=VIN_5), bfind('BKG-006', vin=VIN_6)]


def paired_booking_group_corpus() -> list:
    return [gfind('GND-007', vin=VIN_7), bfind('BKG-007', vin=VIN_7),
            bfind('BKG-008', vin=VIN_8)]


def _approve(corpus, fid, answers=None, body=None) -> dict:
    status, out = approve(fid, {'bookService': True} if body is None else body, ddb(corpus), Avx(answers))
    assert status == 200, (fid, status, out)
    return out


def _approve_error(corpus, fid, answers) -> dict:
    status, out = approve(fid, {'bookService': True}, ddb(corpus), Avx(answers))
    assert status >= 400, (fid, status, out)
    return {'status': status, 'body': out}


def contract() -> dict:
    return {
        'page': {'single': _page_body(single_corpus(), view='page'),
                 'group': _page_body(group_corpus(), view='page'),
                 'lone_no_dealer': _page_body(lone_no_dealer_corpus(), view='page'),
                 'bookings': _page_body(bookings_corpus(), view='page'),
                 'paired_booking_group': _page_body(paired_booking_group_corpus(), view='page')},
        'approve': {
            'GND-001': _approve(single_corpus(), 'GND-001'),
            'GND-001-not-made': _approve(single_corpus(), 'GND-001', {'GND-001': 'declined'}),
            'GND-002': _approve(group_corpus(), 'GND-002'),
            'GND-003': _approve(group_corpus(), 'GND-003'),
            'GND-003-not-made': _approve(group_corpus(), 'GND-003', {'GND-003': 'declined'}),
            'GND-003-pending': _approve(group_corpus(), 'GND-003', {'GND-003': 'pending_execution'}),
            'GND-004': _approve(lone_no_dealer_corpus(), 'GND-004'),
            'BKG-005': _approve(bookings_corpus(), 'BKG-005', body={}),
            'BKG-006': _approve(bookings_corpus(), 'BKG-006', body={}),
            'GND-007': _approve(paired_booking_group_corpus(), 'GND-007'),
        },
        'errors': {
            'GND-003-unreachable': _approve_error(group_corpus(), 'GND-003',
                                                  {'GND-003': urllib.error.URLError('down')}),
        },
    }


class TestPageContract(unittest.TestCase):

    def test_contract(self):
        body = contract()
        if os.environ.get('REGENERATE_GROUND_BOOK_PAGE_CONTRACT') == '1':
            CONTRACT_PATH.write_text(json.dumps(body, indent=2, sort_keys=True) + '\n')
        self.assertEqual(json.loads(CONTRACT_PATH.read_text()), body,
                         'main_api changed: regenerate the contract and re-run the panel vitest')

    def test_the_cases_the_vitest_names(self):
        c = contract()
        single = {i['findingId']: i for i in c['page']['single']['items']}
        self.assertTrue(single['GND-001']['pairedBooking']['willBook'])
        groups = [g for g in c['page']['group']['groups'] if g['groupType'] == 'fleet_health']
        self.assertEqual(len(groups), 1, groups)
        self.assertEqual({m['findingId']: m['pairedBooking']['reason'] for m in groups[0]['members']},
                         {'GND-002': None, 'GND-003': 'no_dealer'})
        a = c['approve']
        self.assertEqual(a['GND-001']['booking']['status'], 'booked')
        self.assertEqual(a['GND-002']['booking']['status'], 'booked')
        self.assertEqual((a['GND-003']['booking']['status'], a['GND-003']['booking']['reason']),
                         ('not_booked', 'no_dealer'))
        self.assertEqual(a['GND-001-not-made']['booking']['reason'], 'grounding_not_made')
        self.assertEqual(a['GND-001-not-made']['item']['queueStatus'], 'refused')
        # G2: a lone grounding made and not booked; its booking stays its own queue item.
        lone = {i['findingId']: i for i in c['page']['lone_no_dealer']['items']}
        self.assertEqual(lone['GND-004']['pairedBooking']['reason'], 'no_dealer')
        self.assertEqual(a['GND-004']['item']['queueStatus'], 'executed')
        self.assertEqual((a['GND-004']['booking']['status'], a['GND-004']['booking']['reason']),
                         ('not_booked', 'no_dealer'))
        # G2 W4: the booked answers carry the booking's own item, decided.
        for g, b in (('GND-001', 'BKG-001'), ('GND-002', 'BKG-002')):
            self.assertEqual(a[g]['booking']['findingId'], b)
            self.assertEqual(a[g]['booking']['item']['findingId'], b)
            self.assertNotEqual(a[g]['booking']['item']['queueStatus'], 'pending')
        # G2: a booking group (server fleet_health group of book_fleet_service members).
        bgroups = [g for g in c['page']['bookings']['groups'] if g['groupType'] == 'fleet_health']
        self.assertEqual(len(bgroups), 1, c['page']['bookings']['groups'])
        self.assertEqual(sorted(m['findingId'] for m in bgroups[0]['members']), ['BKG-005', 'BKG-006'])
        self.assertEqual({a['BKG-005']['item']['queueStatus'], a['BKG-006']['item']['queueStatus']}, {'approved'})
        self.assertNotIn('booking', a['BKG-005'])
        pgroups = [g for g in c['page']['paired_booking_group']['groups'] if g['groupType'] == 'fleet_health']
        self.assertEqual([sorted(m['findingId'] for m in g['members']) for g in pgroups], [['BKG-007', 'BKG-008']])
        self.assertEqual(a['GND-007']['booking']['item']['findingId'], 'BKG-007')
        self.assertEqual((a['GND-003-not-made']['item']['queueStatus'], a['GND-003-not-made']['booking']['reason']),
                         ('refused', 'grounding_not_made'))
        # Fix Group 6-3: a grounding recorded and not yet made reads approved, and the route says
        # it wasn't made (the vitest's "Grounded 1 of 2 cars" case).
        p = a['GND-003-pending']
        self.assertEqual((p['item']['queueStatus'], p['booking']['status'], p['booking']['reason']),
                         ('approved', 'not_booked', 'grounding_not_made'))
        e = c['errors']['GND-003-unreachable']
        self.assertEqual((e['status'], e['body']['error']), (504, 'avx_unreachable'))


if __name__ == '__main__':
    unittest.main()
