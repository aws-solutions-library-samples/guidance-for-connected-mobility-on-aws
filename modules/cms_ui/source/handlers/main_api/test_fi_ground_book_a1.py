"""Security review 6.2 Suggestion A1 (spec 2026-11-02-fi-ground-book-return, prompt 235).

`_approve_booking` runs CMS's check 1 (`_write_fleet_check`) on the paired booking's own fleet
before the second AVX call, as `decide` does for the grounding. `pair_booking` already requires
the grounding's fleet, so these tests stand in a pairing that returned another fleet's booking
(the case the check exists for) by patching `pair_booking`, with a same-fleet control.

A refusal answers `not_booked` / `booking_refused` with the booking's id, makes no booking call,
keeps the grounding's own answer, and logs one fleet-check line (ids only, never the token).

Run from modules/cms_ui/source/handlers/main_api/ with /tmp/2026-11-02-fi-ground-book-return-run.sh.
"""
from __future__ import annotations

import contextlib
import io
import os
import sys
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_fi_action_queue import ADMIN  # noqa: E402
from test_fi_ground_book import (  # noqa: E402
    FLEET, OTHER_FLEET, OPERATOR_A, TOKEN, Avx, approve, bfind, ddb, gb, gfind,
)

FLEET_CHECK_LINE = 'fi_ground_book: booking fleet check refused bookingFindingId=BKG-009'


def _no_fleet_booking():
    """A booking Finding with neither a top-level fleet_id nor scope.fleet_id."""
    b = bfind('BKG-009')
    del b['fleet_id']
    b['scope'] = {'vin': b['vin']}
    return b


class TestBookingFleetCheck(unittest.TestCase):

    def _approve_paired_with(self, booking, c=OPERATOR_A):
        """Approve GND-001 with bookService while pair_booking answers `booking` as the pair."""
        d, avx = ddb([gfind(), bfind(), booking]), Avx()
        buf = io.StringIO()
        with unittest.mock.patch.object(gb, 'pair_booking', lambda *a, **k: (booking, None)), \
                contextlib.redirect_stdout(buf):
            status, out = approve('GND-001', {'bookService': True}, d, avx, c=c)
        return status, out, avx, buf.getvalue()

    def test_control_same_fleet_pair_books(self):
        status, out, avx, logged = self._approve_paired_with(bfind('BKG-009', fleet_id=FLEET))
        self.assertEqual(status, 200, out)
        self.assertEqual(out['booking']['status'], 'booked')
        self.assertEqual(out['booking']['findingId'], 'BKG-009')
        self.assertEqual(avx.fids, ['GND-001', 'BKG-009'])
        self.assertNotIn('fleet check refused', logged)

    def test_other_fleet_pair_is_refused_without_a_booking_call(self):
        status, out, avx, logged = self._approve_paired_with(bfind('BKG-009', fleet_id=OTHER_FLEET))
        self.assertEqual(status, 200, out)
        self.assertEqual(out['decision']['findingId'], 'GND-001')  # the grounding's answer stands
        self.assertEqual(out['booking'], {'status': 'not_booked', 'reason': 'booking_refused',
                                          'findingId': 'BKG-009', 'decision': None, 'item': None})
        self.assertEqual(avx.fids, ['GND-001'], 'no booking call')
        lines = logged.splitlines()
        self.assertEqual([ln for ln in lines if 'fleet check refused' in ln], [FLEET_CHECK_LINE])
        self.assertEqual([ln for ln in lines if 'booking not made' in ln],
                         ['fi_ground_book: booking not made reason=booking_refused '
                          'groundingFindingId=GND-001 bookingFindingId=BKG-009'])
        self.assertNotIn(TOKEN, logged)
        self.assertNotIn(TOKEN.split('.')[1], logged)

    def test_booking_without_a_fleet_is_refused(self):
        status, out, avx, logged = self._approve_paired_with(_no_fleet_booking())
        self.assertEqual(status, 200, out)
        self.assertEqual(out['booking']['reason'], 'booking_refused')
        self.assertEqual(avx.fids, ['GND-001'], 'no booking call')
        self.assertIn(FLEET_CHECK_LINE, logged.splitlines())

    def test_unscoped_admin_is_checked_as_the_grounding_is(self):
        """Same rule as the grounding's check (no membership requirement): an unscoped
        platform-admin who may ground FLEET-A may book on it too."""
        status, out, avx, _ = self._approve_paired_with(bfind('BKG-009', fleet_id=FLEET), c=ADMIN)
        self.assertEqual(status, 200, out)
        self.assertEqual(out['booking']['status'], 'booked')
        self.assertEqual(avx.fids, ['GND-001', 'BKG-009'])

    def test_real_pairing_still_books(self):
        """No patch: the real pair_booking's same-fleet pair passes the check (a check that refused
        every booking would pass the refusal tests above)."""
        d, avx = ddb([gfind(), bfind()]), Avx()
        status, out = approve('GND-001', {'bookService': True}, d, avx)
        self.assertEqual((status, out['booking']['status']), (200, 'booked'), out)
        self.assertEqual(avx.fids, ['GND-001', 'BKG-001'])

    def test_real_pairing_with_the_fleet_only_in_scope_books(self):
        """The check reads the booking's fleet the way decide and pair_booking do (`_finding_fleet`:
        top-level `fleet_id`, else `scope.fleet_id`). Review A1B1 cycle 1 Suggestion 1, mutant R1."""
        g, b = gfind(), bfind()
        for row in (g, b):
            del row['fleet_id']
            row['scope'] = {'vin': row['vin'], 'fleet_id': FLEET}
        d, avx = ddb([g, b]), Avx()
        status, out = approve('GND-001', {'bookService': True}, d, avx)
        self.assertEqual((status, out['booking']['status']), (200, 'booked'), out)
        self.assertEqual(avx.fids, ['GND-001', 'BKG-001'])


if __name__ == '__main__':
    unittest.main()
