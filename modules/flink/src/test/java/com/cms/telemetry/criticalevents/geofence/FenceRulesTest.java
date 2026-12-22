// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import org.junit.Test;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;

import static com.cms.telemetry.criticalevents.geofence.FenceFixtures.*;
import static org.junit.Assert.*;

/**
 * Enter and exit rules through {@link FenceEvaluator} (spec D3, D4; T2.2 → T3.2).
 *
 * <p>Enter/exit methods start with {@code enter} or {@code exit} so T3.2's verify filter
 * {@code FenceRulesTest#enter*+exit*} selects them. Dwell and speed methods start with {@code dwell} / {@code speed}
 * (T3.3, 2a's {@code HoldTracker}); their reading and action additions are in README-interfaces.md § "T3.3 additions".
 */
public class FenceRulesTest {

    private static final String GF = "gf-n01";

    private final FenceEvaluator ev = new FenceEvaluator();
    private final Map<String, FenceState> states = new HashMap<>();

    private static List<FenceRow> fence(FenceRule... rules) {
        return List.of(circleRow(GF, "North Depot", 1L, List.of(rules), null));
    }

    private void learnOutside(List<FenceRow> fences) {
        assertEquals(List.of(), ev.evaluate(out(0L), states, fences));
        assertEquals(List.of(), ev.evaluate(out(15_000L), states, fences));
    }

    private void learnInside(List<FenceRow> fences) {
        assertEquals(List.of(), ev.evaluate(in(0L), states, fences));
        assertEquals(List.of(), ev.evaluate(in(15_000L), states, fences));
    }

    private static void assertOpen(FenceAction a, String eventId, long carTimeMs) {
        assertEquals(FenceAction.Kind.OPEN, a.kind);
        assertEquals(eventId, a.eventId);
        assertEquals(GF, a.geofenceId);
        assertEquals(eventId + "@" + GF, a.subject());
        assertEquals("North Depot", a.fenceName);
        assertEquals(carTimeMs, a.carTimeMs);
        assertNull(a.closeStatus);
    }

    private static void assertClose(FenceAction a, String eventId, String status, long carTimeMs) {
        assertEquals(FenceAction.Kind.CLOSE, a.kind);
        assertEquals(eventId, a.eventId);
        assertEquals(eventId + "@" + GF, a.subject());
        assertEquals(status, a.closeStatus);
        assertEquals(carTimeMs, a.carTimeMs);
    }

    // ── enter ─────────────────────────────────────────────────────────────────

    @Test
    public void enterOpensOnSecondInsideReading() {
        List<FenceRow> f = fence(enterRule());
        learnOutside(f);
        assertEquals(List.of(), ev.evaluate(in(30_000L), states, f));
        List<FenceAction> acts = ev.evaluate(in(45_000L), states, f);
        assertEquals(1, acts.size());
        assertOpen(acts.get(0), "critical_event.geofence_enter", 45_000L);
        assertNull(acts.get(0).activeHours);
        assertEquals(Set.of("critical_event.geofence_enter"), states.get(GF).getOpenEventIds());
    }

    @Test
    public void enterSubjectIsEventIdAtGeofenceId() {
        List<FenceRow> f = fence(enterRule());
        learnOutside(f);
        ev.evaluate(in(30_000L), states, f);
        assertEquals("critical_event.geofence_enter@gf-n01", ev.evaluate(in(45_000L), states, f).get(0).subject());
    }

    @Test
    public void enterClearsOnExit() {
        List<FenceRow> f = fence(enterRule());
        learnOutside(f);
        ev.evaluate(in(30_000L), states, f);
        ev.evaluate(in(45_000L), states, f);
        assertEquals(List.of(), ev.evaluate(out(60_000L), states, f));
        List<FenceAction> acts = ev.evaluate(out(75_000L), states, f);
        assertEquals(1, acts.size());
        assertClose(acts.get(0), "critical_event.geofence_enter", "CLEARED", 75_000L);
        assertEquals(Set.of(), states.get(GF).getOpenEventIds());
    }

    @Test
    public void enterStayingInsideOpensOnce() {
        List<FenceRow> f = fence(enterRule());
        learnOutside(f);
        ev.evaluate(in(30_000L), states, f);
        assertEquals(1, ev.evaluate(in(45_000L), states, f).size());
        for (long t = 60_000L; t <= 300_000L; t += 15_000L) {
            assertEquals("t=" + t, List.of(), ev.evaluate(in(t), states, f));
        }
    }

    @Test
    public void enterReopensOnReEntry() {
        List<FenceRow> f = fence(enterRule());
        learnOutside(f);
        ev.evaluate(in(30_000L), states, f);
        ev.evaluate(in(45_000L), states, f);
        ev.evaluate(out(60_000L), states, f);
        ev.evaluate(out(75_000L), states, f);
        ev.evaluate(in(90_000L), states, f);
        List<FenceAction> acts = ev.evaluate(in(105_000L), states, f);
        assertEquals(1, acts.size());
        assertOpen(acts.get(0), "critical_event.geofence_enter", 105_000L);
    }

    @Test
    public void enterOnlyRuleDoesNotOpenOnExit() {
        List<FenceRow> f = fence(enterRule());
        learnInside(f);
        ev.evaluate(out(30_000L), states, f);
        assertEquals("no exit rule, no enter open → nothing", List.of(), ev.evaluate(out(45_000L), states, f));
    }

    @Test
    public void enterTwoFencesSubjectsPerFence() {
        FenceRow a = circleRow("gf-00000000000a", "A", 1L, List.of(enterRule()), null);
        FenceRow b = circleRow("gf-00000000000b", "B", 1L, List.of(enterRule()), null);
        List<FenceRow> both = List.of(a, b);
        learnOutside(both);
        ev.evaluate(in(30_000L), states, both);
        List<FenceAction> acts = ev.evaluate(in(45_000L), states, both);
        assertEquals(2, acts.size());
        assertEquals("critical_event.geofence_enter@gf-00000000000a", acts.get(0).subject());
        assertEquals("critical_event.geofence_enter@gf-00000000000b", acts.get(1).subject());
    }

    @Test
    public void enterNewFenceWithNoStateLearnsSilently() {
        List<FenceRow> f = fence(enterRule(), exitRule());
        assertTrue(states.isEmpty());
        assertEquals(List.of(), ev.evaluate(in(0L), states, f));
        assertEquals(List.of(), ev.evaluate(in(15_000L), states, f));
        assertEquals(1L, states.get(GF).getFenceVersion());
        assertEquals(FenceState.Side.INSIDE, states.get(GF).getSide());
    }

    @Test
    public void enterMarkerColdStartClosesOnTwoOutsideReadings() {
        List<FenceRow> f = fence(enterRule());
        states.put(GF, FenceState.fromOpenMarker("critical_event.geofence_enter", 1L));
        assertEquals(List.of(), ev.evaluate(in(0L), states, f));
        ev.evaluate(out(15_000L), states, f);
        List<FenceAction> acts = ev.evaluate(out(30_000L), states, f);
        assertEquals(1, acts.size());
        assertClose(acts.get(0), "critical_event.geofence_enter", "CLEARED", 30_000L);
    }

    // ── exit ──────────────────────────────────────────────────────────────────

    @Test
    public void exitOpensOnSecondOutsideReading() {
        List<FenceRow> f = fence(exitRule());
        learnInside(f);
        assertEquals(List.of(), ev.evaluate(out(30_000L), states, f));
        List<FenceAction> acts = ev.evaluate(out(45_000L), states, f);
        assertEquals(1, acts.size());
        assertOpen(acts.get(0), "critical_event.geofence_exit", 45_000L);
        assertEquals("critical_event.geofence_exit@gf-n01", acts.get(0).subject());
    }

    @Test
    public void exitClearsOnReEntry() {
        List<FenceRow> f = fence(exitRule());
        learnInside(f);
        ev.evaluate(out(30_000L), states, f);
        ev.evaluate(out(45_000L), states, f);
        assertEquals(List.of(), ev.evaluate(in(60_000L), states, f));
        List<FenceAction> acts = ev.evaluate(in(75_000L), states, f);
        assertEquals(1, acts.size());
        assertClose(acts.get(0), "critical_event.geofence_exit", "CLEARED", 75_000L);
    }

    @Test
    public void exitOneReadingJumpOpensNothing() {
        List<FenceRow> f = fence(exitRule());
        learnInside(f);
        assertEquals(List.of(), ev.evaluate(out(30_000L), states, f));
        assertEquals(List.of(), ev.evaluate(in(45_000L), states, f));
        assertEquals(List.of(), ev.evaluate(out(60_000L), states, f));
        assertEquals(List.of(), ev.evaluate(in(75_000L), states, f));
    }

    @Test
    public void exitWithEnterOpenClosesEnterBeforeOpeningExit() {
        List<FenceRow> f = fence(enterRule(), exitRule());
        learnOutside(f);
        ev.evaluate(in(30_000L), states, f);
        ev.evaluate(in(45_000L), states, f);   // OPEN enter
        ev.evaluate(out(60_000L), states, f);
        List<FenceAction> acts = ev.evaluate(out(75_000L), states, f);
        assertEquals(2, acts.size());
        assertClose(acts.get(0), "critical_event.geofence_enter", "CLEARED", 75_000L);
        assertOpen(acts.get(1), "critical_event.geofence_exit", 75_000L);
        assertEquals(Set.of("critical_event.geofence_exit"), states.get(GF).getOpenEventIds());
    }

    @Test
    public void exitMarkerColdStartClearsOnTwoInsideReadings() {
        List<FenceRow> f = fence(enterRule(), exitRule());
        states.put(GF, FenceState.fromOpenMarker("critical_event.geofence_exit", 1L));
        ev.evaluate(in(0L), states, f);
        List<FenceAction> acts = ev.evaluate(in(15_000L), states, f);
        assertEquals(2, acts.size());
        assertClose(acts.get(0), "critical_event.geofence_exit", "CLEARED", 15_000L);
        assertOpen(acts.get(1), "critical_event.geofence_enter", 15_000L);
    }

    @Test
    public void exitWithActiveHoursCarriesLabel() {
        FenceRule night = new FenceRule("exit", Map.of(),
                ActiveHours.parse(List.of("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"), "20:00", "06:00"));
        List<FenceRow> f = List.of(circleRow(GF, "North Depot", 1L, List.of(night), LONDON));
        long t0 = 1799096400000L;   // 2027-01-04T21:00:00Z, 21:00 in London
        ev.evaluate(in(t0), states, f);
        ev.evaluate(in(t0 + 15_000L), states, f);
        ev.evaluate(out(t0 + 30_000L), states, f);
        List<FenceAction> acts = ev.evaluate(out(t0 + 45_000L), states, f);
        assertEquals(1, acts.size());
        assertOpen(acts.get(0), "critical_event.geofence_exit", t0 + 45_000L);
        assertEquals("20:00-06:00", acts.get(0).activeHours);
    }

    @Test
    public void exitStoreAndForwardReplayDoesNotReopen() {
        List<FenceRow> f = fence(exitRule());
        learnInside(f);
        ev.evaluate(out(30_000L), states, f);
        ev.evaluate(out(45_000L), states, f);   // OPEN exit
        ev.evaluate(in(60_000L), states, f);
        ev.evaluate(in(75_000L), states, f);    // CLOSE exit
        // buffered readings from 20-40 s arrive late: an old path, ignored for fence side
        assertEquals(List.of(), ev.evaluate(out(20_000L), states, f));
        assertEquals(List.of(), ev.evaluate(out(40_000L), states, f));
        assertEquals(FenceState.Side.INSIDE, states.get(GF).getSide());
    }

    // ── dwell (T3.3) ──────────────────────────────────────────────────────────

    private static FenceRule dwell5() { return new FenceRule("dwell", Map.of("minutes", 5.0), null); }

    /** learnOutside, then inside at 30 s and 45 s: side INSIDE from 45 s. */
    private void enterAt45s(List<FenceRow> f) {
        learnOutside(f);
        ev.evaluate(in(30_000L), states, f);
        ev.evaluate(in(45_000L), states, f);
    }

    @Test
    public void dwellOpensAfterMinutesInsideOfCarTime() {
        List<FenceRow> f = fence(dwell5());
        enterAt45s(f);
        for (long t = 60_000L; t <= 330_000L; t += 15_000L) {
            assertEquals("t=" + t + " is under 5 min inside", List.of(), ev.evaluate(in(t), states, f));
        }
        List<FenceAction> acts = ev.evaluate(in(345_000L), states, f);   // 45 s + 300 s
        assertEquals(1, acts.size());
        assertOpen(acts.get(0), "critical_event.geofence_dwell", 345_000L);
        assertEquals("critical_event.geofence_dwell@gf-n01", acts.get(0).subject());
        assertEquals(Set.of("critical_event.geofence_dwell"), states.get(GF).getOpenEventIds());
    }

    @Test
    public void dwellOpensOnce() {
        List<FenceRow> f = fence(dwell5());
        enterAt45s(f);
        for (long t = 60_000L; t <= 345_000L; t += 15_000L) ev.evaluate(in(t), states, f);
        for (long t = 360_000L; t <= 900_000L; t += 15_000L) {
            assertEquals("t=" + t, List.of(), ev.evaluate(in(t), states, f));
        }
    }

    @Test
    public void dwellExitBeforeMinutesOpensNothing() {
        List<FenceRow> f = fence(dwell5());
        enterAt45s(f);
        for (long t = 60_000L; t <= 240_000L; t += 15_000L) ev.evaluate(in(t), states, f);
        assertEquals(List.of(), ev.evaluate(out(255_000L), states, f));
        assertEquals(List.of(), ev.evaluate(out(270_000L), states, f));
        // back inside: the dwell clock restarts from the new entry (285 s), not from 45 s
        ev.evaluate(in(285_000L), states, f);
        ev.evaluate(in(300_000L), states, f);
        for (long t = 315_000L; t <= 585_000L; t += 15_000L) {
            assertEquals("t=" + t, List.of(), ev.evaluate(in(t), states, f));
        }
        assertEquals(1, ev.evaluate(in(600_000L), states, f).size());   // 300 s + 300 s
    }

    @Test
    public void dwellClearsOnExit() {
        List<FenceRow> f = fence(dwell5());
        enterAt45s(f);
        for (long t = 60_000L; t <= 345_000L; t += 15_000L) ev.evaluate(in(t), states, f);
        assertEquals(List.of(), ev.evaluate(out(360_000L), states, f));
        List<FenceAction> acts = ev.evaluate(out(375_000L), states, f);
        assertEquals(1, acts.size());
        assertClose(acts.get(0), "critical_event.geofence_dwell", "CLEARED", 375_000L);
        assertEquals(Set.of(), states.get(GF).getOpenEventIds());
    }

    private static final List<String> EVERY_DAY = List.of("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN");

    private static List<FenceRow> nightDwellFence() {
        FenceRule night = new FenceRule("dwell", Map.of("minutes", 5.0),
                ActiveHours.parse(EVERY_DAY, "20:00", "06:00"));
        return List.of(circleRow(GF, "North Depot", 1L, List.of(night), LONDON));
    }

    @Test
    public void dwellOutsideActiveHoursDoesNotOpen() {
        List<FenceRow> f = nightDwellFence();
        long t0 = 1799064000000L;   // 2027-01-04T12:00:00Z, 12:00 in London (outside 20:00-06:00)
        ev.evaluate(out(t0), states, f);
        ev.evaluate(out(t0 + 15_000L), states, f);
        ev.evaluate(in(t0 + 30_000L), states, f);
        ev.evaluate(in(t0 + 45_000L), states, f);
        for (long t = t0 + 60_000L; t <= t0 + 900_000L; t += 15_000L) {
            assertEquals("t=" + t, List.of(), ev.evaluate(in(t), states, f));
        }
    }

    @Test
    public void dwellInsideActiveHoursOpensWithLabel() {
        List<FenceRow> f = nightDwellFence();
        long t0 = 1799096400000L;   // 2027-01-04T21:00:00Z, 21:00 in London
        ev.evaluate(out(t0), states, f);
        ev.evaluate(out(t0 + 15_000L), states, f);
        ev.evaluate(in(t0 + 30_000L), states, f);
        ev.evaluate(in(t0 + 45_000L), states, f);
        for (long t = t0 + 60_000L; t <= t0 + 330_000L; t += 15_000L) ev.evaluate(in(t), states, f);
        List<FenceAction> acts = ev.evaluate(in(t0 + 345_000L), states, f);
        assertEquals(1, acts.size());
        assertOpen(acts.get(0), "critical_event.geofence_dwell", t0 + 345_000L);
        assertEquals("20:00-06:00", acts.get(0).activeHours);
    }

    @Test
    public void dwellClearIsNotGatedByActiveHours() {
        List<FenceRow> f = nightDwellFence();
        long t0 = 1799127600000L;   // 2027-01-05T05:40:00Z, 05:40 in London
        ev.evaluate(out(t0), states, f);
        ev.evaluate(out(t0 + 15_000L), states, f);
        ev.evaluate(in(t0 + 30_000L), states, f);
        ev.evaluate(in(t0 + 45_000L), states, f);
        for (long t = t0 + 60_000L; t <= t0 + 330_000L; t += 15_000L) ev.evaluate(in(t), states, f);
        assertEquals(1, ev.evaluate(in(t0 + 345_000L), states, f).size());   // opens 05:45:45
        long t1 = 1799129400000L;   // 2027-01-05T06:10:00Z, 06:10 in London (outside the hours)
        ev.evaluate(out(t1), states, f);
        List<FenceAction> acts = ev.evaluate(out(t1 + 15_000L), states, f);
        assertEquals(1, acts.size());
        assertClose(acts.get(0), "critical_event.geofence_dwell", "CLEARED", t1 + 15_000L);
    }

    // ── speed (T3.3) ──────────────────────────────────────────────────────────

    private static FenceRule speed80() { return new FenceRule("speed", Map.of("limit_kph", 80.0), null); }

    private static FenceReading inAt(long carTimeMs, double speed, String unit) {
        return new FenceReading("V1", carTimeMs, IN_LAT, IN_LNG, speed, unit);
    }

    private static FenceReading outAt(long carTimeMs, double speed, String unit) {
        return new FenceReading("V1", carTimeMs, OUT_LAT, OUT_LNG, speed, unit);
    }

    @Test
    public void speedOverLimitHeld10sWithTwoReadingsOpens() {
        List<FenceRow> f = fence(speed80());
        learnInside(f);
        assertEquals(List.of(), ev.evaluate(inAt(30_000L, 55, "mph"), states, f));
        assertEquals(List.of(), ev.evaluate(inAt(35_000L, 55, "mph"), states, f));
        List<FenceAction> acts = ev.evaluate(inAt(40_000L, 55, "mph"), states, f);
        assertEquals(1, acts.size());
        assertOpen(acts.get(0), "critical_event.geofence_speed", 40_000L);
        assertEquals("critical_event.geofence_speed@gf-n01", acts.get(0).subject());
    }

    @Test
    public void speedHeld9sDoesNotOpen() {
        List<FenceRow> f = fence(speed80());
        learnInside(f);
        assertEquals(List.of(), ev.evaluate(inAt(30_000L, 55, "mph"), states, f));
        assertEquals("9 s held, 2 readings", List.of(), ev.evaluate(inAt(39_000L, 55, "mph"), states, f));
        assertEquals("10 s held", 1, ev.evaluate(inAt(40_000L, 55, "mph"), states, f).size());
    }

    @Test
    public void speedOneReadingOverDoesNotOpen() {
        List<FenceRow> f = fence(speed80());
        learnInside(f);
        assertEquals(List.of(), ev.evaluate(inAt(30_000L, 70, "mph"), states, f));
        assertEquals(List.of(), ev.evaluate(inAt(45_000L, 30, "mph"), states, f));
        assertEquals(List.of(), ev.evaluate(inAt(60_000L, 70, "mph"), states, f));
        assertEquals(List.of(), ev.evaluate(inAt(75_000L, 30, "mph"), states, f));
    }

    @Test
    public void speedMphIsConvertedBeforeComparingWithLimitKph() {
        // 50 mph = 80.4672 km/h > 80: opens. Compared unconverted (50 < 80) it would not.
        List<FenceRow> f = fence(speed80());
        learnInside(f);
        ev.evaluate(inAt(30_000L, 50, "mph"), states, f);
        ev.evaluate(inAt(35_000L, 50, "mph"), states, f);
        assertEquals(1, ev.evaluate(inAt(40_000L, 50, "mph"), states, f).size());
    }

    @Test
    public void speed49MphIsUnderAn80KphLimit() {
        // 49 mph = 78.857856 km/h
        List<FenceRow> f = fence(speed80());
        learnInside(f);
        for (long t = 30_000L; t <= 90_000L; t += 5_000L) {
            assertEquals("t=" + t, List.of(), ev.evaluate(inAt(t, 49, "mph"), states, f));
        }
    }

    @Test
    public void speedKphAboveLimitOpensAtLimitDoesNot() {
        List<FenceRow> f = fence(speed80());
        learnInside(f);
        for (long t = 30_000L; t <= 60_000L; t += 5_000L) {
            assertEquals("80 km/h is at the limit, t=" + t, List.of(), ev.evaluate(inAt(t, 80, "km/h"), states, f));
        }
        ev.evaluate(inAt(65_000L, 81, "km/h"), states, f);
        ev.evaluate(inAt(70_000L, 81, "km/h"), states, f);
        assertEquals(1, ev.evaluate(inAt(75_000L, 81, "km/h"), states, f).size());
    }

    @Test
    public void speedOtherUnitIsNotApplicable() {
        List<FenceRow> f = fence(speed80());
        learnInside(f);
        List<FenceAction> all = new java.util.ArrayList<>();
        for (long t = 30_000L; t <= 60_000L; t += 5_000L) all.addAll(ev.evaluate(inAt(t, 90, "knots"), states, f));
        assertFalse("no speed episode on an unknown unit",
                all.stream().anyMatch(a -> a.kind == FenceAction.Kind.OPEN));
        FenceAction na = all.stream().filter(a -> a.kind == FenceAction.Kind.NOT_APPLICABLE).findFirst()
                .orElseThrow(() -> new AssertionError("expected a NOT_APPLICABLE action, got " + all));
        assertEquals("critical_event.geofence_speed", na.eventId);
        assertEquals(GF, na.geofenceId);
        assertTrue(na.reason, na.reason.contains("speed unit"));
    }

    @Test
    public void speedPeakIsInTheOpenEvidence() {
        List<FenceRow> f = fence(speed80());
        learnInside(f);
        ev.evaluate(inAt(30_000L, 50, "mph"), states, f);
        ev.evaluate(inAt(35_000L, 60, "mph"), states, f);
        FenceAction open = ev.evaluate(inAt(40_000L, 55, "mph"), states, f).get(0);
        assertEquals(96.56064, open.peakSpeedKph, 1e-6);   // 60 mph
    }

    /** learnInside, then 55 mph at 30/35/40 s: geofence_speed open at 40 s. */
    private void openSpeedAt40s(List<FenceRow> f) {
        learnInside(f);
        ev.evaluate(inAt(30_000L, 55, "mph"), states, f);
        ev.evaluate(inAt(35_000L, 55, "mph"), states, f);
        assertEquals(1, ev.evaluate(inAt(40_000L, 55, "mph"), states, f).size());
    }

    @Test
    public void speedClearsAfter30sAtOrBelowLimit() {
        List<FenceRow> f = fence(speed80());
        openSpeedAt40s(f);
        for (long t = 45_000L; t < 75_000L; t += 5_000L) {
            assertEquals("t=" + t + " under 30 s below", List.of(), ev.evaluate(inAt(t, 80, "km/h"), states, f));
        }
        List<FenceAction> acts = ev.evaluate(inAt(75_000L, 40, "mph"), states, f);   // 30 s since 45 s
        assertEquals(1, acts.size());
        assertClose(acts.get(0), "critical_event.geofence_speed", "CLEARED", 75_000L);
        assertEquals(Set.of(), states.get(GF).getOpenEventIds());
    }

    @Test
    public void speedBackOverLimitRestartsTheClear() {
        List<FenceRow> f = fence(speed80());
        openSpeedAt40s(f);
        ev.evaluate(inAt(45_000L, 40, "mph"), states, f);
        ev.evaluate(inAt(60_000L, 40, "mph"), states, f);
        ev.evaluate(inAt(65_000L, 55, "mph"), states, f);   // over again: clear restarts
        assertEquals(List.of(), ev.evaluate(inAt(70_000L, 40, "mph"), states, f));
        assertEquals("only 5 s below since 70 s", List.of(), ev.evaluate(inAt(75_000L, 40, "mph"), states, f));
        assertEquals(1, ev.evaluate(inAt(100_000L, 40, "mph"), states, f).size());   // 30 s since 70 s
    }

    @Test
    public void speedClearsOnExit() {
        List<FenceRow> f = fence(speed80());
        openSpeedAt40s(f);
        assertEquals(List.of(), ev.evaluate(outAt(45_000L, 55, "mph"), states, f));
        List<FenceAction> acts = ev.evaluate(outAt(50_000L, 55, "mph"), states, f);
        assertEquals(1, acts.size());
        assertClose(acts.get(0), "critical_event.geofence_speed", "CLEARED", 50_000L);
    }

    @Test
    public void speedOutsideTheFenceNeverOpens() {
        List<FenceRow> f = fence(speed80());
        learnOutside(f);
        for (long t = 30_000L; t <= 90_000L; t += 5_000L) {
            assertEquals("t=" + t, List.of(), ev.evaluate(outAt(t, 90, "mph"), states, f));
        }
    }

    // ── architect additions (prompt 232, T3.3 hand-back) ────────────────────────

    /** Clears are never gated (D3), speed included. Mutant "gate the speed CLEAR on active hours" fails here. */
    @Test
    public void speedClearIsNotGatedByActiveHours() {
        FenceRule nightSpeed = new FenceRule("speed", Map.of("limit_kph", 80.0),
                ActiveHours.parse(EVERY_DAY, "20:00", "06:00"));
        List<FenceRow> f = List.of(circleRow(GF, "North Depot", 1L, List.of(nightSpeed), LONDON));
        long t0 = 1799128680000L;   // 2027-01-05T05:58:00Z, 05:58 in London (inside 20:00-06:00)
        ev.evaluate(in(t0), states, f);
        ev.evaluate(in(t0 + 15_000L), states, f);
        ev.evaluate(inAt(t0 + 30_000L, 55, "mph"), states, f);
        ev.evaluate(inAt(t0 + 35_000L, 55, "mph"), states, f);
        List<FenceAction> opened = ev.evaluate(inAt(t0 + 40_000L, 55, "mph"), states, f);   // 05:58:40
        assertEquals(1, opened.size());
        assertOpen(opened.get(0), "critical_event.geofence_speed", t0 + 40_000L);
        for (long t = t0 + 45_000L; t <= t0 + 130_000L; t += 5_000L) {          // still over until 06:00:10
            assertEquals("t=" + t, List.of(), ev.evaluate(inAt(t, 55, "mph"), states, f));
        }
        for (long t = t0 + 135_000L; t < t0 + 165_000L; t += 5_000L) {          // below, outside the hours
            assertEquals("t=" + t, List.of(), ev.evaluate(inAt(t, 40, "mph"), states, f));
        }
        List<FenceAction> acts = ev.evaluate(inAt(t0 + 165_000L, 40, "mph"), states, f);   // 06:00:45
        assertEquals(1, acts.size());
        assertClose(acts.get(0), "critical_event.geofence_speed", "CLEARED", t0 + 165_000L);
    }

    /** Cold start from an open enter marker (D4): the stay's start is unknown, so the dwell clock starts at the
     *  first reading after restore; it must not open on that first reading. */
    @Test
    public void dwellAfterColdStartFromEnterMarkerStartsTheClockAtTheFirstReading() {
        List<FenceRow> f = fence(dwell5());
        states.put(GF, FenceState.fromOpenMarker("critical_event.geofence_enter", 1L));
        long t0 = 1_000_000L;
        assertEquals(List.of(), ev.evaluate(in(t0), states, f));
        for (long t = t0 + 15_000L; t < t0 + 300_000L; t += 15_000L) {
            assertEquals("t=" + t, List.of(), ev.evaluate(in(t), states, f));
        }
        List<FenceAction> acts = ev.evaluate(in(t0 + 300_000L), states, f);
        assertEquals(1, acts.size());
        assertOpen(acts.get(0), "critical_event.geofence_dwell", t0 + 300_000L);
    }

    // ── review cycle 1 W2: cold start from a marker that names no side ────────

    @Test
    public void speedMarkerColdStartOutsideClosesOnceCleared() {
        List<FenceRow> f = fence(speed80());
        states.put(GF, FenceState.fromOpenMarker("critical_event.geofence_speed", 1L));
        List<FenceAction> all = new ArrayList<>();
        for (long t = 0L; t <= 3_600_000L; t += 15_000L) all.addAll(ev.evaluate(outAt(t, 40.0, "km/h"), states, f));
        assertEquals(all.toString(), 1, all.size());
        assertClose(all.get(0), "critical_event.geofence_speed", "CLEARED", 15_000L);
        assertFalse(states.get(GF).getOpenEventIds().contains("critical_event.geofence_speed"));
    }

    @Test
    public void missedArrivalMarkerColdStartInsideClearsAnOpenExit() {
        // a cold-start state whose side is UNKNOWN but that also carries an open exit (two markers restored)
        List<FenceRow> f = fence(exitRule());
        FenceState st = FenceState.fromOpenMarker("critical_event.geofence_missed_arrival", 1L);
        st.markOpen("critical_event.geofence_exit");
        states.put(GF, st);
        ev.evaluate(in(0L), states, f);
        List<FenceAction> acts = ev.evaluate(in(15_000L), states, f);
        assertEquals(acts.toString(), 2, acts.size());
        assertClose(acts.get(0), "critical_event.geofence_exit", "CLEARED", 15_000L);
        assertClose(acts.get(1), "critical_event.geofence_missed_arrival", "CLEARED", 15_000L);
    }
}
