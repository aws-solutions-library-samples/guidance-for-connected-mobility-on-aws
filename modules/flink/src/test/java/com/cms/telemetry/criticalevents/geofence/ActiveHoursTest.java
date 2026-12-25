// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import org.junit.Test;

import java.time.Instant;
import java.time.ZoneId;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

import static com.cms.telemetry.criticalevents.geofence.FenceFixtures.*;
import static org.junit.Assert.*;

/**
 * Tests for {@link ActiveHours} (spec D3; T2.2 → T3.2): the gate a rule's opens pass through.
 * Start inclusive, end exclusive; a midnight-crossing window belongs to the day it starts on.
 *
 * <p>Dates: 2027-01-04 is a Monday. US DST 2027: spring forward 2027-03-14, fall back 2027-11-07.
 */
public class ActiveHoursTest {

    private static final List<String> EVERY_DAY = List.of("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN");
    private static final ZoneId NEW_YORK = ZoneId.of("America/New_York");
    private static final ZoneId LOS_ANGELES = ZoneId.of("America/Los_Angeles");

    private static long t(String iso) { return Instant.parse(iso).toEpochMilli(); }

    private static void refused(List<String> days, String start, String end) {
        try {
            ActiveHours.parse(days, start, end);
            fail("should refuse " + days + " " + start + "-" + end);
        } catch (IllegalArgumentException expected) {
            // ok
        }
    }

    // ── parse ─────────────────────────────────────────────────────────────────

    @Test
    public void labelAndMidnightFlag() {
        ActiveHours night = ActiveHours.parse(EVERY_DAY, "20:00", "06:00");
        assertEquals("20:00-06:00", night.label());
        assertTrue(night.crossesMidnight());
        ActiveHours day = ActiveHours.parse(List.of("MON"), "08:00", "17:30");
        assertEquals("08:00-17:30", day.label());
        assertFalse(day.crossesMidnight());
    }

    @Test
    public void parseRefusesBadInput() {
        refused(List.of(), "08:00", "17:00");
        refused(List.of("FUNDAY"), "08:00", "17:00");
        refused(List.of("MON"), "8:00", "17:00");
        refused(List.of("MON"), "24:00", "17:00");
        refused(List.of("MON"), "08:60", "17:00");
        refused(List.of("MON"), "08:00", "08:00");
        refused(List.of("MON"), "08:00", null);
    }

    // ── zone conversion ───────────────────────────────────────────────────────

    @Test
    public void convertsCarTimeToFenceZone() {
        ActiveHours work = ActiveHours.parse(List.of("MON", "TUE", "WED", "THU", "FRI"), "08:00", "17:00");
        assertTrue("08:30 PST", work.contains(t("2027-01-04T16:30:00Z"), LOS_ANGELES));
        assertFalse("07:30 PST", work.contains(t("2027-01-04T15:30:00Z"), LOS_ANGELES));
        assertTrue("16:59 PST", work.contains(t("2027-01-05T00:59:00Z"), LOS_ANGELES));
        assertFalse("17:00 PST, end exclusive", work.contains(t("2027-01-05T01:00:00Z"), LOS_ANGELES));
        assertFalse("Saturday 10:00 PST", work.contains(t("2027-01-09T18:00:00Z"), LOS_ANGELES));
    }

    // ── midnight crossing ─────────────────────────────────────────────────────

    @Test
    public void midnightCrossingBelongsToStartDay() {
        ActiveHours monNight = ActiveHours.parse(List.of("MON"), "20:00", "06:00");
        assertFalse("Mon 19:59", monNight.contains(t("2027-01-04T19:59:00Z"), LONDON));
        assertTrue("Mon 20:00, start inclusive", monNight.contains(t("2027-01-04T20:00:00Z"), LONDON));
        assertTrue("Mon 23:59", monNight.contains(t("2027-01-04T23:59:00Z"), LONDON));
        assertTrue("Tue 02:00, window started Monday", monNight.contains(t("2027-01-05T02:00:00Z"), LONDON));
        assertTrue("Tue 05:59", monNight.contains(t("2027-01-05T05:59:00Z"), LONDON));
        assertFalse("Tue 06:00, end exclusive", monNight.contains(t("2027-01-05T06:00:00Z"), LONDON));
        assertFalse("Tue 21:00, Tuesday not listed", monNight.contains(t("2027-01-05T21:00:00Z"), LONDON));
        assertFalse("Mon 03:00, window would have started Sunday", monNight.contains(t("2027-01-04T03:00:00Z"), LONDON));
        assertFalse("Sun 23:00", monNight.contains(t("2027-01-03T23:00:00Z"), LONDON));
    }

    // ── DST ───────────────────────────────────────────────────────────────────

    @Test
    public void dstGapLocalTimesThatDoNotExistAreOutside() {
        // 2027-03-14 New York: 01:59:59 EST is followed by 03:00:00 EDT; 02:00-02:59 never happens.
        ActiveHours gap = ActiveHours.parse(EVERY_DAY, "02:00", "03:00");
        assertFalse("01:59:59 EST", gap.contains(t("2027-03-14T06:59:59Z"), NEW_YORK));
        assertFalse("03:00:00 EDT, the instant after 01:59:59", gap.contains(t("2027-03-14T07:00:00Z"), NEW_YORK));
        assertFalse("03:30 EDT", gap.contains(t("2027-03-14T07:30:00Z"), NEW_YORK));

        ActiveHours endsInGap = ActiveHours.parse(EVERY_DAY, "01:00", "02:30");
        assertTrue("01:59 EST", endsInGap.contains(t("2027-03-14T06:59:00Z"), NEW_YORK));
        assertFalse("03:00 EDT", endsInGap.contains(t("2027-03-14T07:00:00Z"), NEW_YORK));
    }

    @Test
    public void dstFallBackRepeatedLocalTimeIsInsideBothTimes() {
        // 2027-11-07 New York: 01:00-01:59 happens twice (EDT, then EST).
        ActiveHours early = ActiveHours.parse(EVERY_DAY, "01:00", "01:30");
        assertTrue("01:15 EDT", early.contains(t("2027-11-07T05:15:00Z"), NEW_YORK));
        assertTrue("01:15 EST, the repeat", early.contains(t("2027-11-07T06:15:00Z"), NEW_YORK));
        assertFalse("01:45 EDT", early.contains(t("2027-11-07T05:45:00Z"), NEW_YORK));
    }

    // ── gate on opens only; clears not gated ──────────────────────────────────

    private static FenceRow nightExitFence() {
        return circleRow("gf-n02", "Depot", 1L,
                List.of(new FenceRule("exit", Map.of(), ActiveHours.parse(EVERY_DAY, "20:00", "06:00"))), LONDON);
    }

    @Test
    public void exitOutsideActiveHoursOpensNothing() {
        FenceEvaluator ev = new FenceEvaluator();
        Map<String, FenceState> states = new HashMap<>();
        List<FenceRow> fences = List.of(nightExitFence());
        long noon = t("2027-01-04T12:00:00Z");
        ev.evaluate(in(noon), states, fences);
        ev.evaluate(in(noon + 15_000L), states, fences);
        ev.evaluate(out(noon + 30_000L), states, fences);
        assertEquals("completing reading at 12:00:45 London is outside 20:00-06:00",
                List.of(), ev.evaluate(out(noon + 45_000L), states, fences));
        assertEquals(FenceState.Side.OUTSIDE, states.get("gf-n02").getSide());
        ev.evaluate(in(noon + 60_000L), states, fences);
        assertEquals("nothing open, so re-entry clears nothing", List.of(),
                ev.evaluate(in(noon + 75_000L), states, fences));
    }

    @Test
    public void gateUsesTheCompletingReadingTime() {
        FenceEvaluator ev = new FenceEvaluator();
        Map<String, FenceState> states = new HashMap<>();
        List<FenceRow> fences = List.of(nightExitFence());
        long t0 = t("2027-01-04T19:59:00Z");
        ev.evaluate(in(t0), states, fences);
        ev.evaluate(in(t0 + 15_000L), states, fences);
        ev.evaluate(out(t0 + 30_000L), states, fences);                 // 19:59:30, first outside
        List<FenceAction> acts = ev.evaluate(out(t0 + 60_000L), states, fences);   // 20:00:00, completing
        assertEquals(1, acts.size());
        assertEquals(FenceAction.Kind.OPEN, acts.get(0).kind);
        assertEquals("20:00-06:00", acts.get(0).activeHours);
    }

    @Test
    public void clearNotGatedExitOpenedInsideHoursClearsOutsideHours() {
        FenceEvaluator ev = new FenceEvaluator();
        Map<String, FenceState> states = new HashMap<>();
        List<FenceRow> fences = List.of(nightExitFence());
        long t0 = t("2027-01-04T21:00:00Z");
        ev.evaluate(in(t0), states, fences);
        ev.evaluate(in(t0 + 15_000L), states, fences);
        ev.evaluate(out(t0 + 30_000L), states, fences);
        assertEquals(1, ev.evaluate(out(t0 + 45_000L), states, fences).size());   // OPEN at 21:00:45

        long morning = t("2027-01-05T09:00:00Z");   // outside 20:00-06:00
        ev.evaluate(in(morning), states, fences);
        List<FenceAction> acts = ev.evaluate(in(morning + 15_000L), states, fences);
        assertEquals(1, acts.size());
        assertEquals(FenceAction.Kind.CLOSE, acts.get(0).kind);
        assertEquals("critical_event.geofence_exit", acts.get(0).eventId);
        assertEquals("CLEARED", acts.get(0).closeStatus);
        assertEquals(morning + 15_000L, acts.get(0).carTimeMs);
    }
}
