// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.cms.telemetry.criticalevents.CriticalEventEvaluator.Truth;
import org.apache.flink.util.InstantiationUtil;
import org.junit.Test;

import static org.junit.Assert.*;

/**
 * {@link HoldTracker} bounds (arch doc § Stage 2, "{@code hold} semantics"). Numbers are literals here, never read
 * from the code under test.
 */
public class HoldRuleTest {

    private static final long HOLD_MS = 5000L;
    private static final long MAX_GAP_MS = 32000L;

    @Test
    public void completesAtExactlyHoldMsWithTwoTrueReadings() {
        HoldTracker h = new HoldTracker();
        assertFalse(h.update(Truth.TRUE, 10_000L, HOLD_MS, MAX_GAP_MS));
        assertTrue(h.update(Truth.TRUE, 15_000L, HOLD_MS, MAX_GAP_MS));
    }

    @Test
    public void doesNotCompleteAtHoldMsMinusOne() {
        HoldTracker h = new HoldTracker();
        assertFalse(h.update(Truth.TRUE, 10_000L, HOLD_MS, MAX_GAP_MS));
        assertFalse(h.update(Truth.TRUE, 14_999L, HOLD_MS, MAX_GAP_MS));
        assertTrue(h.update(Truth.TRUE, 15_000L, HOLD_MS, MAX_GAP_MS));
    }

    @Test
    public void singleTrueReadingNeverCompletes_evenWithZeroHold() {
        HoldTracker h = new HoldTracker();
        assertFalse(h.update(Truth.TRUE, 10_000L, 0L, MAX_GAP_MS));
        assertEquals(1, h.trueCount);
    }

    @Test
    public void secondTrueReadingCompletesWithZeroHold() {
        HoldTracker h = new HoldTracker();
        assertFalse(h.update(Truth.TRUE, 10_000L, 0L, MAX_GAP_MS));
        assertTrue(h.update(Truth.TRUE, 10_000L, 0L, MAX_GAP_MS));
    }

    @Test
    public void falseResets() {
        HoldTracker h = new HoldTracker();
        h.update(Truth.TRUE, 0L, HOLD_MS, MAX_GAP_MS);
        h.update(Truth.TRUE, 4_000L, HOLD_MS, MAX_GAP_MS);
        assertFalse(h.update(Truth.FALSE, 4_500L, HOLD_MS, MAX_GAP_MS));
        assertEquals(0, h.trueCount);
        // restarted: needs a fresh holdMs from the next TRUE
        assertFalse(h.update(Truth.TRUE, 5_000L, HOLD_MS, MAX_GAP_MS));
        assertFalse(h.update(Truth.TRUE, 9_999L, HOLD_MS, MAX_GAP_MS));
        assertTrue(h.update(Truth.TRUE, 10_000L, HOLD_MS, MAX_GAP_MS));
    }

    @Test
    public void unknownResets() {
        HoldTracker h = new HoldTracker();
        h.update(Truth.TRUE, 0L, HOLD_MS, MAX_GAP_MS);
        assertFalse(h.update(Truth.UNDEFINED, 3_000L, HOLD_MS, MAX_GAP_MS));
        assertEquals(0, h.trueCount);
        assertFalse(h.update(Truth.TRUE, 6_000L, HOLD_MS, MAX_GAP_MS));
        assertTrue(h.update(Truth.TRUE, 11_000L, HOLD_MS, MAX_GAP_MS));
    }

    @Test
    public void gapEqualToMaxGapKeepsTheHold() {
        HoldTracker h = new HoldTracker();
        assertFalse(h.update(Truth.TRUE, 0L, HOLD_MS, MAX_GAP_MS));
        assertTrue(h.update(Truth.TRUE, 32_000L, HOLD_MS, MAX_GAP_MS));
        assertEquals(0L, h.holdStartCarMs);
    }

    @Test
    public void gapAboveMaxGapResetsAndRestartsAtThatReading() {
        HoldTracker h = new HoldTracker();
        assertFalse(h.update(Truth.TRUE, 0L, HOLD_MS, MAX_GAP_MS));
        assertFalse(h.update(Truth.TRUE, 32_001L, HOLD_MS, MAX_GAP_MS));
        assertEquals(32_001L, h.holdStartCarMs);
        assertEquals(1, h.trueCount);
        assertFalse(h.update(Truth.TRUE, 37_000L, HOLD_MS, MAX_GAP_MS));
        assertTrue(h.update(Truth.TRUE, 37_001L, HOLD_MS, MAX_GAP_MS));
    }

    @Test
    public void workedExample_oilPressureLost() {
        // arch doc worked example: FALSE at 0 s, TRUE at 15 s, TRUE at 30 s → completes at 30 s.
        HoldTracker h = new HoldTracker();
        assertFalse(h.update(Truth.FALSE, 0L, HOLD_MS, MAX_GAP_MS));
        assertFalse(h.update(Truth.TRUE, 15_000L, HOLD_MS, MAX_GAP_MS));
        assertTrue(h.update(Truth.TRUE, 30_000L, HOLD_MS, MAX_GAP_MS));
    }

    @Test
    public void resetClearsState() {
        HoldTracker h = new HoldTracker();
        h.update(Truth.TRUE, 0L, HOLD_MS, MAX_GAP_MS);
        h.reset();
        assertEquals(0, h.trueCount);
        assertFalse(h.update(Truth.TRUE, 5_000L, HOLD_MS, MAX_GAP_MS));
    }

    @Test
    public void javaSerializationRoundTrip() throws Exception {
        HoldTracker h = new HoldTracker();
        h.update(Truth.TRUE, 1_000L, HOLD_MS, MAX_GAP_MS);
        h.update(Truth.TRUE, 2_000L, HOLD_MS, MAX_GAP_MS);
        byte[] bytes = InstantiationUtil.serializeObject(h);
        HoldTracker back = InstantiationUtil.deserializeObject(bytes, HoldRuleTest.class.getClassLoader());
        assertEquals(1_000L, back.holdStartCarMs);
        assertEquals(2_000L, back.lastTrueCarMs);
        assertEquals(2, back.trueCount);
        assertTrue(back.update(Truth.TRUE, 6_000L, HOLD_MS, MAX_GAP_MS));
    }
}
