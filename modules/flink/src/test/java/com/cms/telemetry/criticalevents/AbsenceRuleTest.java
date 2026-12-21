// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.cms.telemetry.criticalevents.AbsenceTracker.Decision;
import com.cms.telemetry.criticalevents.CriticalEventEvaluator.Truth;
import org.junit.Test;

import static org.junit.Assert.*;

/** {@link AbsenceTracker} at literal bounds (spec D3 {@code absence}; {@code crash_silent}: 30 s). */
public class AbsenceRuleTest {

    private static final long ABSENCE = 30_000L;
    private static final long CUTOFF = 120_000L;
    private static final long CAR_T = 1_000_000L;
    private static final long PROC_T = 5_000_000L;

    private static AbsenceTracker armedAt(long carMs, long procMs) {
        AbsenceTracker t = new AbsenceTracker();
        assertEquals(procMs + ABSENCE, t.onReading(Truth.TRUE, carMs, procMs, ABSENCE));
        return t;
    }

    @Test
    public void trueReading_armsAtProcPlusAbsence() {
        AbsenceTracker t = new AbsenceTracker();
        long timer = t.onReading(Truth.TRUE, CAR_T, PROC_T, ABSENCE);
        assertEquals(5_030_000L, timer);
        assertTrue(t.armed);
        assertEquals(CAR_T, t.lastTrueCarMs);
        assertEquals(5_030_000L, t.timerProcMs);
        assertEquals("nothing armed before", -1L, t.previousTimer());
    }

    @Test
    public void laterTrueReading_rearms_oldTimerIgnored_newTimerFires() {
        AbsenceTracker t = armedAt(CAR_T, PROC_T);
        long second = t.onReading(Truth.TRUE, CAR_T + 1_000L, PROC_T + 1_000L, ABSENCE);
        assertEquals(5_031_000L, second);
        assertEquals("caller deletes the first timer", 5_030_000L, t.previousTimer());
        assertEquals(CAR_T + 1_000L, t.lastTrueCarMs);
        assertEquals(Decision.IGNORE, t.onTimer(5_030_000L, CAR_T + 31_000L, ABSENCE, CUTOFF));
        assertTrue("an ignored timer leaves the new one armed", t.armed);
        assertEquals(Decision.FIRE, t.onTimer(5_031_000L, CAR_T + 31_000L, ABSENCE, CUTOFF));
    }

    @Test
    public void falseReading_disarms() {
        AbsenceTracker t = armedAt(CAR_T, PROC_T);
        assertEquals(-1L, t.onReading(Truth.FALSE, CAR_T + 1_000L, PROC_T + 1_000L, ABSENCE));
        assertFalse(t.armed);
        assertEquals(5_030_000L, t.previousTimer());
        assertEquals(Decision.IGNORE, t.onTimer(5_030_000L, CAR_T + 30_000L, ABSENCE, CUTOFF));
    }

    @Test
    public void unknownReading_disarms() {
        for (Truth u : Truth.values()) {
            if (u == Truth.TRUE || u == Truth.FALSE) continue;
            AbsenceTracker t = armedAt(CAR_T, PROC_T);
            assertEquals(u.name(), -1L, t.onReading(u, CAR_T + 1_000L, PROC_T + 1_000L, ABSENCE));
            assertFalse(u.name(), t.armed);
            assertEquals(u.name(), Decision.IGNORE, t.onTimer(5_030_000L, CAR_T + 30_000L, ABSENCE, CUTOFF));
        }
    }

    @Test
    public void notArmed_falseReading_noPreviousTimer() {
        AbsenceTracker t = new AbsenceTracker();
        assertEquals(-1L, t.onReading(Truth.FALSE, CAR_T, PROC_T, ABSENCE));
        assertEquals(-1L, t.previousTimer());
    }

    @Test
    public void fireExactlyAtFreshnessBound_fires() {
        AbsenceTracker t = armedAt(CAR_T, PROC_T);
        // now - (lastTrueCarMs + absence) == cutoff
        long now = CAR_T + ABSENCE + CUTOFF;
        assertEquals(Decision.FIRE, t.onTimer(5_030_000L, now, ABSENCE, CUTOFF));
        assertFalse("FIRE disarms", t.armed);
    }

    @Test
    public void fireOneMsPastFreshnessBound_stale() {
        AbsenceTracker t = armedAt(CAR_T, PROC_T);
        long now = CAR_T + ABSENCE + CUTOFF + 1L;
        assertEquals(Decision.STALE, t.onTimer(5_030_000L, now, ABSENCE, CUTOFF));
        assertFalse("STALE disarms", t.armed);
        assertEquals(Decision.IGNORE, t.onTimer(5_030_000L, now, ABSENCE, CUTOFF));
    }

    @Test
    public void fireWithoutArming_ignored() {
        AbsenceTracker t = new AbsenceTracker();
        assertEquals(Decision.IGNORE, t.onTimer(0L, CAR_T, ABSENCE, CUTOFF));
        assertEquals(Decision.IGNORE, t.onTimer(5_030_000L, CAR_T, ABSENCE, CUTOFF));
    }

    @Test
    public void fireTwice_secondIgnored() {
        AbsenceTracker t = armedAt(CAR_T, PROC_T);
        assertEquals(Decision.FIRE, t.onTimer(5_030_000L, CAR_T + ABSENCE, ABSENCE, CUTOFF));
        assertEquals(Decision.IGNORE, t.onTimer(5_030_000L, CAR_T + ABSENCE, ABSENCE, CUTOFF));
    }

    @Test
    public void retryAt_rearmsSameLastTrue_freshnessAppliedAgain() {
        AbsenceTracker t = armedAt(CAR_T, PROC_T);
        assertEquals(Decision.FIRE, t.onTimer(5_030_000L, CAR_T + ABSENCE, ABSENCE, CUTOFF));
        t.retryAt(CAR_T, 5_035_000L);
        assertTrue(t.armed);
        assertEquals(CAR_T, t.lastTrueCarMs);
        assertEquals(Decision.IGNORE, t.onTimer(5_030_000L, CAR_T + ABSENCE, ABSENCE, CUTOFF));
        assertEquals(Decision.STALE, t.onTimer(5_035_000L, CAR_T + ABSENCE + CUTOFF + 1L, ABSENCE, CUTOFF));
    }

    @Test
    public void timerAtWrongTime_ignored() {
        AbsenceTracker t = armedAt(CAR_T, PROC_T);
        assertEquals(Decision.IGNORE, t.onTimer(5_029_999L, CAR_T + ABSENCE, ABSENCE, CUTOFF));
        assertEquals(Decision.IGNORE, t.onTimer(5_030_001L, CAR_T + ABSENCE, ABSENCE, CUTOFF));
        assertTrue(t.armed);
    }
}
