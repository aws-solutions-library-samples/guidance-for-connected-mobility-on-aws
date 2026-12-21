// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import org.junit.Test;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;

import static org.junit.Assert.*;

/**
 * {@code critical_event.vehicle_moved} form {@code moving_ignition_off} (spec D7; T2.2 → T3.4). Hold 60 s of car time
 * with at least 2 readings: ignition off AND (speed > 5 mph OR > 200 m from the parked anchor). The anchor is the
 * location of the last ignition-on reading, set when ignition goes off and cleared when it comes on (keyed state
 * {@code parked-anchor}). Clears: ignition on for 30 s, or speed 0 with no movement for 10 min. Max open 24 h. The
 * episode never carries coordinates (S13). Interface: README-interfaces.md § "T3.4".
 */
public class VehicleMovedTest {

    // Seattle depot; 0.00225 deg of latitude is about 250 m, 0.00135 deg about 150 m (R = 6371 km).
    private static final double A_LAT = 47.6062;
    private static final double A_LNG = -122.3321;
    private static final double LAT_250M = 47.60845;
    private static final double LAT_150M = 47.60755;

    private final VehicleMovedEvaluator ev = new VehicleMovedEvaluator();
    private final VehicleMovedState st = new VehicleMovedState();

    private static MovedReading on(long t, double lat, double lng) {
        return new MovedReading("V1", t, Boolean.TRUE, 0.0, "km/h", lat, lng);
    }

    private static MovedReading off(long t, double speed, String unit, double lat, double lng) {
        return new MovedReading("V1", t, Boolean.FALSE, speed, unit, lat, lng);
    }

    private List<MovedAction> feed(MovedReading r) {
        return ev.evaluate(r, st);
    }

    /** Ignition on at the anchor (0 s, 15 s), then ignition off parked at the anchor at 30 s. */
    private void park() {
        assertEquals(List.of(), feed(on(0L, A_LAT, A_LNG)));
        assertEquals(List.of(), feed(on(15_000L, A_LAT, A_LNG)));
        assertEquals(List.of(), feed(off(30_000L, 0, "km/h", A_LAT, A_LNG)));
    }

    /** park(), then 15 mph with ignition off at 60..120 s: opens at 120 s (60 s held from 60 s). */
    private MovedAction openBySpeed() {
        park();
        for (long t = 60_000L; t < 120_000L; t += 15_000L) {
            assertEquals("t=" + t, List.of(), feed(off(t, 15, "mph", A_LAT, A_LNG)));
        }
        List<MovedAction> acts = feed(off(120_000L, 15, "mph", A_LAT, A_LNG));
        assertEquals(1, acts.size());
        return acts.get(0);
    }

    // ── constants (literals) ─────────────────────────────────────────────────

    @Test
    public void constants() {
        assertEquals("critical_event.vehicle_moved", VehicleMovedEvaluator.EVENT_ID);
        assertEquals("moving_ignition_off", VehicleMovedEvaluator.FORM);
        assertEquals(60_000L, VehicleMovedEvaluator.HOLD_MS);
        assertEquals(30_000L, VehicleMovedEvaluator.CLEAR_IGNITION_ON_MS);
        assertEquals(600_000L, VehicleMovedEvaluator.CLEAR_STILL_MS);
        assertEquals(86_400_000L, VehicleMovedEvaluator.MAX_OPEN_MS);
    }

    // ── anchor ──────────────────────────────────────────────────────────────

    @Test
    public void anchorIsLastIgnitionOnLocationSetWhenIgnitionGoesOff() {
        feed(on(0L, LAT_150M, A_LNG));
        feed(on(15_000L, A_LAT, A_LNG));
        assertFalse("no anchor while ignition is on", st.hasAnchor());
        feed(off(30_000L, 0, "km/h", LAT_150M, A_LNG));   // off reading's own location is not the anchor
        assertTrue(st.hasAnchor());
        assertEquals(A_LAT, st.getAnchorLat(), 0.0);
        assertEquals(A_LNG, st.getAnchorLng(), 0.0);
    }

    @Test
    public void anchorClearedWhenIgnitionComesOn() {
        park();
        assertTrue(st.hasAnchor());
        feed(on(45_000L, A_LAT, A_LNG));
        assertFalse(st.hasAnchor());
    }

    // ── opens ───────────────────────────────────────────────────────────────

    @Test
    public void speedOver5MphHeld60sOpens() {
        MovedAction a = openBySpeed();
        assertEquals(MovedAction.Kind.OPEN, a.kind);
        assertEquals("critical_event.vehicle_moved", a.eventId);
        assertEquals("moving_ignition_off", a.form);
        assertEquals(120_000L, a.carTimeMs);
        assertNull(a.closeStatus);
        assertTrue(st.isOpen());
    }

    @Test
    public void speedHeld59sDoesNotOpen() {
        park();
        assertEquals(List.of(), feed(off(60_000L, 15, "mph", A_LAT, A_LNG)));
        assertEquals("59 s held", List.of(), feed(off(119_000L, 15, "mph", A_LAT, A_LNG)));
        assertEquals("60 s held", 1, feed(off(120_000L, 15, "mph", A_LAT, A_LNG)).size());
    }

    @Test
    public void oneReadingDoesNotOpen() {
        park();
        assertEquals(List.of(), feed(off(60_000L, 15, "mph", A_LAT, A_LNG)));
        assertEquals(List.of(), feed(off(120_000L, 0, "mph", A_LAT, A_LNG)));
        assertFalse(st.isOpen());
    }

    @Test
    public void speedExactly5MphDoesNotOpen() {
        park();
        for (long t = 60_000L; t <= 240_000L; t += 15_000L) {
            assertEquals("t=" + t, List.of(), feed(off(t, 5, "mph", A_LAT, A_LNG)));
        }
    }

    @Test
    public void speedInKphIsConvertedTo5MphThreshold() {
        // 5 mph = 8.04672 km/h: 8 km/h does not open, 9 km/h does
        park();
        for (long t = 60_000L; t <= 180_000L; t += 15_000L) {
            assertEquals("t=" + t, List.of(), feed(off(t, 8, "km/h", A_LAT, A_LNG)));
        }
        for (long t = 195_000L; t < 255_000L; t += 15_000L) feed(off(t, 9, "km/h", A_LAT, A_LNG));
        assertEquals(1, feed(off(255_000L, 9, "km/h", A_LAT, A_LNG)).size());
    }

    @Test
    public void over200mFromAnchorAtSpeedZeroOpens() {
        park();
        for (long t = 60_000L; t < 120_000L; t += 15_000L) {
            assertEquals("t=" + t, List.of(), feed(off(t, 0, "mph", LAT_250M, A_LNG)));
        }
        assertEquals("250 m from anchor for 60 s (towed)", 1, feed(off(120_000L, 0, "mph", LAT_250M, A_LNG)).size());
    }

    @Test
    public void under200mFromAnchorDoesNotOpen() {
        park();
        for (long t = 60_000L; t <= 240_000L; t += 15_000L) {
            assertEquals("t=" + t, List.of(), feed(off(t, 0, "mph", LAT_150M, A_LNG)));
        }
    }

    @Test
    public void ignitionOnNeverOpens() {
        park();
        for (long t = 60_000L; t <= 240_000L; t += 15_000L) {
            assertEquals("t=" + t, List.of(), feed(new MovedReading("V1", t, Boolean.TRUE, 40.0, "mph", LAT_250M, A_LNG)));
        }
    }

    @Test
    public void noAnchorStillOpensOnSpeed() {
        // cold start: ignition already off, no ignition-on reading seen
        assertEquals(List.of(), feed(off(0L, 0, "mph", A_LAT, A_LNG)));
        assertFalse(st.hasAnchor());
        for (long t = 15_000L; t < 75_000L; t += 15_000L) feed(off(t, 15, "mph", LAT_250M, A_LNG));
        assertEquals(1, feed(off(75_000L, 15, "mph", LAT_250M, A_LNG)).size());
    }

    @Test
    public void opensOnce() {
        openBySpeed();
        for (long t = 135_000L; t <= 600_000L; t += 15_000L) {
            assertEquals("t=" + t, List.of(), feed(off(t, 15, "mph", A_LAT, A_LNG)));
        }
    }

    // ── clears ──────────────────────────────────────────────────────────────

    @Test
    public void clearsAfterIgnitionOn30s() {
        openBySpeed();
        assertEquals(List.of(), feed(on(135_000L, A_LAT, A_LNG)));
        assertEquals(List.of(), feed(on(150_000L, A_LAT, A_LNG)));
        List<MovedAction> acts = feed(on(165_000L, A_LAT, A_LNG));   // 30 s since 135 s
        assertEquals(1, acts.size());
        assertEquals(MovedAction.Kind.CLOSE, acts.get(0).kind);
        assertEquals("CLEARED", acts.get(0).closeStatus);
        assertEquals(165_000L, acts.get(0).carTimeMs);
        assertFalse(st.isOpen());
    }

    @Test
    public void clearsAfterSpeedZeroAndNoMovementFor10Min() {
        openBySpeed();
        // stopped 250 m away (the tow lot), speed 0, same place
        for (long t = 135_000L; t < 735_000L; t += 15_000L) {
            assertEquals("t=" + t + " under 10 min still", List.of(), feed(off(t, 0, "mph", LAT_250M, A_LNG)));
        }
        List<MovedAction> acts = feed(off(735_000L, 0, "mph", LAT_250M, A_LNG));   // 600 s since 135 s
        assertEquals(1, acts.size());
        assertEquals(MovedAction.Kind.CLOSE, acts.get(0).kind);
        assertEquals("CLEARED", acts.get(0).closeStatus);
    }

    @Test
    public void movingAgainRestartsTheStillClear() {
        openBySpeed();
        for (long t = 135_000L; t <= 435_000L; t += 15_000L) feed(off(t, 0, "mph", LAT_250M, A_LNG));
        feed(off(450_000L, 15, "mph", LAT_250M, A_LNG));   // moving again
        for (long t = 465_000L; t < 1_065_000L; t += 15_000L) {
            assertEquals("t=" + t, List.of(), feed(off(t, 0, "mph", LAT_250M, A_LNG)));
        }
        assertEquals(1, feed(off(1_065_000L, 0, "mph", LAT_250M, A_LNG)).size());   // 600 s since 465 s
    }

    @Test
    public void closesExpiredAfter24hOpen() {
        openBySpeed();   // opened at 120 s
        List<MovedAction> all = new ArrayList<>();
        for (long t = 135_000L; t < 120_000L + 86_400_000L; t += 3_600_000L) all.addAll(feed(off(t, 15, "mph", A_LAT, A_LNG)));
        assertEquals("still open before 24 h", List.of(), all);
        List<MovedAction> acts = feed(off(120_000L + 86_400_000L, 15, "mph", A_LAT, A_LNG));
        assertEquals(1, acts.size());
        assertEquals(MovedAction.Kind.CLOSE, acts.get(0).kind);
        assertEquals("EXPIRED", acts.get(0).closeStatus);
    }

    // ── review cycle 1 Critical: a closed episode does not re-open at the same stop ──

    private static long countOpens(List<MovedAction> acts) {
        return acts.stream().filter(a -> a.kind == MovedAction.Kind.OPEN).count();
    }

    @Test
    public void towedCarStillAtLotFor2hAfterClearOpensOnceThenOpensAgainOnANewMove() {
        // 0.0027 deg of latitude past the lot is about 300 m from where the car stopped
        double lat300mFromLot = 47.61115;
        park();
        List<MovedAction> all = new ArrayList<>();
        // towed: 250 m from the anchor at speed 0 from 60 s, for 2 h
        for (long t = 60_000L; t <= 60_000L + 7_200_000L; t += 15_000L) all.addAll(feed(off(t, 0, "mph", LAT_250M, A_LNG)));
        assertEquals("one OPEN for one tow, not one every 11 min: " + all, 1, countOpens(all));
        assertEquals("the stationary clear closed it", 1, all.stream()
                .filter(a -> a.kind == MovedAction.Kind.CLOSE && "CLEARED".equals(a.closeStatus)).count());
        assertFalse(st.isOpen());
        List<MovedAction> moved = new ArrayList<>();
        for (long t = 7_275_000L; t <= 7_335_000L; t += 15_000L) moved.addAll(feed(off(t, 0, "mph", lat300mFromLot, A_LNG)));
        assertEquals("moved 300 m from the stop: a second OPEN", 1, countOpens(moved));
    }

    @Test
    public void expiredEpisodeDoesNotReopenAtTheSameStop() {
        park();
        List<MovedAction> all = new ArrayList<>();
        // 250 m from the anchor, speed unknown (so the still clear never runs): opens, then EXPIRES at 24 h
        for (long t = 60_000L; t <= 60_000L + 86_400_000L + 3_600_000L; t += 60_000L) {
            all.addAll(feed(new MovedReading("V1", t, Boolean.FALSE, null, null, LAT_250M, A_LNG)));
        }
        assertEquals("EXPIRED once", 1, all.stream().filter(a -> "EXPIRED".equals(a.closeStatus)).count());
        assertEquals("no re-open in the hour after EXPIRED at the same place: " + all, 1, countOpens(all));
    }

    // ── S13: no coordinates on the episode ───────────────────────────────────

    private static void assertNoCoordinates(Map<String, Object> evidence) {
        assertNotNull(evidence);
        for (Map.Entry<String, Object> e : evidence.entrySet()) {
            String k = e.getKey().toLowerCase(java.util.Locale.ROOT);
            assertFalse("coordinate key " + k, k.contains("lat") || k.contains("lng") || k.contains("lon")
                    || k.contains("anchor") || k.contains("location") || k.contains("coord"));
            String v = String.valueOf(e.getValue());
            assertFalse("coordinate value in " + k + "=" + v, v.contains("47.6") || v.contains("122.3"));
        }
    }

    @Test
    public void speedOpenEvidenceHasNoCoordinates() {
        MovedAction a = openBySpeed();
        assertNoCoordinates(a.evidence);
        assertEquals(15.0, ((Number) a.evidence.get("peakSpeedMph")).doubleValue(), 1e-9);
    }

    @Test
    public void distanceOpenEvidenceHasNoCoordinates() {
        park();
        for (long t = 60_000L; t < 120_000L; t += 15_000L) feed(off(t, 0, "mph", LAT_250M, A_LNG));
        MovedAction a = feed(off(120_000L, 0, "mph", LAT_250M, A_LNG)).get(0);
        assertNoCoordinates(a.evidence);
        // a distance only, rounded to the nearest 100 m: 250.2 m → 300
        assertEquals(300, ((Number) a.evidence.get("distanceMovedM")).intValue());
    }

    @Test
    public void closeEvidenceHasNoCoordinates() {
        openBySpeed();
        feed(on(135_000L, A_LAT, A_LNG));
        feed(on(150_000L, A_LAT, A_LNG));
        MovedAction c = feed(on(165_000L, A_LAT, A_LNG)).get(0);
        assertNoCoordinates(c.evidence);
    }
}
