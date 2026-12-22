#!/usr/bin/env python3
"""Trip km → miles for the dashboard aggregates named in miles.

issues/2026-10-01-cms-ig-capture-defects/ — trips store km; three dashboard
fields named `miles` summed them unconverted, and included distances accrued
across GPS jumps (13,412 km in 4.5 minutes).
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from trip_units import KM_PER_MILE, plausible_trip_km, trip_miles  # noqa: E402


class TripUnitsTest(unittest.TestCase):
    def test_km_is_converted_to_miles(self):
        self.assertAlmostEqual(trip_miles({'totalDistance': 16.09344, 'durationMs': 900_000}), 10.0)

    def test_exact_mile_constant(self):
        self.assertEqual(KM_PER_MILE, 1.609344)

    def test_jump_inflated_distance_counts_zero(self):
        # The live MRDN0000000000013 row.
        self.assertEqual(trip_miles({'totalDistance': '13412.77', 'durationMs': '270843'}), 0.0)

    def test_boundary(self):
        # 250 km/h for one hour is plausible; just over is not.
        self.assertEqual(plausible_trip_km({'totalDistance': 250, 'durationMs': 3_600_000}), 250)
        self.assertEqual(plausible_trip_km({'totalDistance': 250.1, 'durationMs': 3_600_000}), 0.0)

    def test_unknown_duration_keeps_distance(self):
        self.assertEqual(plausible_trip_km({'totalDistance': 12}), 12)

    def test_falls_back_to_distance_field(self):
        self.assertEqual(plausible_trip_km({'distance': 5, 'durationMs': 600_000}), 5)

    def test_garbage_is_zero(self):
        for v in (None, '', 'x', -3, float('nan')):
            self.assertEqual(plausible_trip_km({'totalDistance': v}), 0.0)


class IndexSumsTripMilesTest(unittest.TestCase):
    """Source check: index.py must not add raw trip km into a miles total.

    The three aggregates live inside the 10k-line handler with no route test
    of their own; this pins that every `*miles* +=` / `dist_by_day` sum goes
    through trip_miles.
    """

    def test_no_raw_km_added_to_a_miles_total(self):
        # Dashboard aggregation moved to dashboard_aggregates.py (via _trip_miles alias);
        # the raw-km regex and trip_miles call count cover both files.
        import re
        base = os.path.dirname(os.path.abspath(__file__))
        src = open(os.path.join(base, 'index.py')).read()
        agg = open(os.path.join(base, 'dashboard_aggregates.py')).read()
        combined = src + '\n' + agg
        raw = re.findall(r"(miles\w*\s*\+=\s*float\([^)]*totalDistance)|(dist_by_day\.get\(day, 0\) \+ float\()", combined)
        self.assertEqual(raw, [], 'a miles total adds raw km; use trip_units.trip_miles')
        # index.py has 2 explicit trip_miles( calls; dashboard_aggregates.py has 1
        # (_trip_miles(trip)); combined >= 3 ensures the guard remains meaningful.
        self.assertGreaterEqual(combined.count('trip_miles('), 3)
        self.assertIn('_trip_miles(', agg,
                      'dashboard_aggregates.py must call the imported trip_miles alias')



class ConstantParityTest(unittest.TestCase):
    """The mile constant and the 250 km/h cap are defined in four places
    (Flink, main_api, frontend, seed scripts). Pin them so they cannot drift."""

    ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', '..', '..', '..'))

    def _read(self, rel):
        path = os.path.join(self.ROOT, rel)
        if not os.path.exists(path):
            # Skip only outside the repo (e.g. a deployed Lambda bundle). In
            # the repo a missing file means it moved, and the guard must fail
            # rather than switch itself off.
            if os.path.isdir(os.path.join(self.ROOT, '.git')) or os.path.isfile(os.path.join(self.ROOT, '.git')):
                self.fail(f'{rel} is missing; update this parity test to its new path')
            self.skipTest(f'{rel} not present (not running from the repo)')
        return open(path).read()

    def test_mile_constant(self):
        import re
        for rel in ('modules/cms_ui/source/frontend/src/utils/units.ts',
                    'deployment/scripts/trip_units.py'):
            self.assertRegex(self._read(rel), r'KM_PER_MILE\s*=\s*1\.609344\b', rel)
        self.assertEqual(KM_PER_MILE, 1.609344)

    def test_plausibility_cap(self):
        from trip_units import MAX_PLAUSIBLE_TRIP_KMH
        self.assertEqual(MAX_PLAUSIBLE_TRIP_KMH, 250.0)
        self.assertRegex(self._read('modules/flink/src/main/java/com/cms/telemetry/TripProcessor.java'),
                         r'MAX_PLAUSIBLE_SEGMENT_KMH\s*=\s*250\.0;')
        self.assertRegex(self._read('modules/cms_ui/source/frontend/src/utils/tripSpeed.ts'),
                         r'MAX_PLAUSIBLE_TRIP_SPEED\s*=\s*250;')

if __name__ == '__main__':
    unittest.main()
