package com.cms.telemetry;

import org.junit.Test;

import static org.junit.Assert.*;

/**
 * Driver-score speeding deduction runs on Vehicle.Speed (VSS 6.1 ID 66) in km/h.
 * The pre-switch rule was {@code speed > 80} mph; convert(old) must evaluate as old did.
 * Review g3d4b cycle 1 W2.
 */
public class TripProcessorSpeedingDeductionTest {

    /** conversions-6.1.json ID 66: mph to km/h. */
    private static final double MPH_TO_KMH = 1.609344;

    private static double kmh(double mph) {
        return mph * MPH_TO_KMH;
    }

    @Test
    public void threshold_isEightyMphInKmhRoundedUp() {
        assertEquals(128.75, TripProcessor.SPEEDING_DEDUCTION_THRESHOLD_KMH, 0.0);
        assertTrue(TripProcessor.SPEEDING_DEDUCTION_THRESHOLD_KMH >= kmh(80));
    }

    @Test
    public void eightyMph_inKmh_doesNotDeduct_asEightyMphDidNotBefore() {
        // 128.74752 km/h < 128.75: the old rule was strict (80 > 80 is false).
        assertFalse(TripProcessor.isSpeedingForScore(kmh(80)));
    }

    @Test
    public void seventyNineMph_inKmh_doesNotDeduct() {
        assertFalse(TripProcessor.isSpeedingForScore(kmh(79)));
    }

    @Test
    public void eightyOneMph_inKmh_deducts() {
        assertTrue(TripProcessor.isSpeedingForScore(kmh(81)));
    }

    @Test
    public void ordinaryDriving_atEightyKmh_doesNotDeduct() {
        // The W2 defect: the mph threshold read as km/h deducted at ~50 mph.
        assertFalse(TripProcessor.isSpeedingForScore(81.0));
        assertFalse(TripProcessor.isSpeedingForScore(120.0));
    }

    @Test
    public void nullSpeed_doesNotDeduct() {
        assertFalse(TripProcessor.isSpeedingForScore(null));
    }
}
