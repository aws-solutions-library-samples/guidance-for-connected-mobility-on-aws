"""Fleet-health groups never mix severities or fault-code sets (issue 2026-11-07-fi-booking-groups-mix-severities).

PO prompt 330 (2026-11-07): every live booking group keyed on no fault codes, because the 2026-11-02 rule
read `parameters.needs[].kind/code` and AVX's booking need lines carry only `need_id "fault:<code>"`,
`labor_op`, `description`, `pay_type`. Each dealer's group then mixed 0-3 stop-driving (p0) bookings with
dozens of attention and soon ones: Service > Recommendations titled it "Attention needed: book service at
dealer-portland (72 vehicles)" over the stop-driving directive, and the overview tile titled it "Stop-driving
fault P0A0D: ..." for 72 cars. Pinned here, through the route (view=page and view=top), on AVX's real Finding
shapes (`test_fi_ground_book.bfind` / `gfind`):

  * a booking's fault codes come from its need ids, and the group key carries the item's severity, so every
    group's members share one severity and one fault-code set;
  * a group carries the stop-driving directive only when its members are p0 (the safety seam:
    `~/.kiro/steering/agentic-tiers.md` § "What stays deterministic");
  * the key's last segment is the action kind (ActionQueuePanel reads it to tell a grounding group);
  * AVX's need-line shape, read from AVX `main` when the sibling checkout is present.

Run from modules/cms_ui/source/handlers/main_api/:
  env -u AWS_PROFILE -u AWS_SESSION_TOKEN AWS_ACCESS_KEY_ID=testing AWS_SECRET_ACCESS_KEY=testing \\
      AWS_ENDPOINT_URL=http://127.0.0.1:1 nice -n 19 python3 -m pytest test_fi_action_queue_group_severity.py -q
"""
from __future__ import annotations

import ast
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_fi_ground_book import AVX_REPO, DEALER, DISC, _page_body, bfind, gfind  # noqa: E402

import fi_action_queue as q  # noqa: E402

ATTN = 'Attention needed: book service at DLR-WEST-01'
SOON = 'Service needed soon: book service at DLR-WEST-01'
STOP = 'Stop-driving fault P0AA6: book service at DLR-WEST-01'


def _vin(n: int) -> str:
    return f'MRDN000000000{n:04d}'


def p0_book(fid, n, codes=('P0AA6',), extra=()):
    return bfind(fid, vin=_vin(n), codes=list(codes), need_ids=[f'fault:{c}' for c in codes] + list(extra),
                 severity='p0', headline=STOP)


def attn_book(fid, n, need_ids=('a2:health.battery',)):
    """An attention booking: Agent 2 or attention-band fault needs, no directive (AVX bands.py)."""
    return bfind(fid, vin=_vin(n), need_ids=list(need_ids), severity='attention', headline=ATTN, disclosure_txt=None)


def soon_book(fid, n):
    return bfind(fid, vin=_vin(n), need_ids=['pm:TIRE_ROTATION'], severity='soon', headline=SOON,
                 disclosure_txt=None)


def live_dealer_corpus() -> list:
    """The 11-07 live shape at one dealer: 2 stop-driving bookings, 4 attention (two Agent 2 only, two with an
    attention-band fault P0A7F plus PM), 2 soon (PM only), and the p0 cars' groundings."""
    return [
        p0_book('BKG-P0-1', 1), p0_book('BKG-P0-2', 2, extra=['pm:TIRE_ROTATION']),
        gfind('GND-P0-1', vin=_vin(1)), gfind('GND-P0-2', vin=_vin(2)),
        attn_book('BKG-AT-1', 3), attn_book('BKG-AT-2', 4),
        attn_book('BKG-AF-1', 5, ['fault:P0A7F', 'pm:BRAKE_FLUID']), attn_book('BKG-AF-2', 6, ['fault:P0A7F']),
        soon_book('BKG-SN-1', 7), soon_book('BKG-SN-2', 8),
    ]


def _codes_of(finding: dict) -> list:
    """The test's own reading of a Finding's fault codes (AVX's shapes), independent of the server's."""
    ra = finding['recommended_action']
    params = ra['parameters']
    if ra['action_kind'] == 'ground_vehicle':
        return sorted(set(params['fault_codes']))
    return sorted({n['need_id'].split(':', 1)[1] for n in params['needs'] if n['need_id'].startswith('fault:')})


def _page_groups(corpus) -> list:
    return [g for g in (_page_body(corpus).get('groups') or []) if g['groupType'] == 'fleet_health']


def _top_groups(corpus) -> list:
    rows = _page_body(corpus, view='top')['items']
    return [r['group'] for r in rows if (r.get('group') or {}).get('groupType') == 'fleet_health']


class TestBookingGroupsSplitBySeverityAndFault(unittest.TestCase):

    def test_stop_driving_bookings_get_their_own_group(self):
        groups = {tuple(sorted(g['memberIds'])): g for g in _page_groups(live_dealer_corpus())}
        self.assertIn(('BKG-P0-1', 'BKG-P0-2'), groups, list(groups))
        p0 = groups[('BKG-P0-1', 'BKG-P0-2')]
        self.assertEqual(p0['faultCodes'], ['P0AA6'])
        self.assertEqual(p0['disclosureTxt'], [DISC])
        self.assertEqual({m['headline'] for m in p0['members']}, {STOP})

    def test_attention_and_soon_bookings_never_share_the_stop_driving_card(self):
        groups = {tuple(sorted(g['memberIds'])): g for g in _page_groups(live_dealer_corpus())}
        self.assertEqual(set(groups), {
            ('BKG-P0-1', 'BKG-P0-2'),          # p0, P0AA6
            ('GND-P0-1', 'GND-P0-2'),          # the groundings
            ('BKG-AT-1', 'BKG-AT-2'),          # attention, no fault code
            ('BKG-AF-1', 'BKG-AF-2'),          # attention, P0A7F (pm line ignored)
            ('BKG-SN-1', 'BKG-SN-2'),          # soon, no fault code
        })
        for ids in (('BKG-AT-1', 'BKG-AT-2'), ('BKG-AF-1', 'BKG-AF-2'), ('BKG-SN-1', 'BKG-SN-2')):
            self.assertEqual(groups[ids]['disclosureTxt'], [], ids)
        self.assertEqual(groups[('BKG-AF-1', 'BKG-AF-2')]['faultCodes'], ['P0A7F'])

    def test_same_codes_same_dealer_but_different_severity_split(self):
        """Severity is in the key, not inferred from codes: a code-less attention and a code-less soon
        booking at one dealer are two groups."""
        corpus = [attn_book('A1', 1), attn_book('A2', 2), soon_book('S1', 3), soon_book('S2', 4)]
        got = sorted(tuple(sorted(g['memberIds'])) for g in _page_groups(corpus))
        self.assertEqual(got, [('A1', 'A2'), ('S1', 'S2')])

    def test_tile_rows_split_the_same_way(self):
        got = sorted(tuple(sorted(g['memberIds'])) for g in _top_groups(live_dealer_corpus()))
        self.assertIn(('BKG-P0-1', 'BKG-P0-2'), got)
        self.assertNotIn(True, [len(ids) > 2 for ids in got], got)


class TestNoGroupMixes(unittest.TestCase):
    """The property itself, over every fleet-health group on both surfaces."""

    def _check(self, groups, corpus):
        by_id = {f['finding_id']: f for f in corpus}
        self.assertTrue(groups)  # control: the corpus groups at all
        for g in groups:
            members = [by_id[i] for i in g['memberIds']]
            self.assertEqual(len({m['severity'] for m in members}), 1, g['key'])
            self.assertEqual({tuple(_codes_of(m)) for m in members}, {tuple(g['faultCodes'])}, g['key'])
            # The directive shows on a card only when its members are stop-driving, and the card's
            # directives are exactly its members'. ("p0 => a directive" is AVX's catalog rule, not CMS grouping.)
            if g['disclosureTxt']:
                self.assertEqual(members[0]['severity'], 'p0', g['key'])
            member_discs = {m['disclosure_txt'] for m in members if m.get('disclosure_txt')}
            self.assertEqual(member_discs, set(g['disclosureTxt']), g['key'])  # nothing a member lacks

    def test_page_groups(self):
        corpus = live_dealer_corpus()
        self._check(_page_groups(corpus), corpus)

    def test_tile_groups(self):
        corpus = live_dealer_corpus()
        self._check(_top_groups(corpus), corpus)


class TestKeyShape(unittest.TestCase):

    def test_last_segment_is_the_action_kind_and_severity_precedes_it(self):
        for g in _page_groups(live_dealer_corpus()):
            parts = g['key'].split('\0')
            self.assertEqual(len(parts), 4, g['key'])
            kinds = {m.get('actionKind') for m in g['members']} - {None}
            want = 'ground_vehicle' if g['memberIds'][0].startswith('GND') else 'book_fleet_service'
            self.assertEqual(parts[-1], want, g['key'])
            self.assertTrue(kinds <= {want}, (g['key'], kinds))
            self.assertIn(parts[2], ('p0', 'attention', 'soon'), g['key'])

    def test_booking_codes_come_from_need_ids_only(self):
        params = {'needs': [{'need_id': 'fault:P0AA6', 'labor_op': 'LAB-HVISO-01', 'description': 'P0AA6',
                             'pay_type': 'customer_pay'},
                            {'need_id': 'pm:TIRE_ROTATION', 'labor_op': 'LAB-SUS-03', 'description': 'TIRE_ROTATION',
                             'pay_type': 'customer_pay'},
                            {'need_id': 'a2:health.battery', 'labor_op': 'LAB-ELE-07', 'description': 'battery',
                             'pay_type': 'customer_pay'},
                            {'need_id': 'fault:', 'labor_op': 'x', 'description': '', 'pay_type': 'customer_pay'}]}
        self.assertEqual(q._fleet_health_fault_codes(params), ['P0AA6'])
        # A line shaped like AVX's internal need (kind/code, no need_id) names no code: no booking carries it.
        self.assertEqual(q._fleet_health_fault_codes({'needs': [{'kind': 'fault', 'code': 'P0AA6'}]}), [])


class TestAvxNeedLineShape(unittest.TestCase):
    """The fixtures above use `bfind`'s need lines; pin those against what AVX's booking builder writes."""

    def _avx(self, path: str) -> str:
        # Skip only when the sibling checkout is absent. A missing or renamed file in AVX main is the
        # drift this pin exists to catch, so it fails.
        if not os.path.exists(os.path.join(AVX_REPO, '.git')):  # a directory, or a file for a worktree
            self.skipTest('AVX repo not present here; bfind is the pinned copy')
        r = subprocess.run(['git', '-C', AVX_REPO, 'show', f'main:{path}'],
                           capture_output=True, timeout=30, text=True)
        self.assertEqual(r.returncode, 0, f'AVX main has no {path}: {r.stderr.strip()}')
        return r.stdout

    def test_booking_need_line_keys_match_avx(self):
        tree = ast.parse(self._avx('agents/fi_fleet_health/loop.py'))
        appended = [c.args[0] for c in ast.walk(tree)
                    if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
                    and c.func.attr == 'append' and isinstance(c.func.value, ast.Name)
                    and c.func.value.id == 'need_lines' and c.args and isinstance(c.args[0], ast.Dict)]
        self.assertEqual(len(appended), 1, 'AVX loop.py: expected one need_lines.append({...})')
        avx_keys = {k.value for k in appended[0].keys if isinstance(k, ast.Constant)}
        self.assertEqual(avx_keys, {'need_id', 'labor_op', 'description', 'pay_type'})
        fixture_keys = set(bfind()['recommended_action']['parameters']['needs'][0])
        self.assertEqual(fixture_keys, avx_keys)

    def test_fault_need_id_format_matches_avx(self):
        src = self._avx('agents/fi_fleet_health/bands.py')
        self.assertIn('"need_id": f"fault:{code}"', src)
        self.assertEqual(q._FAULT_NEED_PREFIX, 'fault:')


class TestDealerControl(unittest.TestCase):

    def test_same_severity_codes_and_dealer_still_group(self):
        """Must-succeed control: the split doesn't stop like items grouping."""
        groups = _page_groups([p0_book('B1', 1), p0_book('B2', 2), p0_book('B3', 3)])
        self.assertEqual([sorted(g['memberIds']) for g in groups], [['B1', 'B2', 'B3']])
        self.assertTrue(groups[0]['key'].startswith(f'P0AA6\0{DEALER}\0p0\0'))


if __name__ == '__main__':
    unittest.main()
