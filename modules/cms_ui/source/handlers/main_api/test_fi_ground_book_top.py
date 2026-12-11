"""Ground-and-book on the overview tile's read (spec 2026-11-02-fi-ground-book-return D2, task 4.1a).

`view=top` items that are pending fleet-health groundings carry the same `pairedBooking` as
`view=page` (one helper, one pairing rule), and a `view=top` fleet-health group's members carry
`actionKind` + `pairedBooking` when the member item does, as `view=page` group members do (3.1c).
Every other `view=top` shape is unchanged.

Run from modules/cms_ui/source/handlers/main_api/ with the spec's runner
(/tmp/2026-11-02-fi-ground-book-return-run.sh . test_fi_ground_book_top.py -q).
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_fi_ground_book import (  # noqa: E402
    DEALER, OTHER_VIN, _page_body, bfind, decided, gfind,
)

OTHER_VIN_2 = 'MRDN00000000000AB'


def _items_by_id(body: dict) -> dict:
    return {i['findingId']: i for i in body.get('items', [])}


def _page_paired(findings, actions=()) -> dict:
    """findingId -> pairedBooking over every view=page item and group member that carries one."""
    body = _page_body(findings, actions, view='page')
    out = {i['findingId']: i['pairedBooking'] for i in body['items'] if 'pairedBooking' in i}
    for g in body.get('groups') or []:
        for m in g.get('members', []):
            if 'pairedBooking' in m:
                out[m['findingId']] = m['pairedBooking']
    return out


class TestTopSingleRows(unittest.TestCase):

    def test_lone_grounding_names_the_booking_page_names(self):
        findings = [gfind(), bfind()]
        top = _items_by_id(_page_body(findings, view='top'))
        want = {'findingId': 'BKG-001', 'dealerId': DEALER, 'willBook': True, 'reason': None}
        self.assertEqual(_page_paired(findings)['GND-001'], want)  # control: page has it
        self.assertEqual(top['GND-001'].get('pairedBooking'), want)

    def test_each_reason_matches_page(self):
        cases = {
            'no_booking_item': ([gfind()], ()),
            'already_decided': ([gfind(), bfind()], (decided('BKG-001'),)),
            'no_dealer': ([gfind(), bfind(dealer=None)], ()),
            'disclosure_differs': ([gfind(), bfind(disclosure_txt='Book service soon.')], ()),
        }
        for reason, (findings, actions) in cases.items():
            with self.subTest(reason):
                page = _page_paired(findings, actions)['GND-001']
                top = _items_by_id(_page_body(findings, actions, view='top'))['GND-001']
                self.assertEqual(page['reason'], reason)
                self.assertEqual(top.get('pairedBooking'), page)

    def test_booking_rows_carry_none(self):
        top = _items_by_id(_page_body([gfind(), bfind()], view='top'))
        self.assertIn('pairedBooking', top['GND-001'])  # control
        self.assertNotIn('pairedBooking', top['BKG-001'])

    def test_other_vin_booking_never_pairs(self):
        """The candidate index keys on the Finding's top-level vin, as pair_booking matches."""
        top = _items_by_id(_page_body([gfind(), bfind(vin=OTHER_VIN)], view='top'))
        self.assertEqual(top['GND-001']['pairedBooking']['reason'], 'no_booking_item')

    def test_index_uses_top_level_vin_not_scope(self):
        """A booking whose scope carries no vin still pairs on its top-level vin (by_vin's key)."""
        top = _items_by_id(_page_body([gfind(), bfind(scope={'fleet_id': 'FLEET-A'})], view='top'))
        self.assertEqual(top['GND-001']['pairedBooking']['findingId'], 'BKG-001')
        self.assertTrue(top['GND-001']['pairedBooking']['willBook'])


class TestTopGroupMembers(unittest.TestCase):

    def _rows(self):
        return [gfind(), gfind('GND-002', vin=OTHER_VIN), bfind(), bfind('BKG-002', vin=OTHER_VIN),
                gfind('GND-003', vin=OTHER_VIN_2)]  # GND-003: no booking for its car

    def _group_rows(self, findings):
        body = _page_body(findings, view='top')
        return {i['group']['actionKind']: i['group'] for i in body['items'] if isinstance(i.get('group'), dict)}

    def test_grounding_members_carry_kind_and_the_page_pairing(self):
        findings = self._rows()
        page = _page_paired(findings)
        groups = self._group_rows(findings)
        members = groups['ground_vehicle']['members']
        self.assertEqual({m['findingId'] for m in members}, {'GND-001', 'GND-002', 'GND-003'})
        for m in members:
            with self.subTest(m['findingId']):
                self.assertEqual(set(m), {'findingId', 'vin', 'actionKind', 'pairedBooking'})
                self.assertEqual(m['actionKind'], 'ground_vehicle')
                self.assertEqual(m['pairedBooking'], page[m['findingId']])
        by_id = {m['findingId']: m['pairedBooking'] for m in members}
        self.assertEqual(by_id['GND-002']['findingId'], 'BKG-002')
        self.assertEqual(by_id['GND-003']['reason'], 'no_booking_item')

    def test_booking_group_members_keep_the_old_shape(self):
        groups = self._group_rows(self._rows())
        self.assertIn('ground_vehicle', groups)  # control
        for m in groups['book_fleet_service']['members']:
            self.assertEqual(set(m), {'findingId', 'vin'})

    def test_group_fields_otherwise_unchanged(self):
        g = self._group_rows(self._rows())['ground_vehicle']
        self.assertEqual(set(g), {'groupType', 'key', 'count', 'vehicleCount', 'faultCodes', 'memberIds',
                                  'members', 'fleetIds', 'actionKind', 'dealerIds', 'disclosureTxt',
                                  'estimatedValueUsd'})
        self.assertNotIn('pairedBooking', g)


class TestTopUnchangedWithoutGroundings(unittest.TestCase):

    def test_no_fleet_health_grounding_no_field_anywhere(self):
        body = _page_body([bfind(), bfind('BKG-002', vin=OTHER_VIN)], view='top')
        self.assertTrue(body['items'])  # control
        self.assertNotIn('pairedBooking', json.dumps(body))


# ── Cross-layer contract: the real view=top answer the tile's vitest reads ─────────────────────
# Lesson from 3.1b (decisions.md): UI tests that build their own items can pass while the server
# path strips the fields. This answer is the route's own; the vitest
# `overview/__tests__/groundBookTopContract.test.tsx` drives it through readActionQueue and the
# approve modal to the request bodies. Regenerate with REGENERATE_GROUND_BOOK_TOP_CONTRACT=1.

CONTRACT_PATH = (Path(__file__).parent / '../../frontend/src/components/fleet-intelligence/overview/'
                 'groundBookTopContract.json').resolve()
VIN_3, VIN_4 = 'MRDN00000000000CD', 'MRDN00000000000EF'


def contract_corpus() -> list:
    """A lone grounding that will book; a grounding group (one books, one has no dealer); a lone
    and a grouped booking; a booking with no dealer (not tile-approvable)."""
    return [
        gfind('GND-001', codes=['P0A0D']), bfind('BKG-001', codes=['P0A0D']),
        gfind('GND-002', vin=OTHER_VIN), bfind('BKG-002', vin=OTHER_VIN),
        gfind('GND-003', vin=VIN_3), bfind('BKG-003', vin=VIN_3, dealer=None),
        bfind('BKG-004', vin=VIN_4),
    ]


class TestTileContract(unittest.TestCase):

    def test_contract(self):
        body = _page_body(contract_corpus(), view='top')
        if os.environ.get('REGENERATE_GROUND_BOOK_TOP_CONTRACT') == '1':
            CONTRACT_PATH.write_text(json.dumps(body, indent=2, sort_keys=True) + '\n')
        self.assertEqual(json.loads(CONTRACT_PATH.read_text()), body,
                         'view=top changed: regenerate the contract and re-run the tile vitest')

    def test_corpus_has_the_cases_the_vitest_names(self):
        rows = _items_by_id(_page_body(contract_corpus(), view='top'))
        self.assertTrue(rows['GND-001']['pairedBooking']['willBook'])
        group = next(r['group'] for r in rows.values()
                     if (r.get('group') or {}).get('actionKind') == 'ground_vehicle')
        self.assertEqual({m['findingId']: m['pairedBooking']['reason'] for m in group['members']},
                         {'GND-002': None, 'GND-003': 'no_dealer'})
        booking_group = next(r['group'] for r in rows.values()
                             if (r.get('group') or {}).get('actionKind') == 'book_fleet_service')
        self.assertEqual(set(booking_group['memberIds']), {'BKG-002', 'BKG-004'})


if __name__ == '__main__':
    unittest.main()
