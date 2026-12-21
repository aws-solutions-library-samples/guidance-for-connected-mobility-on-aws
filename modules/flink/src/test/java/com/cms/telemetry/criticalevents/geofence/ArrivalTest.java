// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import org.junit.Test;

import java.util.HashMap;
import java.util.List;
import java.util.Map;

import static com.cms.telemetry.criticalevents.geofence.FenceFixtures.*;
import static org.junit.Assert.*;

/**
 * Missed arrival, a deadline timer (spec D6; needs stage 2b's timers). Written in T2.2, enabled by the 2b task.
 * Enabled in geofencing T7.1 (it was {@code @Ignore("2b")} until stage 2b landed). Interface: README-interfaces.md
 * § "Arrival (2b)".
 *
 * <p>Fence: vehicle-scoped, {@code arrival} MON-FRI 08:00-10:00 Europe/London (GMT in January, so local = UTC).
 * 2027-01-04 is a Monday.
 */
public class ArrivalTest {

    private static final String GF = "gf-n01";
    private static final long MON_0700 = 1799046000000L;   // 2027-01-04T07:00:00Z
    private static final long MON_0800 = 1799049600000L;
    private static final long MON_0900 = 1799053200000L;
    private static final long MON_1000 = 1799056800000L;
    private static final long MON_1100 = 1799060400000L;
    private static final long TUE_0800 = 1799136000000L;
    private static final long TUE_1000 = 1799143200000L;
    private static final long FRI_1000 = 1799402400000L;   // 2027-01-08
    private static final long NEXT_MON_1000 = 1799661600000L;   // 2027-01-11

    private static final List<String> WEEKDAYS = List.of("MON", "TUE", "WED", "THU", "FRI");

    private static FenceRule arrival(String start, String end) {
        return new FenceRule("arrival", Map.of(), ActiveHours.parse(WEEKDAYS, start, end));
    }

    private static FenceRow fence() {
        return circleRow(GF, "Customer site", 1L, List.of(arrival("08:00", "10:00")), LONDON);
    }

    private final ArrivalEvaluator ev = new ArrivalEvaluator();

    // ── deadlines ───────────────────────────────────────────────────────────

    @Test
    public void constants() {
        assertEquals(60_000L, ArrivalEvaluator.NOTIFY_WITHIN_MS);
        assertEquals(1_800_000L, ArrivalEvaluator.LOCATION_STALE_MS);
    }

    @Test
    public void nextDeadlineIsTheWindowEndInTheFenceZone() {
        assertEquals(Long.valueOf(MON_1000), ArrivalEvaluator.nextDeadlineMs(fence(), MON_0700));
        assertEquals(Long.valueOf(MON_1000), ArrivalEvaluator.nextDeadlineMs(fence(), MON_0900));
    }

    @Test
    public void nextDeadlineAfterTodaysEndIsTomorrow() {
        assertEquals(Long.valueOf(TUE_1000), ArrivalEvaluator.nextDeadlineMs(fence(), MON_1000));
        assertEquals(Long.valueOf(TUE_1000), ArrivalEvaluator.nextDeadlineMs(fence(), MON_1100));
    }

    @Test
    public void nextDeadlineSkipsTheWeekend() {
        assertEquals(Long.valueOf(NEXT_MON_1000), ArrivalEvaluator.nextDeadlineMs(fence(), FRI_1000 + 1L));
    }

    @Test
    public void noArrivalRuleHasNoDeadline() {
        FenceRow f = circleRow(GF, "Depot", 1L, List.of(enterRule()), LONDON);
        assertNull(ArrivalEvaluator.nextDeadlineMs(f, MON_0700));
    }

    @Test
    public void oneTimerPerCarAtTheEarliestDeadline() {
        FenceRow early = circleRow("gf-a", "A", 1L, List.of(arrival("06:00", "09:30")), LONDON);
        FenceRow late = fence();
        assertEquals(Long.valueOf(1799055000000L),   // 2027-01-04T09:30:00Z
                ArrivalEvaluator.earliestDeadlineMs(List.of(late, early), MON_0700));
    }

    @Test
    public void windowStartOfADeadline() {
        assertEquals(MON_0800, ArrivalEvaluator.windowStartMs(fence(), MON_1000));
    }

    // ── at the deadline ─────────────────────────────────────────────────────

    @Test
    public void insideDuringTheWindowOpensNothing() {
        ArrivalEvaluator.Outcome o = ev.onDeadline(fence(), MON_1000, MON_1000 + 5_000L,
                MON_0900, MON_1000 - 60_000L, 0.0);
        assertFalse(o.open);
    }

    @Test
    public void neverInsideOpensMissedArrivalNotified() {
        ArrivalEvaluator.Outcome o = ev.onDeadline(fence(), MON_1000, MON_1000 + 5_000L,
                null, MON_1000 - 60_000L, 1234.0);
        assertTrue(o.open);
        assertEquals("critical_event.geofence_missed_arrival", o.eventId);
        assertEquals("critical_event.geofence_missed_arrival@gf-n01", o.subject());
        assertTrue("timer fired within 60 s", o.notified);
        assertEquals(1200, ((Number) o.evidence.get("distanceToFenceM")).intValue());
        assertEquals(60_000L, ((Number) o.evidence.get("lastLocationAgeMs")).longValue());
        assertEquals(Boolean.FALSE, o.evidence.get("locationStale"));
    }

    @Test
    public void insideOnlyBeforeTheWindowOpens() {
        ArrivalEvaluator.Outcome o = ev.onDeadline(fence(), MON_1000, MON_1000 + 5_000L,
                MON_0800 - 1L, MON_1000 - 60_000L, 500.0);
        assertTrue(o.open);
    }

    @Test
    public void insideAtTheWindowStartCounts() {
        assertFalse(ev.onDeadline(fence(), MON_1000, MON_1000, MON_0800, MON_1000 - 1_000L, 0.0).open);
    }

    @Test
    public void lateTimerOpensNotNotified() {
        ArrivalEvaluator.Outcome o = ev.onDeadline(fence(), MON_1000, MON_1000 + 120_000L,
                null, MON_1000 - 60_000L, 500.0);
        assertTrue(o.open);
        assertFalse("timer fired 120 s late (job down at the deadline)", o.notified);
    }

    @Test
    public void timerAt60sIsStillNotified() {
        assertTrue(ev.onDeadline(fence(), MON_1000, MON_1000 + 60_000L, null, MON_1000, 500.0).notified);
    }

    @Test
    public void staleLocationIsMarkedInEvidence() {
        ArrivalEvaluator.Outcome o = ev.onDeadline(fence(), MON_1000, MON_1000 + 5_000L,
                null, MON_1000 - 1_860_000L, 500.0);   // last location 31 min old
        assertTrue(o.open);
        assertEquals(Boolean.TRUE, o.evidence.get("locationStale"));
        assertEquals(1_860_000L, ((Number) o.evidence.get("lastLocationAgeMs")).longValue());
    }

    @Test
    public void evidenceHasNoCoordinates() {
        ArrivalEvaluator.Outcome o = ev.onDeadline(fence(), MON_1000, MON_1000, null, MON_1000, 1234.0);
        for (String k : o.evidence.keySet()) {
            String lk = k.toLowerCase(java.util.Locale.ROOT);
            assertFalse(k, lk.contains("lat") || lk.contains("lng") || lk.contains("lon"));
        }
    }

    // ── clears ──────────────────────────────────────────────────────────────

    @Test
    public void clearsAtTheNextWindowStart() {
        assertEquals(TUE_0800, ArrivalEvaluator.clearsAtMs(fence(), MON_1000));
    }

    @Test
    public void clearsWhenTheCarEnters() {
        FenceEvaluator fe = new FenceEvaluator();
        Map<String, FenceState> states = new HashMap<>();
        List<FenceRow> f = List.of(fence());
        fe.evaluate(out(MON_1100), states, f);
        fe.evaluate(out(MON_1100 + 15_000L), states, f);
        states.get(GF).markOpen("critical_event.geofence_missed_arrival");
        fe.evaluate(in(MON_1100 + 30_000L), states, f);
        List<FenceAction> acts = fe.evaluate(in(MON_1100 + 45_000L), states, f);
        assertEquals(1, acts.size());
        assertEquals(FenceAction.Kind.CLOSE, acts.get(0).kind);
        assertEquals("critical_event.geofence_missed_arrival", acts.get(0).eventId);
        assertEquals("CLEARED", acts.get(0).closeStatus);
    }

    // ── review g7 c1: zones, midnight-crossing windows, DST ─────────────────

    private static final java.time.ZoneId NEW_YORK = java.time.ZoneId.of("America/New_York");
    private static final java.time.ZoneId UTC = java.time.ZoneOffset.UTC;
    private static final List<String> ALL_DAYS = List.of("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN");

    private static long at(String iso) { return java.time.Instant.parse(iso).toEpochMilli(); }

    private static FenceRow zoned(java.time.ZoneId z, List<String> days, String start, String end) {
        return circleRow(GF, "Site", 1L, List.of(new FenceRule("arrival", Map.of(), ActiveHours.parse(days, start, end))),
                z);
    }

    @Test
    public void aNonUtcZoneMovesTheDeadline() {
        FenceRow f = zoned(NEW_YORK, ALL_DAYS, "08:00", "10:00");   // EST in January: UTC-5
        assertEquals(Long.valueOf(at("2027-01-04T15:00:00Z")), ArrivalEvaluator.nextDeadlineMs(f, at("2027-01-04T12:00:00Z")));
        assertEquals(at("2027-01-04T13:00:00Z"), ArrivalEvaluator.windowStartMs(f, at("2027-01-04T15:00:00Z")));
    }

    @Test
    public void aMidnightCrossingWindowEndsTheNextDay() {
        FenceRow f = zoned(UTC, List.of("MON"), "22:00", "02:00");   // belongs to Monday, ends Tuesday 02:00
        long tue0200 = at("2027-01-05T02:00:00Z");
        assertEquals(Long.valueOf(tue0200), ArrivalEvaluator.nextDeadlineMs(f, at("2027-01-04T23:00:00Z")));
        assertEquals("from inside the window's Tuesday part", Long.valueOf(tue0200),
                ArrivalEvaluator.nextDeadlineMs(f, at("2027-01-05T01:00:00Z")));
        assertEquals(at("2027-01-04T22:00:00Z"), ArrivalEvaluator.windowStartMs(f, tue0200));
        assertEquals(at("2027-01-11T22:00:00Z"), ArrivalEvaluator.clearsAtMs(f, tue0200));
        assertEquals(Long.valueOf(tue0200), ArrivalEvaluator.previousDeadlineMs(f, at("2027-01-05T03:00:00Z")));
        assertEquals(Long.valueOf(tue0200), ArrivalEvaluator.deadlineOfWindowAt(f, at("2027-01-05T01:59:00Z")));
        assertNull(ArrivalEvaluator.deadlineOfWindowAt(f, at("2027-01-05T02:01:00Z")));
    }

    @Test
    public void springForwardShiftsAGappedEndByTheGap() {
        // 2027-03-14: New York clocks go 02:00 EST -> 03:00 EDT; a 02:30 end does not exist and resolves to 03:30 EDT
        FenceRow f = zoned(NEW_YORK, List.of("SUN"), "01:00", "02:30");
        assertEquals(Long.valueOf(at("2027-03-14T07:30:00Z")),
                ArrivalEvaluator.nextDeadlineMs(f, at("2027-03-14T05:00:00Z")));
        assertEquals(at("2027-03-14T06:00:00Z"), ArrivalEvaluator.windowStartMs(f, at("2027-03-14T07:30:00Z")));
    }

    @Test
    public void fallBackUsesTheFirstOfARepeatedEnd() {
        // 2027-11-07: New York clocks go 02:00 EDT -> 01:00 EST; 01:30 happens twice, the first (EDT) is the deadline
        FenceRow f = zoned(NEW_YORK, List.of("SUN"), "00:30", "01:30");
        assertEquals(Long.valueOf(at("2027-11-07T05:30:00Z")),
                ArrivalEvaluator.nextDeadlineMs(f, at("2027-11-07T04:00:00Z")));
    }

    // ── review g7 c1 W1: credit by window, not by the latest inside reading ─

    private static FenceState walk(List<FenceRow> fs, long... insideOutside) {
        // pairs: car time, 1 = inside / 0 = outside; each reading is followed by the engine's credit
        FenceEvaluator fe = new FenceEvaluator();
        Map<String, FenceState> states = new HashMap<>();
        for (int i = 0; i < insideOutside.length; i += 2) {
            long t = insideOutside[i];
            fe.evaluate(insideOutside[i + 1] == 1 ? in(t) : out(t), states, fs);
            ArrivalEvaluator.credit(fs.get(0), states.get(GF), t);
        }
        return states.get(GF);
    }

    @Test
    public void insideInTheWindowThenReEnteringAfterTheDeadlineStillCountsTheWindow() {
        long m = 60_000L;
        FenceState st = walk(List.of(fence()), MON_0700, 0, MON_0700 + 15_000L, 0,
                MON_0900 + 30 * m, 1, MON_0900 + 30 * m + 15_000L, 1,        // inside 09:30
                MON_0900 + 45 * m, 0, MON_0900 + 45 * m + 15_000L, 0,        // left 09:45
                MON_1000 + 10 * m, 1, MON_1000 + 10 * m + 15_000L, 1,        // back 10:10 (after the deadline)
                MON_1000 + 20 * m, 0, MON_1000 + 20 * m + 15_000L, 0);       // left 10:20
        assertTrue("a late timer still sees the 09:30 visit", ArrivalEvaluator.insideFor(st, MON_1000));
    }

    @Test
    public void firstEnteringAfterTheDeadlineIsNotArrived() {
        long m = 60_000L;
        FenceState st = walk(List.of(fence()), MON_0700, 0, MON_0700 + 15_000L, 0,
                MON_1000 + 10 * m, 1, MON_1000 + 10 * m + 15_000L, 1);       // first inside 10:10, still inside
        assertFalse("inside since after the deadline", ArrivalEvaluator.insideFor(st, MON_1000));
    }

    @Test
    public void parkedInsideSinceBeforeTheWindowIsArrived() {
        FenceState st = walk(List.of(fence()), MON_0700, 1, MON_0700 + 15_000L, 1);
        assertTrue(ArrivalEvaluator.insideFor(st, MON_1000));
    }

    @Test
    public void aLaterWindowsCreditDoesNotCountForAnEarlierDeadline() {
        long m = 60_000L;
        FenceState st = walk(List.of(fence()), MON_0700, 0, MON_0700 + 15_000L, 0,
                TUE_0800 + 30 * m, 1, TUE_0800 + 30 * m + 15_000L, 1,
                TUE_0800 + 40 * m, 0, TUE_0800 + 40 * m + 15_000L, 0);
        assertFalse(ArrivalEvaluator.insideFor(st, MON_1000));
        assertTrue(ArrivalEvaluator.insideFor(st, TUE_1000));
    }

    // ── review g7 c1 W7: the arrival rule as the commands API writes it ─────

    private static software.amazon.awssdk.services.dynamodb.model.AttributeValue sv(String v) {
        return software.amazon.awssdk.services.dynamodb.model.AttributeValue.builder().s(v).build();
    }

    private static FenceRow.ParseResult parseArrival(List<String> days, String start, String end, boolean hoursMap) {
        java.util.Map<String, software.amazon.awssdk.services.dynamodb.model.AttributeValue> r = new java.util.LinkedHashMap<>();
        r.put("type", sv("arrival"));
        List<software.amazon.awssdk.services.dynamodb.model.AttributeValue> d = new java.util.ArrayList<>();
        for (String x : days) d.add(sv(x));
        r.put("days", software.amazon.awssdk.services.dynamodb.model.AttributeValue.builder().l(d).build());
        if (start != null) r.put("start", sv(start));
        r.put("end", sv(end));
        r.put("window_minutes", software.amazon.awssdk.services.dynamodb.model.AttributeValue.builder().n("120").build());
        if (hoursMap) {
            r.put("active_hours", software.amazon.awssdk.services.dynamodb.model.AttributeValue.builder().m(Map.of(
                    "days", software.amazon.awssdk.services.dynamodb.model.AttributeValue.builder().l(List.of(sv("SUN"))).build(),
                    "start", sv("01:00"), "end", sv("02:00"))).build());
        }
        java.util.Map<String, software.amazon.awssdk.services.dynamodb.model.AttributeValue> item = new java.util.LinkedHashMap<>();
        item.put("geofenceId", sv("gf-p1"));
        item.put("scope", sv("vehicle"));
        item.put("vehicleId", sv("V1"));
        item.put("name", sv("Site"));
        item.put("shape", sv("circle"));
        item.put("centerLat", software.amazon.awssdk.services.dynamodb.model.AttributeValue.builder().n("47.6").build());
        item.put("centerLng", software.amazon.awssdk.services.dynamodb.model.AttributeValue.builder().n("-122.3").build());
        item.put("radiusKm", software.amazon.awssdk.services.dynamodb.model.AttributeValue.builder().n("1").build());
        item.put("timezone", sv("UTC"));
        item.put("version", software.amazon.awssdk.services.dynamodb.model.AttributeValue.builder().n("1").build());
        item.put("createdAt", sv("2026-12-01T00:00:00+00:00"));
        item.put("rules", software.amazon.awssdk.services.dynamodb.model.AttributeValue.builder().l(List.of(
                software.amazon.awssdk.services.dynamodb.model.AttributeValue.builder().m(r).build())).build());
        Map<String, Map<String, double[]>> b = new java.util.LinkedHashMap<>();
        b.put("enter", Map.of());
        b.put("exit", Map.of());
        b.put("dwell", Map.of("minutes", new double[]{5, 1440}));
        b.put("speed", Map.of("limit_kph", new double[]{5, 130}));
        b.put("arrival", noWindowBounds ? Map.of() : Map.of("window_minutes", new double[]{1, 720}));
        return FenceRow.parse(item, new FenceRuleBounds(b));
    }

    private static boolean noWindowBounds;

    @Test
    public void anArrivalRuleIsRefusedWhenTheCatalogRowHasNoWindowBounds() {
        noWindowBounds = true;
        try {
            FenceRow.ParseResult r = parseArrival(WEEKDAYS, "08:00", "10:00", false);
            assertNull("fail visible: no bounds, no rule", r.row);
            assertTrue(r.refusals.toString(), r.refusals.toString().contains("window_minutes out of bounds"));
        } finally {
            noWindowBounds = false;
        }
    }

    @Test
    public void exactlyTwelveHoursIsAccepted() {
        assertNotNull(parseArrival(WEEKDAYS, "06:00", "18:00", false).row);
    }

    @Test
    public void theApiShapedArrivalRuleParsesWithItsWindow() {
        FenceRow.ParseResult r = parseArrival(WEEKDAYS, "08:00", "10:00", false);
        assertNotNull(r.refusals.toString(), r.row);
        assertEquals("08:00-10:00", ArrivalEvaluator.arrivalRule(r.row).activeHours.label());
    }

    @Test
    public void anActiveHoursMapOnAnArrivalRuleIsNotUsed() {
        FenceRow.ParseResult r = parseArrival(WEEKDAYS, "08:00", "10:00", true);
        assertEquals("08:00-10:00", ArrivalEvaluator.arrivalRule(r.row).activeHours.label());
    }

    @Test
    public void aWindowOverTwelveHoursIsRefused() {
        FenceRow.ParseResult r = parseArrival(WEEKDAYS, "06:00", "18:01", false);
        assertNull(r.row);
        assertTrue(r.refusals.toString(), r.refusals.toString().contains("window_minutes out of bounds"));
    }

    @Test
    public void aMalformedStartOrNoDaysIsRefused() {
        assertNull(parseArrival(WEEKDAYS, "8:00", "10:00", false).row);
        assertNull(parseArrival(WEEKDAYS, null, "10:00", false).row);
        assertNull(parseArrival(List.of(), "08:00", "10:00", false).row);
    }
}
