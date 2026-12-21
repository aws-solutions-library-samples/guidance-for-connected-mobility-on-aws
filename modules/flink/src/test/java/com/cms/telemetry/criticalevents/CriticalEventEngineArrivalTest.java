// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.cms.telemetry.criticalevents.geofence.FenceSource;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.streaming.api.operators.KeyedProcessOperator;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;
import org.junit.After;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

import static org.junit.Assert.*;

/**
 * Geofencing T7.1: missed arrival wired into the engine (spec D6). One processing-time timer per car at the earliest
 * deadline; at the deadline a car never inside during the window opens {@code geofence_missed_arrival@<gf>}, notified
 * only when the timer fired within 60 s; clears on entry or at the next window's start. Fence window: every day
 * 08:00-10:00 UTC. All numbers are literals.
 */
public class CriticalEventEngineArrivalTest {

    private static final long DAY = 86_400_000L;
    private static final long MON_0000 = 1_799_020_800_000L;   // 2027-01-04T00:00:00Z, a Monday
    private static final long H = 3_600_000L;
    private static final long MON_0700 = MON_0000 + 7 * H;
    private static final long MON_0800 = MON_0000 + 8 * H;
    private static final long MON_0900 = MON_0000 + 9 * H;
    private static final long MON_1000 = MON_0000 + 10 * H;
    private static final long TUE_0800 = MON_0800 + DAY;
    private static final long TUE_0900 = MON_0900 + DAY;
    private static final long TUE_1000 = MON_1000 + DAY;
    private static final String V = "V1";
    private static final String GF = "gf-arr1";
    private static final String MISSED = "critical_event.geofence_missed_arrival@gf-arr1";
    private static final double IN_LAT = 47.6062, IN_LNG = -122.3321;
    private static final double OUT_LAT = 47.6242, OUT_LNG = -122.3321;   // 2.0 km north: 1.0 km outside the edge

    private KeyedOneInputStreamOperatorTestHarness<String, String, String> h;
    private CriticalEventEngine engine;
    private InMemoryEpisodeStore store;

    @After
    public void close() throws Exception {
        if (h != null) h.close();
    }

    private static AttributeValue s(String v) { return AttributeValue.builder().s(v).build(); }
    private static AttributeValue n(String v) { return AttributeValue.builder().n(v).build(); }

    /** The arrival rule as the commands API writes it (window at the rule's top level, window_minutes derived). */
    static AttributeValue arrivalRule(String start, String end, String minutes) {
        Map<String, AttributeValue> r = new LinkedHashMap<>();
        r.put("type", s("arrival"));
        List<AttributeValue> days = new ArrayList<>();
        for (String d : List.of("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")) days.add(s(d));
        r.put("days", AttributeValue.builder().l(days).build());
        r.put("start", s(start));
        r.put("end", s(end));
        r.put("window_minutes", n(minutes));
        return AttributeValue.builder().m(r).build();
    }

    static Map<String, AttributeValue> arrivalFence(String gf, String vehicleId, String scope, AttributeValue rule) {
        return arrivalFence(gf, vehicleId, scope, rule, "UTC", "1");
    }

    static Map<String, AttributeValue> arrivalFence(String gf, String vehicleId, String scope, AttributeValue rule,
                                                    String zone, String version) {
        Map<String, AttributeValue> item = new LinkedHashMap<>();
        item.put("geofenceId", s(gf));
        item.put("schemaVersion", n("2"));
        item.put("scope", s(scope));
        if ("vehicle".equals(scope)) item.put("vehicleId", s(vehicleId));
        else item.put("fleetId", s("fleet-1"));
        item.put("name", s("Customer site"));
        item.put("shape", s("circle"));
        item.put("centerLat", n("47.6062"));
        item.put("centerLng", n("-122.3321"));
        item.put("radiusKm", n("1.0"));
        item.put("timezone", s(zone));
        item.put("rules", AttributeValue.builder().l(List.of(rule)).build());
        item.put("active", AttributeValue.builder().bool(true).build());
        item.put("createdAt", s("2026-12-01T00:00:00+00:00"));
        item.put("version", n(version));
        return item;
    }

    private static SignalCatalog catalog() {
        List<SignalCatalog.Entry> e = new ArrayList<>();
        e.add(new SignalCatalog.Entry(60, "ignitionOn", List.of(), "bool", null, "Vehicle.CMS.Powertrain.IgnitionOn"));
        e.add(new SignalCatalog.Entry(66, "speed", List.of(), "mph", null, "Vehicle.Speed"));
        return SignalCatalog.of(e);
    }

    private void start(String id, List<Map<String, AttributeValue>> fences, List<Map<String, AttributeValue>> rows)
            throws Exception {
        start(id, fences, rows, catalog(), List.of());
    }

    private void start(String id, List<Map<String, AttributeValue>> fences, List<Map<String, AttributeValue>> rows,
                       SignalCatalog cat, List<EventRule> rules) throws Exception {
        store = InMemoryEpisodeStore.register(id);
        FixedRuleSource.set(id, cat, rules);
        CriticalEventEngineFenceTest.SwitchScanner.ROWS.put(id, fences);
        CriticalEventEngineFenceTest.SwitchScanner.RULES.put(id, rows);
        CriticalEventEngineFenceTest.SwitchScanner.FAIL.put(id, false);
        CriticalEventEngineFenceTest.SwitchScanner.RULE_SCANS.put(id, 0);
        FenceSource fs = FenceSource.reloadingBounds("fences",
                new CriticalEventEngineFenceTest.SwitchScanner(id), "rules",
                com.cms.telemetry.criticalevents.geofence.FenceSource.DirectExecutor.INSTANCE);
        engine = new CriticalEventEngine(FixedRuleSource.ref(id), InMemoryEpisodeStore.factory(id),
                vehicleId -> null, null, fs, null);
        h = new KeyedOneInputStreamOperatorTestHarness<>(new KeyedProcessOperator<>(engine),
                CriticalEventEngine.VEHICLE_ID, Types.STRING);
        h.open();
    }

    private void start(String id) throws Exception {
        start(id, List.of(arrivalFence(GF, V, "vehicle", arrivalRule("08:00", "10:00", "120"))),
                CriticalEventEngineFenceTest.catalogRows(true, null));
    }

    private void loc(long carMs, double lat, double lng) throws Exception {
        long pt = carMs + 500L;
        h.setStateTtlProcessingTime(pt);
        h.setProcessingTime(pt);
        h.processElement(Records.sim(V, carMs).put("lat", lat).put("lng", lng).json(), pt);
    }

    private void out(long carMs) throws Exception { loc(carMs, OUT_LAT, OUT_LNG); }
    private void in(long carMs) throws Exception { loc(carMs, IN_LAT, IN_LNG); }

    private void advanceTo(long procMs) throws Exception {
        h.setStateTtlProcessingTime(procMs);
        h.setProcessingTime(procMs);
    }

    private List<InMemoryEpisodeStore.Stored> missed() { return store.episodes(V, MISSED); }

    // ── opens ────────────────────────────────────────────────────────────────

    @Test
    public void neverInsideOpensAtTheDeadlineNotified() throws Exception {
        start("arr-never-inside");
        out(MON_0700);
        out(MON_0700 + 15_000L);
        out(MON_0900);
        out(MON_1000 - 60_000L);
        assertTrue(missed().isEmpty());
        advanceTo(MON_1000 + 1_000L);
        List<InMemoryEpisodeStore.Stored> eps = missed();
        assertEquals(1, eps.size());
        InMemoryEpisodeStore.Stored ep = eps.get(0);
        assertEquals(Episode.Status.OPEN, ep.status);
        assertTrue("timer fired 1 s after the deadline", ep.notified);
        assertEquals("EVT_GEOFENCE_MISSED_ARRIVAL", ep.opened.alertCode);
        assertEquals("EP#critical_event.geofence_missed_arrival@gf-arr1#" + MON_1000, ep.opened.episodeKey);
        assertEquals(MON_1000, ep.opened.openedAtCarMs);
        Map<String, Object> a = ep.opened.attributes;
        assertEquals("gf-arr1", a.get("geofenceId"));
        assertEquals("Customer site", a.get("fenceName"));
        assertEquals("fleet", a.get("addressee"));
        assertEquals("record", a.get("delivery"));
        assertEquals("08:00-10:00", a.get("arrival"));
        assertEquals(Boolean.FALSE, a.get("locationStale"));
        Map<String, Object> d = deadlineFact(ep);
        assertEquals(1000L, ((Number) d.get("distanceToFenceM")).longValue());
        assertEquals(60_000L, ((Number) d.get("lastLocationAgeMs")).longValue());
        assertEquals(MON_1000, ((Number) d.get("deadlineMs")).longValue());
        assertEquals(MON_0800, ((Number) d.get("windowStartMs")).longValue());
        for (Map<String, Object> f : ep.opened.evidenceFacts) {
            for (String k : f.keySet()) {
                String lk = k.toLowerCase(java.util.Locale.ROOT);
                assertFalse(k, lk.contains("lat") || lk.contains("lng") || lk.contains("lon"));
            }
        }
    }

    private static Map<String, Object> deadlineFact(InMemoryEpisodeStore.Stored ep) {
        for (Map<String, Object> f : ep.opened.evidenceFacts) if ("geofence.deadline".equals(f.get("kind"))) return f;
        fail("no geofence.deadline evidence");
        return null;
    }

    @Test
    public void lateTimerOpensNotNotified() throws Exception {
        start("arr-late");
        out(MON_0700);
        out(MON_0700 + 15_000L);
        advanceTo(MON_1000 + 120_000L);   // job down at the deadline: the timer fires 2 min late
        assertEquals(1, missed().size());
        assertFalse(missed().get(0).notified);
    }

    @Test
    public void silentCarOpensWithLocationStale() throws Exception {
        start("arr-stale");
        out(MON_0700);
        out(MON_0700 + 15_000L);
        out(MON_0900 + 20 * 60_000L - 60_000L);   // last location 41 min before the deadline
        advanceTo(MON_1000 + 1_000L);
        assertEquals(1, missed().size());
        assertEquals(Boolean.TRUE, missed().get(0).opened.attributes.get("locationStale"));
        assertEquals(Boolean.TRUE, deadlineFact(missed().get(0)).get("locationStale"));
    }

    // ── opens nothing ────────────────────────────────────────────────────────

    @Test
    public void arrivingInTheWindowOpensNothing() throws Exception {
        start("arr-arrived");
        out(MON_0700);
        out(MON_0700 + 15_000L);
        in(MON_0900);
        in(MON_0900 + 15_000L);
        out(MON_0900 + 30 * 60_000L);
        out(MON_0900 + 30 * 60_000L + 15_000L);   // left again before the deadline
        advanceTo(MON_1000 + 1_000L);
        assertTrue(missed().isEmpty());
    }

    @Test
    public void insideSinceBeforeTheWindowAndSilentOpensNothing() throws Exception {
        start("arr-parked-inside");
        in(MON_0700);
        in(MON_0700 + 15_000L);
        advanceTo(MON_1000 + 1_000L);
        assertTrue(missed().isEmpty());
    }

    @Test
    public void firstSeenAfterTheWindowStartedOpensNothing() throws Exception {
        start("arr-first-seen-mid-window");
        out(MON_0900);
        out(MON_0900 + 15_000L);
        advanceTo(MON_1000 + 1_000L);
        assertTrue("the car may have been inside before it was first seen", missed().isEmpty());
    }

    @Test
    public void disabledCatalogRowOpensNothing() throws Exception {
        start("arr-disabled", List.of(arrivalFence(GF, V, "vehicle", arrivalRule("08:00", "10:00", "120"))),
                CriticalEventEngineFenceTest.catalogRows(true, "critical_event.geofence_missed_arrival"));
        out(MON_0700);
        out(MON_0700 + 15_000L);
        advanceTo(MON_1000 + 1_000L);
        assertTrue(missed().isEmpty());
    }

    @Test
    public void fleetScopedArrivalIsNotEvaluated() throws Exception {
        start("arr-fleet", List.of(arrivalFence(GF, V, "fleet", arrivalRule("08:00", "10:00", "120"))),
                CriticalEventEngineFenceTest.catalogRows(true, null));
        out(MON_0700);
        out(MON_0700 + 15_000L);
        advanceTo(MON_1000 + 1_000L);
        assertTrue(missed().isEmpty());
        assertEquals(0, h.numProcessingTimeTimers());
    }

    // ── clears ───────────────────────────────────────────────────────────────

    @Test
    public void clearsWhenTheCarEnters() throws Exception {
        start("arr-clear-enter");
        out(MON_0700);
        out(MON_0700 + 15_000L);
        advanceTo(MON_1000 + 1_000L);
        in(MON_1000 + 20 * 60_000L);
        in(MON_1000 + 20 * 60_000L + 15_000L);
        assertEquals(Episode.Status.CLEARED, missed().get(0).status);
    }

    @Test
    public void clearsAtTheNextWindowStartThenJudgesTheNextDeadline() throws Exception {
        start("arr-clear-next-start");
        out(MON_0700);
        out(MON_0700 + 15_000L);
        advanceTo(MON_1000 + 1_000L);
        assertEquals(1, missed().size());
        advanceTo(TUE_0800 + 1_000L);
        assertEquals(Episode.Status.CLEARED, missed().get(0).status);
        assertEquals(Long.valueOf(TUE_0800), missed().get(0).closedAtCarMs);
        advanceTo(TUE_1000 + 1_000L);   // silent all day Tuesday: a second, stale episode
        assertEquals(2, missed().size());
        assertEquals(Boolean.TRUE, missed().get(1).opened.attributes.get("locationStale"));
        // each deadline judged once: Monday's is not re-tried at Tuesday's clear (the store's key would refuse it)
        assertEquals(2, store.calls.getOrDefault("open", 0).intValue());
    }

    @Test
    public void aDeadlineIsJudgedOnce() throws Exception {
        start("arr-once");
        out(MON_0700);
        out(MON_0700 + 15_000L);
        advanceTo(MON_1000 + 1_000L);
        out(MON_1000 + 60_000L);              // records after the deadline re-register the timer
        out(MON_1000 + 75_000L);
        advanceTo(MON_1000 + 30 * 60_000L);
        assertEquals(1, missed().size());
    }

    // ── timers ───────────────────────────────────────────────────────────────

    @Test
    public void oneArrivalTimerPerCarAtTheEarliestDeadline() throws Exception {
        start("arr-one-timer", List.of(
                arrivalFence(GF, V, "vehicle", arrivalRule("08:00", "10:00", "120")),
                arrivalFence("gf-arr2", V, "vehicle", arrivalRule("06:00", "09:30", "210"))),
                CriticalEventEngineFenceTest.catalogRows(true, null));
        out(MON_0700 - 2 * H);
        for (int i = 1; i <= 20; i++) out(MON_0700 - 2 * H + i * 15_000L);
        assertEquals("one arrival timer, however many records", 1, h.numProcessingTimeTimers());
        advanceTo(MON_0900 + 30 * 60_000L + 1_000L);   // 09:30 deadline of gf-arr2 only
        assertEquals(1, store.episodes(V, "critical_event.geofence_missed_arrival@gf-arr2").size());
        assertTrue(missed().isEmpty());
        advanceTo(MON_1000 + 1_000L);
        assertEquals(1, missed().size());
    }

    @Test
    public void coldStartReRegistersOnTheFirstRecord() throws Exception {
        start("arr-cold-start");
        assertEquals(0, h.numProcessingTimeTimers());
        out(MON_0700);
        assertEquals("the first record registers the arrival timer", 1, h.numProcessingTimeTimers());
    }

    @Test
    public void removedFenceLeavesNoArrivalTimer() throws Exception {
        start("arr-removed");
        out(MON_0700);
        out(MON_0700 + 15_000L);
        assertEquals(1, h.numProcessingTimeTimers());
        CriticalEventEngineFenceTest.SwitchScanner.ROWS.put("arr-removed", List.of());
        out(MON_0700 + 2 * 60_000L);   // after the 60 s fence reload
        assertEquals(0, h.numProcessingTimeTimers());
        advanceTo(MON_1000 + 1_000L);
        assertTrue(missed().isEmpty());
    }

    // ── review g7 c1: store failures, rehydration, version, retry, shared timers, zones ──

    private void missMonday() throws Exception {
        out(MON_0700);
        out(MON_0700 + 15_000L);
        advanceTo(MON_1000 + 1_000L);
        assertEquals(1, missed().size());
    }

    @Test
    public void aClearThatThrowsRetriesEvery15sNotAtOnce() throws Exception {
        start("arr-clear-throws");
        missMonday();
        int closes = store.calls.getOrDefault("close", 0);
        store.failNext("close", 3);
        advanceTo(TUE_0800 + 1_000L);
        assertEquals("one close per fire, no hot loop", closes + 1, store.calls.get("close").intValue());
        assertEquals(Episode.Status.OPEN, missed().get(0).status);
        advanceTo(TUE_0800 + 16_000L);
        advanceTo(TUE_0800 + 31_000L);
        advanceTo(TUE_0800 + 46_000L);
        assertEquals(closes + 4, store.calls.get("close").intValue());
        assertEquals(Episode.Status.CLEARED, missed().get(0).status);
        advanceTo(TUE_1000 + 1_000L);
        assertEquals("Tuesday's deadline still judged", 2, missed().size());
    }

    @Test
    public void aClearOfAMarkerClosedElsewhereStopsAndTheNextDeadlineIsJudged() throws Exception {
        start("arr-clear-not-ours");
        missMonday();
        int closes = store.calls.getOrDefault("close", 0);
        store.closeByOperator(V, MISSED);
        advanceTo(TUE_0800 + 1_000L);
        advanceTo(TUE_0800 + 5 * 60_000L);
        assertEquals("one close attempt, then the local open state is dropped", closes + 1,
                store.calls.get("close").intValue());
        advanceTo(TUE_1000 + 1_000L);
        assertEquals(2, missed().size());
        assertEquals(Episode.Status.OPEN, missed().get(1).status);
    }

    @Test
    public void anOpenThatThrowsIsRetriedAndStillNotified() throws Exception {
        start("arr-open-throws");
        out(MON_0700);
        out(MON_0700 + 15_000L);
        store.failNext("open", 1);
        advanceTo(MON_1000 + 1_000L);
        assertTrue(missed().isEmpty());
        advanceTo(MON_1000 + 16_000L);
        assertEquals(1, missed().size());
        assertTrue("retried 16 s after the deadline: still within 60 s", missed().get(0).notified);
    }

    @Test
    public void aRehydratedOpenMissedArrivalClearsAtTheNextWindowStart() throws Exception {
        start("arr-rehydrate");
        Map<String, Object> attrs = new LinkedHashMap<>();
        attrs.put("family", "geofence");
        attrs.put("eventId", "critical_event.geofence_missed_arrival");
        attrs.put("geofenceId", GF);
        attrs.put("fenceVersion", 1L);
        store.seedOpen(new Episode(V, MISSED, "EP#" + MISSED + "#" + MON_1000, "EVT_GEOFENCE_MISSED_ARRIVAL", 1,
                CriticalEventEngine.ENGINE_VERSION, "arrival", null, true, MON_1000, MON_1000, MON_1000,
                MON_1000 + 7 * DAY, MON_1000, null, List.of(), List.of(), false, 0, Episode.TRIGGER_CLOUD, null, null,
                attrs));
        out(MON_1000 + 20 * 60_000L);   // cold start: the first record rehydrates the marker
        advanceTo(TUE_0800 + 1_000L);
        assertEquals(1, missed().size());
        assertEquals(Episode.Status.CLEARED, missed().get(0).status);
        assertEquals(Long.valueOf(TUE_0800), missed().get(0).closedAtCarMs);
    }

    @Test
    public void aFenceEditedWhileTheCarIsSilentIsNotJudgedOnTheOldState() throws Exception {
        start("arr-version");
        out(MON_0700);
        out(MON_0700 + 15_000L);
        CriticalEventEngineFenceTest.SwitchScanner.ROWS.put("arr-version", List.of(
                arrivalFence(GF, V, "vehicle", arrivalRule("08:00", "10:00", "120"), "UTC", "2")));
        advanceTo(MON_1000 + 1_000L);
        assertTrue(missed().isEmpty());
    }

    @Test
    public void aFenceListNotLoadedAtTheDeadlineRetriesAndOpensLate() throws Exception {
        start("arr-not-loaded");
        out(MON_0700);
        out(MON_0700 + 15_000L);
        CriticalEventEngineFenceTest.SwitchScanner.RULES.put("arr-not-loaded",
                CriticalEventEngineFenceTest.catalogRows(false, null));   // bounds without arrival: not evaluable
        advanceTo(MON_1000 + 1_000L);
        assertTrue(missed().isEmpty());
        CriticalEventEngineFenceTest.SwitchScanner.RULES.put("arr-not-loaded",
                CriticalEventEngineFenceTest.catalogRows(true, null));
        advanceTo(MON_1000 + 62_000L);
        assertEquals(1, missed().size());
        assertFalse("judged 61 s after the deadline", missed().get(0).notified);
    }

    @Test
    public void aNonUtcZoneSetsTheDeadline() throws Exception {
        start("arr-new-york", List.of(arrivalFence(GF, V, "vehicle", arrivalRule("08:00", "10:00", "120"),
                "America/New_York", "1")), CriticalEventEngineFenceTest.catalogRows(true, null));
        long ny0700 = MON_0000 + 12 * H;   // 07:00 EST
        out(ny0700);
        out(ny0700 + 15_000L);
        advanceTo(MON_1000 + 1_000L);   // 10:00 UTC is 05:00 in New York: nothing yet
        assertTrue(missed().isEmpty());
        advanceTo(MON_0000 + 15 * H + 1_000L);
        assertEquals(1, missed().size());
        assertEquals(MON_0000 + 15 * H, missed().get(0).opened.openedAtCarMs);
    }

    private static final String ABS = "critical_event.absence_fixture";

    private void startWithAbsence(String id) throws Exception {
        start(id, List.of(arrivalFence(GF, V, "vehicle", arrivalRule("08:00", "10:00", "120"))),
                CriticalEventEngineFenceTest.catalogRows(true, null), TestCatalog.catalog(),
                EngineHarness.rules(List.of(CriticalEventEngineAbsenceTest.absenceRow())));
    }

    private void coolant(long procMs, double v) throws Exception {
        advanceTo(procMs);
        h.processElement(Records.sim(V, procMs - 500L).put("coolant_temp", v).json(), procMs);
    }

    @Test
    public void anAbsenceDisarmDoesNotDeleteTheArrivalTimerAtTheSameTime() throws Exception {
        startWithAbsence("arr-shared-absence-disarm");
        out(MON_0700);
        out(MON_0700 + 15_000L);
        advanceTo(MON_0700 + 10 * 60_000L);   // the first-record retry (yesterday's deadline) has run: timer at 10:00
        coolant(MON_1000 - 30_000L, 260);   // absence armed: its timer is MON_1000, the arrival timer's time
        coolant(MON_1000 - 20_000L, 200);   // disarmed: its timer is deleted unless shared
        advanceTo(MON_1000 + 1_000L);
        assertEquals("the arrival deadline still fired", 1, missed().size());
    }

    @Test
    public void anArrivalTimerMoveDoesNotDeleteAnAbsenceTimerAtTheSameTime() throws Exception {
        startWithAbsence("arr-shared-arrival-move");
        out(MON_0700);
        out(MON_0700 + 15_000L);
        advanceTo(MON_0700 + 10 * 60_000L);   // the first-record retry (yesterday's deadline) has run: timer at 10:00
        CriticalEventEngineFenceTest.SwitchScanner.ROWS.put("arr-shared-arrival-move", List.of());
        coolant(MON_1000 - 30_000L, 260);   // absence timer at MON_1000; this record reloads the (empty) fence list
        loc(MON_1000 - 25_500L, OUT_LAT, OUT_LNG);   // fence gone: the arrival timer is dropped
        advanceTo(MON_1000 + 1_000L);
        assertTrue(missed().isEmpty());
        assertEquals("the absence timer still fired", 1, store.episodes(V, ABS).size());
    }

    // ── review g7 c2 (fix group F7.2): a car that keeps reporting, late entry, failed entry clear, TTL ──

    /** A reading at car time {@code carMs} processed at {@code procMs} (a car clock ahead, a late delivery). */
    private void locAt(long carMs, long procMs, double lat, double lng) throws Exception {
        h.setStateTtlProcessingTime(procMs);
        h.setProcessingTime(procMs);
        h.processElement(Records.sim(V, carMs).put("lat", lat).put("lng", lng).json(), procMs);
    }

    /** The car reports outside every 10 s over {@code [fromMs, toMs]} (each record at car time + 500 ms). */
    private void reportOutside(long fromMs, long toMs) throws Exception {
        for (long t = fromMs; t <= toMs; t += 10_000L) out(t);
    }

    @Test
    public void anOpenThatThrowsIsRetriedWhileTheCarKeepsReporting() throws Exception {
        start("arr-open-throws-reporting");
        out(MON_0700);
        out(MON_0700 + 15_000L);
        store.failNext("open", 1);
        advanceTo(MON_1000 + 1_000L);
        assertTrue(missed().isEmpty());
        reportOutside(MON_1000 + 2_000L, MON_1000 + 50_000L);   // records must not move the 15 s retry
        assertEquals("Monday's missed arrival opened on the retry", 1, missed().size());
        assertTrue("retried within 60 s of the deadline", missed().get(0).notified);
        assertEquals(MON_1000, missed().get(0).opened.openedAtCarMs);
        assertEquals(2, store.calls.get("open").intValue());
    }

    @Test
    public void aClearThatThrowsIsRetriedWhileTheCarKeepsReporting() throws Exception {
        start("arr-clear-throws-reporting");
        missMonday();
        int closes = store.calls.getOrDefault("close", 0);
        store.failNext("close", 1);
        advanceTo(TUE_0800 + 1_000L);
        assertEquals(Episode.Status.OPEN, missed().get(0).status);
        reportOutside(TUE_0800 + 2_000L, TUE_0800 + 30_000L);
        assertEquals("the clear retried within ~15 s", closes + 2, store.calls.get("close").intValue());
        assertEquals(Episode.Status.CLEARED, missed().get(0).status);
        assertEquals(Long.valueOf(TUE_0800), missed().get(0).closedAtCarMs);
        reportOutside(TUE_0800 + 40_000L, TUE_0800 + 20 * 60_000L);
        advanceTo(TUE_1000 + 1_000L);
        assertEquals("Tuesday's deadline judged", 2, missed().size());
        assertTrue("on time", missed().get(1).notified);
    }

    @Test
    public void anEntryConfirmedAfterTheDeadlineButProcessedBeforeTheFireOpensAndClears() throws Exception {
        start("arr-late-entry-before-fire");
        out(MON_0700);
        out(MON_0700 + 15_000L);
        // the car's clock runs 3 s ahead: inside readings at car 10:00:01 and 10:00:03, processed before 10:00
        locAt(MON_1000 + 1_000L, MON_1000 - 2_000L, IN_LAT, IN_LNG);
        locAt(MON_1000 + 3_000L, MON_1000 - 1_000L, IN_LAT, IN_LNG);
        advanceTo(MON_1000 + 1_000L);
        assertEquals("late: a missed arrival is recorded", 1, missed().size());
        advanceTo(MON_1000 + 5_000L);   // the clear is due at the entry's car time (10:00:03)
        assertEquals(Episode.Status.CLEARED, missed().get(0).status);
        assertEquals("cleared at the entry, as in the on-time order", Long.valueOf(MON_1000 + 3_000L),
                missed().get(0).closedAtCarMs);
    }

    @Test
    public void aLateEntryBeforeALateFireClearsInTheSameFire() throws Exception {
        start("arr-late-entry-late-fire");
        out(MON_0700);
        out(MON_0700 + 15_000L);
        locAt(MON_1000 + 1_000L, MON_1000 - 2_000L, IN_LAT, IN_LNG);
        locAt(MON_1000 + 3_000L, MON_1000 - 1_000L, IN_LAT, IN_LNG);
        advanceTo(MON_1000 + 10_000L);   // the fire runs after the entry's car time
        assertEquals(1, missed().size());
        assertEquals("cleared in the fire that opened it", Episode.Status.CLEARED, missed().get(0).status);
        assertEquals(Long.valueOf(MON_1000 + 3_000L), missed().get(0).closedAtCarMs);
    }

    @Test
    public void anEntryClearThatThrowsIsRetriedAndTheNextDayIsJudged() throws Exception {
        start("arr-entry-clear-throws");
        missMonday();
        store.failNext("close", 1);
        in(MON_1000 + 20 * 60_000L);
        in(MON_1000 + 20 * 60_000L + 15_000L);   // ENTERED: the clear throws
        assertEquals(Episode.Status.OPEN, missed().get(0).status);
        in(MON_1000 + 20 * 60_000L + 25_000L);
        in(MON_1000 + 20 * 60_000L + 35_000L);   // retried within ~15 s while the car reports
        assertEquals(Episode.Status.CLEARED, missed().get(0).status);
        assertEquals("cleared at the entry's car time", Long.valueOf(MON_1000 + 20 * 60_000L + 15_000L),
                missed().get(0).closedAtCarMs);
        out(MON_1000 + H);
        out(MON_1000 + H + 15_000L);   // it leaves; never back on Tuesday
        advanceTo(TUE_1000 + 1_000L);
        assertEquals("Tuesday judged on its own episode", 2, missed().size());
        assertEquals(Episode.Status.OPEN, missed().get(1).status);
        assertEquals(TUE_1000, missed().get(1).opened.openedAtCarMs);
    }

    @Test
    public void aFenceEditCloseThatThrowsIsNotRetriedAsClearedAndTheLeftoverIsAdoptedThenTuesdayJudged()
            throws Exception {
        start("arr-edit-close-throws");
        missMonday();
        CriticalEventEngineFenceTest.SwitchScanner.ROWS.put("arr-edit-close-throws", List.of(
                arrivalFence(GF, V, "vehicle", arrivalRule("08:00", "10:00", "120"), "UTC", "2")));
        store.failNext("close", 1);
        out(MON_1000 + 5 * 60_000L);   // reloads version 2: the fence-changed close of Monday's episode throws
        reportOutside(MON_1000 + 5 * 60_000L + 10_000L, MON_1000 + 5 * 60_000L + 60_000L);
        assertEquals("a fence-changed close is not retried as CLEARED (the car never arrived)",
                Episode.Status.OPEN, missed().get(0).status);
        reportOutside(TUE_0800 - 60_000L, TUE_0800 + 60_000L);
        out(TUE_1000 - 30_000L);
        advanceTo(TUE_1000 + 1_000L);
        // the rule state still holds Monday's episode: the fence state adopts it and clears it at its next window
        // start (Tuesday 08:00), then Tuesday is judged on its own episode
        advanceTo(TUE_1000 + 20_000L);
        assertEquals(Episode.Status.CLEARED, missed().get(0).status);
        assertEquals(Long.valueOf(TUE_0800), missed().get(0).closedAtCarMs);
        assertEquals("Tuesday judged on its own episode", 2, missed().size());
        assertEquals(TUE_1000, missed().get(1).opened.openedAtCarMs);
        assertEquals(Episode.Status.OPEN, missed().get(1).status);
        assertTrue(missed().get(1).notified);
    }

    @Test
    public void aClearStillFailingAtTheNextDeadlineDoesNotLoseThatDay() throws Exception {
        start("arr-clear-failing-past-deadline");
        missMonday();
        store.failNext("close", 100_000);   // every clear from Tue 08:00 fails until 10:00:40
        for (long t = TUE_0800 + 1_000L; t < TUE_1000 - 2_000L; t += 5_000L) advanceTo(t);
        advanceTo(TUE_1000 - 100L);   // V1's backoff chain fires at 09:59:59.792: its next timer must be the deadline
        int before = store.calls.get("close");
        advanceTo(TUE_1000 + 1_000L);
        assertEquals("the deadline itself fires (the backoff doesn't displace it)", before + 1,
                store.calls.get("close").intValue());
        for (long t = TUE_1000 + 5_000L; t <= TUE_1000 + 40_000L; t += 5_000L) advanceTo(t);
        assertTrue("the deadline fires on time and retries every 15 s (not the 5 min backoff)",
                store.calls.get("close") - before >= 3);
        assertEquals(Episode.Status.OPEN, missed().get(0).status);
        store.failNext("close", 0);
        for (long t = TUE_1000 + 45_000L; t <= TUE_1000 + 60_000L; t += 5_000L) advanceTo(t);
        assertEquals(Episode.Status.CLEARED, missed().get(0).status);
        assertEquals("Tuesday judged once the clear went through", 2, missed().size());
        assertEquals(TUE_1000, missed().get(1).opened.openedAtCarMs);
        assertTrue("within 60 s of the deadline", missed().get(1).notified);
    }

    @Test
    public void aFenceEditCloseThatThrowsThenAnArrivalStillClearsTheLeftover() throws Exception {
        start("arr-edit-close-throws-arrives");
        missMonday();
        CriticalEventEngineFenceTest.SwitchScanner.ROWS.put("arr-edit-close-throws-arrives", List.of(
                arrivalFence(GF, V, "vehicle", arrivalRule("08:00", "10:00", "120"), "UTC", "2")));
        store.failNext("close", 1);
        out(MON_1000 + 5 * 60_000L);   // the fence-changed close throws
        out(MON_1000 + 5 * 60_000L + 15_000L);
        advanceTo(TUE_0800 + 1_000L);
        assertEquals("closed at its next window start", Episode.Status.CLEARED, missed().get(0).status);
        in(TUE_0800 + 30 * 60_000L);   // the car arrives on Tuesday
        in(TUE_0800 + 30 * 60_000L + 15_000L);
        advanceTo(TUE_1000 + 1_000L);
        assertEquals(1, missed().size());
        assertEquals("the leftover closes at its next window start, though the car arrived",
                Episode.Status.CLEARED, missed().get(0).status);
        assertEquals(Long.valueOf(TUE_0800), missed().get(0).closedAtCarMs);
    }

    private static Episode mondayMarker() {
        Map<String, Object> attrs = new LinkedHashMap<>();
        attrs.put("family", "geofence");
        attrs.put("eventId", "critical_event.geofence_missed_arrival");
        attrs.put("geofenceId", GF);
        attrs.put("fenceVersion", 1L);
        return new Episode(V, MISSED, "EP#" + MISSED + "#" + MON_1000, "EVT_GEOFENCE_MISSED_ARRIVAL", 1,
                CriticalEventEngine.ENGINE_VERSION, "arrival", null, true, MON_1000, MON_1000, MON_1000,
                MON_1000 + 7 * DAY, MON_1000, null, List.of(), List.of(), false, 0, Episode.TRIGGER_CLOUD, null, null,
                attrs);
    }

    /** A two-chunk late upload of Tuesday (outside at 07:00, inside on time at 09:00), delivered Wed 07:00. */
    private void lateTuesdayUpload() throws Exception {
        long wed0700 = MON_0700 + 2 * DAY;
        locAt(MON_0700 + DAY, wed0700, OUT_LAT, OUT_LNG);
        locAt(MON_0700 + DAY + 15_000L, wed0700 + 1_000L, OUT_LAT, OUT_LNG);
        advanceTo(wed0700 + 7 * 60_000L);   // the pending (day-old) deadline's retry, after the 5 min backoff
        locAt(MON_0900 + DAY, wed0700 + 7 * 60_000L, IN_LAT, IN_LNG);
        locAt(MON_0900 + DAY + 15_000L, wed0700 + 7 * 60_000L + 1_000L, IN_LAT, IN_LNG);
        advanceTo(wed0700 + 15 * 60_000L);
    }

    private boolean tuesdayJudged() {
        return missed().stream().anyMatch(e -> e.opened.openedAtCarMs == TUE_1000);
    }

    @Test
    public void aLateUploadAfterAColdStartFromAMarkerJudgesNothingEarlier() throws Exception {
        start("arr-late-upload-marker");
        store.seedOpen(mondayMarker());   // a state seeded from an open marker has no trackedSince
        lateTuesdayUpload();
        assertFalse("no Tuesday miss for a car that arrived on time", tuesdayJudged());
    }

    @Test
    public void aLateUploadAfterAFenceEditJudgesNothingEarlier() throws Exception {
        start("arr-late-upload-edit");
        missMonday();
        CriticalEventEngineFenceTest.SwitchScanner.ROWS.put("arr-late-upload-edit", List.of(
                arrivalFence(GF, V, "vehicle", arrivalRule("08:00", "10:00", "120"), "UTC", "2")));
        lateTuesdayUpload();   // the first record reloads version 2: a new state, tracked from the delivery
        assertFalse("no Tuesday miss for a car that arrived on time", tuesdayJudged());
    }

    @Test
    public void aLateDeliveredEntryClearsNoEarlierThanTheDeadline() throws Exception {
        start("arr-late-entry-clamp");
        missMonday();
        locAt(MON_0900 + 30 * 60_000L, MON_1000 + 5 * 60_000L, IN_LAT, IN_LNG);   // car 09:30, delivered 10:05
        locAt(MON_0900 + 30 * 60_000L + 15_000L, MON_1000 + 5 * 60_000L + 1_000L, IN_LAT, IN_LNG);
        assertEquals(Episode.Status.CLEARED, missed().get(0).status);
        assertEquals("never before the episode opened", Long.valueOf(MON_1000), missed().get(0).closedAtCarMs);
    }

    @Test
    public void aLateDeliveredEntryClearThatThrowsIsRetriedAtTheDeadline() throws Exception {
        start("arr-late-entry-clamp-throws");
        missMonday();
        store.failNext("close", 1);
        locAt(MON_0900 + 30 * 60_000L, MON_1000 + 5 * 60_000L, IN_LAT, IN_LNG);
        locAt(MON_0900 + 30 * 60_000L + 15_000L, MON_1000 + 5 * 60_000L + 1_000L, IN_LAT, IN_LNG);
        advanceTo(MON_1000 + 12 * 60_000L);   // the clear time is 5 min past: retried after the backoff
        assertEquals(Episode.Status.CLEARED, missed().get(0).status);
        assertEquals(Long.valueOf(MON_1000), missed().get(0).closedAtCarMs);
    }

    @Test
    public void anEntryAfterTheNextWindowStartDuringAnOpenOutageClearsAtThatStart() throws Exception {
        start("arr-open-outage-past-next-start");
        out(MON_0700);
        out(MON_0700 + 15_000L);
        store.failNext("open", 100_000);   // every open throws from Monday's deadline: it stays due all night
        for (long t = MON_1000 + 1_000L; t < TUE_0900; t += 15_000L) advanceTo(t);
        assertTrue(missed().isEmpty());
        in(TUE_0900);
        in(TUE_0900 + 15_000L);   // entered after Tuesday's window started, while Monday is still unjudged
        store.failNext("open", 0);
        advanceTo(TUE_0900 + 7 * 60_000L);   // past the freshness window: retried after the backoff
        assertEquals(1, missed().size());
        assertEquals(MON_1000, missed().get(0).opened.openedAtCarMs);
        assertFalse(missed().get(0).notified);
        assertEquals("cleared no later than its next window start", Long.valueOf(TUE_0800),
                missed().get(0).closedAtCarMs);
    }

    @Test
    public void aStoreOutagePastTheFreshnessWindowBacksOff() throws Exception {
        start("arr-outage-backoff");
        out(MON_0700);
        out(MON_0700 + 15_000L);
        store.failNext("open", 100_000);
        for (long t = MON_1000 + 1_000L; t <= MON_1000 + H; t += 5_000L) advanceTo(t);
        int calls = store.calls.get("open");
        // 15 s inside the 60 s freshness window (5 calls), then every 5 min plus a per-car offset under a minute
        assertTrue("store calls in the first hour: " + calls, calls >= 10 && calls <= 17);
        store.failNext("open", 0);
        for (long t = MON_1000 + H; t <= MON_1000 + H + 7 * 60_000L; t += 5_000L) advanceTo(t);
        assertEquals("opened once the store recovers", 1, missed().size());
        assertFalse(missed().get(0).notified);
    }

    @Test
    public void anOutageCostsOneFencesStoreCallsHoweverManyArrivalFencesTheCarHas() throws Exception {
        List<Map<String, AttributeValue>> fences = new ArrayList<>();
        for (int i = 0; i < 50; i++) {
            fences.add(arrivalFence("gf-many" + i, V, "vehicle", arrivalRule("08:00", "10:00", "120")));
        }
        start("arr-outage-50-fences", fences, CriticalEventEngineFenceTest.catalogRows(true, null));
        out(MON_0700);
        out(MON_0700 + 15_000L);
        store.failNext("open", 100_000);
        for (long t = MON_1000 + 1_000L; t <= MON_1000 + H; t += 5_000L) advanceTo(t);
        int calls = store.calls.get("open");
        assertTrue("store calls in the first hour, 50 fences: " + calls, calls <= 17);
        store.failNext("open", 0);
        for (long t = MON_1000 + H; t <= MON_1000 + H + 7 * 60_000L; t += 5_000L) advanceTo(t);
        int opened = 0;
        for (int i = 0; i < 50; i++) {
            opened += store.episodes(V, "critical_event.geofence_missed_arrival@gf-many" + i).size();
        }
        assertEquals("every fence judged once the store recovers", 50, opened);
    }

    /** Security g7 c3 S2: the clear path keeps the same bound (mutants C2/C4 of that review). */
    @Test
    public void aClearOutageCostsOneFencesStoreCallsHoweverManyArrivalFencesTheCarHas() throws Exception {
        List<Map<String, AttributeValue>> fences = new ArrayList<>();
        for (int i = 0; i < 50; i++) {
            fences.add(arrivalFence("gf-clr" + i, V, "vehicle", arrivalRule("08:00", "10:00", "120")));
        }
        start("arr-clear-outage-50-fences", fences, CriticalEventEngineFenceTest.catalogRows(true, null));
        out(MON_0700);
        out(MON_0700 + 15_000L);
        advanceTo(MON_1000 + 1_000L);
        int open = 0;
        for (int i = 0; i < 50; i++) {
            open += store.episodes(V, "critical_event.geofence_missed_arrival@gf-clr" + i).size();
        }
        assertEquals(50, open);
        int before = store.calls.getOrDefault("close", 0);
        store.failNext("close", 100_000);
        for (long t = TUE_0800; t <= TUE_0800 + H; t += 5_000L) advanceTo(t);
        int calls = store.calls.getOrDefault("close", 0) - before;
        assertTrue("close calls in the outage hour, 50 fences: " + calls, calls >= 1 && calls <= 17);
        store.failNext("close", 0);
        for (long t = TUE_0800 + H; t <= TUE_0800 + H + 7 * 60_000L; t += 5_000L) advanceTo(t);
        int cleared = 0;
        for (int i = 0; i < 50; i++) {
            for (InMemoryEpisodeStore.Stored s
                    : store.episodes(V, "critical_event.geofence_missed_arrival@gf-clr" + i)) {
                if (s.status == Episode.Status.CLEARED) cleared++;
            }
        }
        assertEquals("every missed arrival cleared once the store recovers", 50, cleared);
    }

    /** Security g7 c3 S2 (mutant C4): a late entry's clear that throws ends the fire too. */
    @Test
    public void aLateEntryClearOutageCostsOneFencesStoreCallsHoweverManyArrivalFencesTheCarHas() throws Exception {
        List<Map<String, AttributeValue>> fences = new ArrayList<>();
        for (int i = 0; i < 50; i++) {
            fences.add(arrivalFence("gf-late" + i, V, "vehicle", arrivalRule("08:00", "10:00", "120")));
        }
        start("arr-late-clear-outage-50-fences", fences, CriticalEventEngineFenceTest.catalogRows(true, null));
        out(MON_0700);
        out(MON_0700 + 15_000L);
        store.failNext("open", 100_000);   // every deadline stays unjudged past 10:00
        for (long t = MON_1000 + 1_000L; t < MON_1000 + 2 * 60_000L; t += 5_000L) advanceTo(t);
        in(MON_1000 + 2 * 60_000L);        // the car enters after the deadline, before any fence is judged
        in(MON_1000 + 2 * 60_000L + 15_000L);
        store.failNext("open", 0);
        int before = store.calls.getOrDefault("close", 0);
        store.failNext("close", 100_000);  // each late-entry clear throws
        for (long t = MON_1000 + 3 * 60_000L; t <= MON_1000 + 3 * 60_000L + H; t += 5_000L) advanceTo(t);
        int calls = store.calls.getOrDefault("close", 0) - before;
        assertTrue("close calls in the outage hour, 50 fences: " + calls, calls >= 1 && calls <= 17);
        store.failNext("close", 0);
        for (long t = MON_1000 + 3 * 60_000L + H; t <= MON_1000 + 4 * H; t += 5_000L) advanceTo(t);
        int cleared = 0;
        for (int i = 0; i < 50; i++) {
            for (InMemoryEpisodeStore.Stored s
                    : store.episodes(V, "critical_event.geofence_missed_arrival@gf-late" + i)) {
                if (s.status == Episode.Status.CLEARED) cleared++;
            }
        }
        assertEquals("every late entry cleared once the store recovers", 50, cleared);
    }

    @Test
    public void sequentialCarIdsRetryAcrossTheMinute() {
        long min = Long.MAX_VALUE, max = Long.MIN_VALUE;
        for (int i = 1; i <= 10; i++) {
            long o = CriticalEventEngine.retryOffsetMs(String.format("VIN-%06d", i));
            assertTrue(o >= 0 && o < 60_000L);
            min = Math.min(min, o);
            max = Math.max(max, o);
        }
        assertTrue("spread " + (max - min) + " ms", max - min > 20_000L);
    }

    @Test
    public void aLocationDeliveredLateStopsBeingJudgedSevenDaysAfterItsCarTime() throws Exception {
        start("arr-ttl-late-delivery");
        // readings at car time Mon 07:00 delivered two days late (a buffered upload): the location state's TTL
        // runs from the write (Wed 07:00), the explicit check from the car time (to next Mon 07:00)
        locAt(MON_0700, MON_0700 + 2 * DAY, OUT_LAT, OUT_LNG);
        locAt(MON_0700 + 15_000L, MON_0700 + 2 * DAY + 1_000L, OUT_LAT, OUT_LNG);
        advanceTo(MON_0700 + 2 * DAY + 7 * 60_000L);   // Tuesday's pending deadline retried (not judged)
        for (int d = 2; d <= 9; d++) advanceTo(MON_1000 + d * DAY + 1_000L);
        // tracked from the delivery (Wed 07:00): Wed-Sun judged; Tuesday (before the engine knew the car) not;
        // next Monday is over 7 days of car time
        List<Long> opened = new ArrayList<>();
        for (InMemoryEpisodeStore.Stored e : missed()) opened.add(e.opened.openedAtCarMs);
        assertEquals(List.of(MON_1000 + 2 * DAY, MON_1000 + 3 * DAY, MON_1000 + 4 * DAY, MON_1000 + 5 * DAY,
                MON_1000 + 6 * DAY), opened);
    }

    @Test
    public void aLateUploadInTwoChunksJudgesNothingFromBeforeTheEngineKnewTheCar() throws Exception {
        start("arr-late-upload-two-chunks");
        long wed0700 = MON_0700 + 2 * DAY;
        locAt(MON_0700 + DAY, wed0700, OUT_LAT, OUT_LNG);                  // chunk 1: Tue 07:00, outside
        locAt(MON_0700 + DAY + 15_000L, wed0700 + 1_000L, OUT_LAT, OUT_LNG);
        advanceTo(wed0700 + 7 * 60_000L);   // the pending (day-old) deadline's retry, after the 5 min backoff
        locAt(MON_0900 + DAY, wed0700 + 7 * 60_000L, IN_LAT, IN_LNG);      // chunk 2: Tue 09:00, inside (on time)
        locAt(MON_0900 + DAY + 15_000L, wed0700 + 7 * 60_000L + 1_000L, IN_LAT, IN_LNG);
        advanceTo(wed0700 + 15 * 60_000L);
        assertTrue("no Tuesday missed arrival for a car that arrived on time", missed().isEmpty());
    }

    @Test
    public void aCarSilentPastTheStateTtlIsNoLongerJudged() throws Exception {
        start("arr-silent-ttl");
        out(MON_0700);
        out(MON_0700 + 15_000L);
        for (int d = 0; d <= 9; d++) advanceTo(MON_1000 + d * DAY + 1_000L);
        // judged on days 0-6 (last location under 7 days old at the deadline), then dropped until it reports
        assertEquals(7, missed().size());
        out(MON_0700 + 12 * DAY);   // it reports again: judged again from the next window
        out(MON_0700 + 12 * DAY + 15_000L);
        advanceTo(MON_0700 + 12 * DAY + 7 * 60_000L);   // the retry of the day-11 deadline (skipped) has run
        advanceTo(MON_1000 + 12 * DAY + 1_000L);
        assertEquals(8, missed().size());
        long day12 = MON_1000 + 12 * DAY;
        assertTrue(missed().stream().anyMatch(e -> e.opened.openedAtCarMs == day12));
    }

    // ── F7.5: security g7 c3 S1 (rotating start) and S3 (guard re-registers by the next deadline) ──

    private static final String MISSED_PREFIX = "critical_event.geofence_missed_arrival@";

    private static List<Map<String, AttributeValue>> fourFences(String prefix) {
        List<Map<String, AttributeValue>> fences = new ArrayList<>();
        for (int i = 0; i < 4; i++) {
            fences.add(arrivalFence(prefix + i, V, "vehicle", arrivalRule("08:00", "10:00", "120")));
        }
        return fences;
    }

    /** S1: the first fence's open always throws; each fire starts after it, so the other 3 still open (notified). */
    @Test
    public void aFenceWhoseOpenAlwaysThrowsDoesNotStarveTheFencesAfterIt() throws Exception {
        start("arr-poison-first", fourFences("gf-p"), CriticalEventEngineFenceTest.catalogRows(true, null));
        out(MON_0700);
        out(MON_0700 + 15_000L);
        store.poisonOpen(MISSED_PREFIX + "gf-p0");
        // the deadline's fire and three 15 s retries (all inside the 60 s notify window)
        for (long t = MON_1000 + 1_000L; t <= MON_1000 + 46_000L; t += 15_000L) advanceTo(t);
        assertTrue("the poisoned fence never opens", store.episodes(V, MISSED_PREFIX + "gf-p0").isEmpty());
        for (int i = 1; i < 4; i++) {
            List<InMemoryEpisodeStore.Stored> eps = store.episodes(V, MISSED_PREFIX + "gf-p" + i);
            assertEquals("gf-p" + i + " judged despite gf-p0", 1, eps.size());
            assertTrue("gf-p" + i + " opened inside 60 s", eps.get(0).notified);
        }
        // still bounded: no more than one throwing call per fire
        assertTrue("open calls: " + store.calls.get("open"), store.calls.get("open") <= 4 + 3);
    }

    /** S1, the guard's path: a fence whose open always throws unchecked doesn't starve the others either. */
    @Test
    public void aFenceWhoseOpenAlwaysThrowsUncheckedDoesNotStarveTheFencesAfterIt() throws Exception {
        start("arr-poison-unchecked", fourFences("gf-u"), CriticalEventEngineFenceTest.catalogRows(true, null));
        out(MON_0700);
        out(MON_0700 + 15_000L);
        store.poisonOpenUnchecked(MISSED_PREFIX + "gf-u0");
        for (long t = MON_1000 + 1_000L; t <= MON_1000 + 15 * 60_000L; t += 5_000L) advanceTo(t);
        assertTrue(store.episodes(V, MISSED_PREFIX + "gf-u0").isEmpty());
        for (int i = 1; i < 4; i++) {
            assertEquals("gf-u" + i + " judged despite gf-u0", 1,
                    store.episodes(V, MISSED_PREFIX + "gf-u" + i).size());
        }
    }

    /**
     * S3: a one-off unchecked throw in the fire (the guard's path) re-registers no later than the car's next deadline,
     * so another fence's deadline a minute away is judged at that deadline, not after the 5 min backoff (nor 60 s).
     */
    @Test
    public void aOneOffUncheckedThrowRetriesNoLaterThanTheNextDeadline() throws Exception {
        List<Map<String, AttributeValue>> fences = new ArrayList<>();
        fences.add(arrivalFence("gf-s3a", V, "vehicle", arrivalRule("08:00", "10:00", "120")));
        fences.add(arrivalFence("gf-s3b", V, "vehicle", arrivalRule("08:01", "10:01", "120")));
        start("arr-guard-next-deadline", fences, CriticalEventEngineFenceTest.catalogRows(true, null));
        out(MON_0700);
        out(MON_0700 + 15_000L);
        store.failNextUnchecked("open", 1);
        advanceTo(MON_1000 + 1_000L);   // gf-s3a's open throws out of the fire: the onTimer guard re-registers
        assertTrue(store.episodes(V, MISSED_PREFIX + "gf-s3a").isEmpty());
        advanceTo(MON_1000 + 60_000L);  // gf-s3b's deadline, 10:01:00
        List<InMemoryEpisodeStore.Stored> b = store.episodes(V, MISSED_PREFIX + "gf-s3b");
        assertEquals("gf-s3b judged at its own deadline", 1, b.size());
        assertTrue(b.get(0).notified);
        assertEquals("the same fire judges gf-s3a's deadline, still due", 1,
                store.episodes(V, MISSED_PREFIX + "gf-s3a").size());
    }

    @Test
    public void theGuardsDeadlineIsNullWithoutTheFiresFencesAndNeverThrows() {
        assertNull(CriticalEventEngine.earliestDeadlineOrNull(null, MON_1000));
        assertNull(CriticalEventEngine.earliestDeadlineOrNull(List.of(), MON_1000));
        List<com.cms.telemetry.criticalevents.geofence.FenceRow> poisoned = new ArrayList<>();
        poisoned.add(null);   // earliestDeadlineMs dereferences it
        assertNull(CriticalEventEngine.earliestDeadlineOrNull(poisoned, MON_1000));
    }

    private KeyedOneInputStreamOperatorTestHarness<String, String, String> restoredV13(String id) throws Exception {
        java.io.File f = new java.io.File(ArrivalStateV13Scenario.FIXTURE);
        assertTrue("fixture missing: " + f.getAbsolutePath(), f.isFile());
        org.apache.flink.runtime.checkpoint.OperatorSubtaskState state =
                org.apache.flink.streaming.util.OperatorSnapshotUtil.readStateHandle(f.getPath());
        store = ArrivalStateV13Scenario.register(id);
        KeyedOneInputStreamOperatorTestHarness<String, String, String> r = ArrivalStateV13Scenario.harness(id, true);
        r.setup();
        r.initializeState(state);
        r.open();
        return r;
    }

    private static void advance(KeyedOneInputStreamOperatorTestHarness<String, String, String> r, long t)
            throws Exception {
        r.setStateTtlProcessingTime(t);
        r.setProcessingTime(t);
    }

    /** v13 bytes (before arrival-resume-after existed) restore into RocksDB; the restored timer judges all 4. */
    @Test
    public void v13ArrivalStateRestoresIntoRocksDbAndTheRestoredTimerJudgesEveryFence() throws Exception {
        h = restoredV13("arr-v13-restore");
        advance(h, ArrivalStateV13Scenario.MON_1000 + 1_000L);
        for (int i = 0; i < 4; i++) {
            List<InMemoryEpisodeStore.Stored> eps =
                    store.episodes(ArrivalStateV13Scenario.V, MISSED_PREFIX + "gf-p" + i);
            assertEquals("gf-p" + i + " opened from restored state", 1, eps.size());
            assertTrue(eps.get(0).notified);
            assertEquals(ArrivalStateV13Scenario.MON_1000, eps.get(0).opened.openedAtCarMs);
        }
    }

    /** v13 bytes restore with no resume fence: the first fire starts at the first, then rotates past the poison. */
    @Test
    public void v13ArrivalStateRestoresAndAPoisonedFirstFenceStarvesNoOther() throws Exception {
        h = restoredV13("arr-v13-restore-poison");
        store.poisonOpen(MISSED_PREFIX + "gf-p0");
        for (long t = ArrivalStateV13Scenario.MON_1000 + 1_000L; t <= ArrivalStateV13Scenario.MON_1000 + 46_000L;
                t += 15_000L) {
            advance(h, t);
        }
        assertTrue(store.episodes(ArrivalStateV13Scenario.V, MISSED_PREFIX + "gf-p0").isEmpty());
        for (int i = 1; i < 4; i++) {
            List<InMemoryEpisodeStore.Stored> eps =
                    store.episodes(ArrivalStateV13Scenario.V, MISSED_PREFIX + "gf-p" + i);
            assertEquals("gf-p" + i, 1, eps.size());
            assertTrue(eps.get(0).notified);
        }
        // a second snapshot carries the new state; it restores again
        org.apache.flink.runtime.checkpoint.OperatorSubtaskState second = h.snapshotWithLocalState(2L,
                ArrivalStateV13Scenario.MON_1000 + 46_000L, org.apache.flink.runtime.checkpoint.SavepointType.savepoint(
                        org.apache.flink.core.execution.SavepointFormatType.CANONICAL)).getJobManagerOwnedState();
        h.close();
        h = ArrivalStateV13Scenario.harness("arr-v13-restore-poison", true);
        h.setup();
        h.initializeState(second);
        h.open();
        org.apache.flink.runtime.state.KeyedStateBackend<String> kb = h.getOperator().getKeyedStateBackend();
        kb.setCurrentKey(ArrivalStateV13Scenario.V);
        // the engine's descriptor, copied literally from CriticalEventEngine.open (same name, type and TTL)
        org.apache.flink.api.common.state.ValueStateDescriptor<String> d =
                new org.apache.flink.api.common.state.ValueStateDescriptor<>("arrival-resume-after", Types.STRING);
        d.enableTimeToLive(org.apache.flink.api.common.state.StateTtlConfig
                .newBuilder(org.apache.flink.api.common.time.Time.milliseconds(604_800_000L))
                .setUpdateType(org.apache.flink.api.common.state.StateTtlConfig.UpdateType.OnCreateAndWrite)
                .setStateVisibility(org.apache.flink.api.common.state.StateTtlConfig.StateVisibility.NeverReturnExpired)
                .cleanupInRocksdbCompactFilter(1000)
                .cleanupFullSnapshot()
                .build());
        org.apache.flink.api.common.state.ValueState<String> resume = kb.getPartitionedState(
                org.apache.flink.runtime.state.VoidNamespace.INSTANCE,
                org.apache.flink.runtime.state.VoidNamespaceSerializer.INSTANCE, d);
        assertEquals("the fence that threw last", "gf-p0", resume.value());
    }
}
