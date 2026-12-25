"""Fix Group 6-1 F1 (spec 2026-11-02-fi-ground-book-return, review cycle 1 backend W1 + Suggestions).

- The booking runs only after a grounding AVX answers as made (`in_progress`, `executed`,
  `completed`). Any other 2xx status answers `not_booked` / `grounding_not_made` with no
  `by_vin` read and no second AVX call (spec D3 step 2, amended 2026-11-03).
- One not-booked log line per approve, naming the grounding and booking finding ids, never the token.
- A grounding with no top-level `vin` answers `no_booking_item` without querying (as view=page does).

Run from modules/cms_ui/source/handlers/main_api/ with /tmp/2026-11-02-fi-ground-book-return-run.sh.
"""
from __future__ import annotations

import contextlib
import io
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_fi_ground_book import (  # noqa: E402
    TOKEN, Avx, approve, bfind, by_vin_queries, ddb, gfind,
)

MADE = ('in_progress', 'executed', 'completed')
NOT_MADE = ('pending_execution', 'declined', 'failed', 'cancelled', 'dismissed')


class TestBookOnlyAfterAGroundingThatWasMade(unittest.TestCase):

    def _run(self, grounding_status):
        d, avx = ddb([gfind(), bfind()]), Avx({'GND-001': grounding_status})
        status, out = approve('GND-001', {'bookService': True}, d, avx)
        return status, out, avx, d

    def test_made_statuses_book(self):
        for s in MADE:
            with self.subTest(s):
                status, out, avx, _ = self._run(s)
                self.assertEqual(status, 200, out)
                self.assertEqual(out['booking']['status'], 'booked')
                self.assertEqual(avx.fids, ['GND-001', 'BKG-001'])

    def test_not_made_statuses_never_book(self):
        status, out, avx, _ = self._run('completed')
        self.assertEqual((status, out['booking']['status']), (200, 'booked'))  # control
        for s in NOT_MADE:
            with self.subTest(s):
                status, out, avx, d = self._run(s)
                self.assertEqual(status, 200, out)
                self.assertEqual(out['decision']['findingId'], 'GND-001')
                self.assertEqual(out['booking'], {'status': 'not_booked', 'reason': 'grounding_not_made',
                                                  'findingId': None, 'decision': None, 'item': None})
                self.assertEqual(avx.fids, ['GND-001'], 'no booking call')
                self.assertEqual(by_vin_queries(d), [], 'no by_vin read')

    def test_unknown_status_never_books(self):
        status, out, avx, _ = self._run('something_new')
        self.assertEqual(out['booking']['reason'], 'grounding_not_made')
        self.assertEqual(avx.fids, ['GND-001'])

    def test_no_flag_still_one_call(self):
        d, avx = ddb([gfind(), bfind()]), Avx({'GND-001': 'declined'})
        status, out = approve('GND-001', {}, d, avx)
        self.assertEqual(status, 200)
        self.assertNotIn('booking', out)
        self.assertEqual(avx.fids, ['GND-001'])


class TestNotBookedLogLine(unittest.TestCase):

    def _logged(self, findings, answers):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            status, out = approve('GND-001', {'bookService': True}, ddb(findings), Avx(answers))
        self.assertEqual(status, 200, out)
        return out, buf.getvalue()

    def test_names_both_ids_and_never_the_token(self):
        out, logged = self._logged([gfind(), bfind()], {'BKG-001': 409})
        self.assertEqual(out['booking']['reason'], 'booking_refused')
        lines = [ln for ln in logged.splitlines() if 'booking not made' in ln]
        self.assertEqual(lines, ['fi_ground_book: booking not made reason=booking_refused '
                                 'groundingFindingId=GND-001 bookingFindingId=BKG-001'])
        self.assertNotIn(TOKEN, logged)
        self.assertNotIn(TOKEN.split('.')[1], logged)

    def test_grounding_not_made_is_logged_once(self):
        out, logged = self._logged([gfind(), bfind()], {'GND-001': 'declined'})
        lines = [ln for ln in logged.splitlines() if 'booking not made' in ln]
        self.assertEqual(lines, ['fi_ground_book: booking not made reason=grounding_not_made '
                                 'groundingFindingId=GND-001 bookingFindingId=None'])

    def test_booked_logs_nothing(self):
        out, logged = self._logged([gfind(), bfind()], {})
        self.assertEqual(out['booking']['status'], 'booked')  # control
        self.assertNotIn('booking not made', logged)


class TestGroundingWithoutVin(unittest.TestCase):

    def test_no_vin_is_no_booking_item_without_a_query(self):
        d, avx = ddb([gfind(), bfind()]), Avx()
        status, out = approve('GND-001', {'bookService': True}, d, avx)
        self.assertEqual(out['booking']['status'], 'booked')  # control
        grounding = gfind()
        del grounding['vin']
        grounding['scope'] = {'fleet_id': 'FLEET-A'}
        d, avx = ddb([grounding, bfind()]), Avx()
        status, out = approve('GND-001', {'bookService': True}, d, avx)
        self.assertEqual(status, 200, out)
        self.assertEqual(out['booking']['reason'], 'no_booking_item')
        self.assertEqual(by_vin_queries(d), [])
        self.assertEqual(avx.fids, ['GND-001'])


class _OddStatusAvx(Avx):
    """AVX answering the grounding 200 with a `status` outside its schema (a list, a dict, a number)."""

    def __init__(self, odd, answers=None):
        super().__init__(answers)
        self.odd = odd

    def __call__(self, request, timeout=None):
        resp = super().__call__(request, timeout)
        if self.requests[-1]['fid'] == 'GND-001':
            import json as _json
            body = _json.loads(resp.read())
            body['status'] = self.odd
            raw = _json.dumps(body).encode()
            resp.read.side_effect = lambda n=-1: raw
        return resp


class TestNonStringGroundingStatus(unittest.TestCase):
    """Fix Group 6-2 G1 (review cycle 2 backend Warning): the grounding-made check can't raise.

    A 2xx grounding whose `status` isn't a string answers 200 with `grounding_not_made`, no
    by_vin read and no booking call, never a 500 for a grounding AVX answered 2xx.
    """

    def test_control_executed_books(self):
        d, avx = ddb([gfind(), bfind()]), _OddStatusAvx('executed')
        status, out = approve('GND-001', {'bookService': True}, d, avx)
        self.assertEqual((status, out['booking']['status']), (200, 'booked'), out)
        self.assertEqual(avx.fids, ['GND-001', 'BKG-001'])

    def test_non_string_status_is_not_made(self):
        for odd in (['executed'], {'status': 'executed'}, 1, None):
            with self.subTest(odd=odd):
                d, avx = ddb([gfind(), bfind()]), _OddStatusAvx(odd)
                status, out = approve('GND-001', {'bookService': True}, d, avx)
                self.assertEqual(status, 200, out)
                self.assertEqual(out['decision']['findingId'], 'GND-001')
                self.assertEqual(out['booking'], {'status': 'not_booked', 'reason': 'grounding_not_made',
                                                  'findingId': None, 'decision': None, 'item': None})
                self.assertEqual(avx.fids, ['GND-001'], 'no booking call')
                self.assertEqual(by_vin_queries(d), [], 'no by_vin read')


if __name__ == '__main__':
    unittest.main()
