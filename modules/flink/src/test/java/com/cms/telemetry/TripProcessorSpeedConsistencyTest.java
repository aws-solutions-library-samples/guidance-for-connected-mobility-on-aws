package com.cms.telemetry;

import org.junit.Test;

import static org.junit.Assert.*;

/**
 * Trip average speed can never exceed max speed, and GPS jumps add no distance.
 *
 * issues/2026-10-01-cms-ig-capture-defects/ — 7,193 staging trips had
 * averageSpeed > maxSpeed (one MRDN0000000000013 trip averaged 202,030 km/h with a
 * 59.5 km/h max), because the average came from accrued GPS distance / elapsed
 * time while the max came from the speed signal.
 */
public class TripProcessorSpeedConsistencyTest {

    // ── nextAverageSpeed ──────────────────────────────────────────────────────

    @Test
    public void average_isRunningMeanOfSpeedSamples() {
        double avg = 0;
        double max = 0;
        int n = 0;
        for (double s : new double[] {40, 50, 60}) {
            max = Math.max(max, s);
            avg = TripProcessor.nextAverageSpeed(avg, n, s, max);
            n++;
        }
        assertEquals(50.0, avg, 1e-9);
    }

    @Test
    public void average_neverExceedsMax_forAnySampleSequence() {
        double[] samples = {53.8, 12.0, 0.0, 46.5, 53.8, 30.1};
        double avg = 0;
        double max = 0;
        int n = 0;
        for (double s : samples) {
            max = Math.max(max, s);
            avg = TripProcessor.nextAverageSpeed(avg, n, s, max);
            n++;
            assertTrue("avg " + avg + " exceeded max " + max, avg <= max + 1e-9);
        }
    }

    @Test
    public void average_legacyInFlightValue_isCappedAtMax() {
        // A trip in flight at deploy time carries the old distance/time average.
        double avg = TripProcessor.nextAverageSpeed(202030.8, 13, 27.2, 59.5);
        assertEquals(59.5, avg, 1e-9);
    }

    @Test
    public void average_firstSample_isThatSample() {
        assertEquals(42.0, TripProcessor.nextAverageSpeed(999.0, 0, 42.0, 42.0), 1e-9);
    }

    // ── isImplausibleJump ─────────────────────────────────────────────────────

    @Test
    public void jump_staleFixAcrossTheCountry_isImplausible() {
        // Miami (25.7744,-80.1997) to Chicago (41.865,-87.6176) in 15 s.
        double m = TripProcessor.haversineMeters(25.7744, -80.1997, 41.865, -87.6176);
        assertTrue(TripProcessor.isImplausibleJump(m, 15_000, TripProcessor.MAX_PLAUSIBLE_SEGMENT_KMH));
    }

    @Test
    public void jump_cityDrivingSegment_isPlausible() {
        // 300 m in 15 s = 72 km/h.
        assertFalse(TripProcessor.isImplausibleJump(300, 15_000, TripProcessor.MAX_PLAUSIBLE_SEGMENT_KMH));
    }

    @Test
    public void jump_boundary_justOverCapIsImplausible_justUnderIsNot() {
        // 250 km/h for 36 s = 2,500 m.
        assertFalse(TripProcessor.isImplausibleJump(2_499, 36_000, 250.0));
        assertTrue(TripProcessor.isImplausibleJump(2_501, 36_000, 250.0));
    }

    @Test
    public void jump_movementWithNoElapsedTime_isImplausible() {
        assertTrue(TripProcessor.isImplausibleJump(50, 0, 250.0));
        assertTrue(TripProcessor.isImplausibleJump(50, -1_000, 250.0));
    }

    @Test
    public void jump_noMovement_isNeverAJump() {
        assertFalse(TripProcessor.isImplausibleJump(0, 0, 250.0));
    }
}
