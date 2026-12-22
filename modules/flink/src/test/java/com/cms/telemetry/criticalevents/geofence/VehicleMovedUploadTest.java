// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import org.junit.Test;

import java.util.ArrayList;
import java.util.List;

import static org.junit.Assert.*;

/**
 * Geofencing T7.2 (review g7b c1 C1): {@link VehicleMovedEvaluator#confirmUpload} judges an upload on a scratch hold.
 * Literals only. Mutants: K14 the open-state check removed → {@link #openStateIsLeftAlone}; K18 the shared hold not
 * reset on an upload open → {@link #uploadOpenResetsTheSharedHold}; K20 out-of-order / same-time readings taken twice →
 * {@link #repeatedTimesAreTakenOnce}.
 */
public class VehicleMovedUploadTest {

    private static final long T0 = 1_766_000_000_000L;
    private final VehicleMovedEvaluator ev = new VehicleMovedEvaluator();

    private static List<MovedReading> tow(long from, long to, long step, double kmh) {
        List<MovedReading> out = new ArrayList<>();
        for (long t = from; t <= to; t += step) out.add(new MovedReading("V1", t, false, kmh, "km/h", null, null));
        return out;
    }

    @Test
    public void completeUploadOpensAndMovesTheGuardToTheOpen() {
        VehicleMovedState st = new VehicleMovedState();
        st.setLastReadingCarMs(T0 + 10_000);
        VehicleMovedEvaluator.UploadResult r = ev.confirmUpload(tow(T0, T0 + 62_000, 1_000, 20.0), st);
        assertNotNull(r.open);
        assertEquals(T0 + 60_000, r.open.carTimeMs);
        assertEquals(61, r.samples);
        assertEquals(12.4, (Double) r.open.evidence.get("peakSpeedMph"), 0.0);
        assertTrue(st.isOpen());
        assertEquals(T0 + 60_000, st.getOpenedAtCarMs());
        assertEquals(T0 + 60_000, st.getLastReadingCarMs());
    }

    @Test
    public void openStateIsLeftAlone() {
        VehicleMovedState st = new VehicleMovedState();
        st.setOpen(true);
        st.setOpenedAtCarMs(T0 - 5_000);
        st.setLastReadingCarMs(T0 - 5_000);
        VehicleMovedEvaluator.UploadResult r = ev.confirmUpload(tow(T0, T0 + 62_000, 1_000, 20.0), st);
        assertNull(r.open);
        assertEquals(0, r.samples);
        assertEquals(T0 - 5_000, st.getOpenedAtCarMs());
        assertEquals(T0 - 5_000, st.getLastReadingCarMs());
    }

    @Test
    public void shortUploadLeavesTheStateUnchanged() {
        VehicleMovedState st = new VehicleMovedState();
        st.getOpenHold().update(com.cms.telemetry.criticalevents.CriticalEventEvaluator.Truth.TRUE, T0 - 1_000,
                60_000, 60_000);
        VehicleMovedEvaluator.UploadResult r = ev.confirmUpload(tow(T0, T0 + 50_000, 1_000, 20.0), st);
        assertNull(r.open);
        assertEquals(51, r.samples);
        assertFalse(st.isOpen());
        assertEquals("the shared hold is untouched", 1, st.getOpenHold().trueCount);
        assertEquals(0L, st.getLastReadingCarMs());
    }

    @Test
    public void uploadOpenResetsTheSharedHold() {
        VehicleMovedState st = new VehicleMovedState();
        st.getOpenHold().update(com.cms.telemetry.criticalevents.CriticalEventEvaluator.Truth.TRUE, T0 - 1_000,
                60_000, 60_000);
        assertNotNull(ev.confirmUpload(tow(T0, T0 + 62_000, 1_000, 20.0), st).open);
        assertEquals(0, st.getOpenHold().trueCount);
    }

    @Test
    public void slowOrUnknownSpeedNeverCompletes() {
        assertNull(ev.confirmUpload(tow(T0, T0 + 62_000, 1_000, 8.0), new VehicleMovedState()).open);  // 4.97 mph
        List<MovedReading> unknownUnit = new ArrayList<>();
        for (long t = T0; t <= T0 + 62_000; t += 1_000) unknownUnit.add(new MovedReading("V1", t, false, 20.0, "m/s", null, null));
        assertNull(ev.confirmUpload(unknownUnit, new VehicleMovedState()).open);
    }

    @Test
    public void gapOverTheHoldRestartsIt() {
        List<MovedReading> rs = new ArrayList<>(tow(T0, T0 + 30_000, 1_000, 20.0));
        rs.addAll(tow(T0 + 91_000, T0 + 120_000, 1_000, 20.0));   // 61 s gap
        assertNull(ev.confirmUpload(rs, new VehicleMovedState()).open);
    }

    @Test
    public void expiredCloseIsRecordedAtTheExpiryInstant() {
        // Review g7b c3 W1/S1: open at T0, noticed expired 5 s past 24 h; an upload straddling the expiry counts only
        // the samples after T0 + 24 h. Mutant K24 (close recorded at the noticing reading) → fails.
        long max = VehicleMovedEvaluator.MAX_OPEN_MS;
        VehicleMovedState st = new VehicleMovedState();
        st.setOpen(true);
        st.setOpenedAtCarMs(T0);
        assertNull("not yet 24 h", ev.expireStale(st, T0 + max - 1, false));
        VehicleMovedState at = new VehicleMovedState();
        at.setOpen(true);
        at.setOpenedAtCarMs(T0);
        assertNotNull("exactly 24 h expires", ev.expireStale(at, T0 + max, false));
        MovedAction a = ev.expireStale(st, T0 + max + 5_000, false);
        assertNotNull(a);
        assertEquals("EXPIRED", a.closeStatus);
        assertEquals(T0 + max, a.carTimeMs);
        assertEquals(T0 + max, st.getLastCloseCarMs());
        VehicleMovedEvaluator.UploadResult r = ev.confirmUpload(tow(T0 + max - 30_000, T0 + max + 62_000, 1_000, 20.0), st);
        assertNotNull(r.open);
        assertEquals(T0 + max + 61_000, r.open.carTimeMs);
    }

    @Test
    public void evaluatorExpiryNoticedLateIsRecordedAtTheInstant() {
        // K24: evaluate's own EXPIRED close (noticed by a reading 5 s past 24 h) records lastCloseCarMs at T0 + 24 h
        long max = VehicleMovedEvaluator.MAX_OPEN_MS;
        VehicleMovedState st = new VehicleMovedState();
        st.setOpen(true);
        st.setOpenedAtCarMs(T0);
        List<MovedAction> out = ev.evaluate(new MovedReading("V1", T0 + max + 5_000, false, 0.0, "km/h", null, null), st);
        assertEquals("EXPIRED", out.get(0).closeStatus);
        assertEquals(T0 + max, st.getLastCloseCarMs());
    }

    @Test
    public void closedElsewhereExpiresAndKeepsLaterSamples() {
        VehicleMovedState st = new VehicleMovedState();
        st.setOpen(true);
        st.setOpenedAtCarMs(T0);
        assertNotNull(ev.expireStale(st, T0 + 3_600_000, true));
        assertFalse(st.isOpen());
        assertEquals(T0, st.getLastCloseCarMs());
        assertNull(ev.expireStale(st, T0 + 3_600_000, true));
    }

    @Test
    public void repeatedTimesAreTakenOnce() {
        // two readings at each time: counted once (61 readings over 60 s at 1 s, not 122)
        List<MovedReading> rs = new ArrayList<>();
        for (MovedReading r : tow(T0, T0 + 62_000, 1_000, 20.0)) { rs.add(r); rs.add(r); }
        VehicleMovedEvaluator.UploadResult r = ev.confirmUpload(rs, new VehicleMovedState());
        assertNotNull(r.open);
        assertEquals(61, r.samples);
    }

    @Test
    public void oneReadingNeverCompletes() {
        List<MovedReading> rs = new ArrayList<>(tow(T0, T0, 1_000, 20.0));
        rs.addAll(tow(T0 + 60_000, T0 + 60_000, 1_000, 20.0));
        assertNotNull("two readings 60 s apart complete", ev.confirmUpload(rs, new VehicleMovedState()).open);
        assertNull(ev.confirmUpload(tow(T0 + 60_000, T0 + 60_000, 1_000, 20.0), new VehicleMovedState()).open);
    }
}
