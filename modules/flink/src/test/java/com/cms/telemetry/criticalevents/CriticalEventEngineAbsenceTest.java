// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.streaming.api.operators.KeyedProcessOperator;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;
import org.junit.After;
import org.junit.Test;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;

import static org.junit.Assert.*;

/**
 * Stage 2b engine wiring of {@code absence} rules (spec D3, decision 141, T6.6b): processing-time timers armed by a
 * TRUE reading, re-armed by every in-order reading, fired after {@code absence_ms} of silence. Literal times.
 *
 * <p>Fixture row: {@code signal(257) >= 250} (coolant, °F), {@code absence_ms} 30000, clear {@code signal(257) < 220}
 * held 300 s, {@code max_open_ms} 12 h. Processing time runs {@link #LAG} behind car time.
 */
public class CriticalEventEngineAbsenceTest {

    private static final ObjectMapper MAPPER = new ObjectMapper();
    private static final String ABS = "critical_event.absence_fixture";
    private static final String COND = "critical_event.condition_fixture";
    private static final String V = "V-ABS";
    private static final long T0 = 1_700_000_000_000L;
    private static final long LAG = 500L;
    private static final long P0 = T0 + LAG;
    private static final long ABSENCE = 30_000L;

    private static int seq = 0;
    private final List<EngineHarness> open = new ArrayList<>();
    private final List<KeyedOneInputStreamOperatorTestHarness<String, String, String>> raw = new ArrayList<>();

    @After
    public void closeAll() throws Exception {
        for (EngineHarness e : open) e.close();
        for (KeyedOneInputStreamOperatorTestHarness<String, String, String> h : raw) h.close();
    }

    // ── fixture ───────────────────────────────────────────────────────────────

    private static ObjectNode row(String eventId, String ruleType, int version, boolean enabled) {
        return row(eventId, ruleType, version, enabled, ABSENCE);
    }

    private static ObjectNode row(String eventId, String ruleType, int version, boolean enabled, long absenceMs) {
        try {
            String json = "{\"event_id\":\"" + eventId + "\",\"kind\":\"event\",\"rule_version\":" + version + ","
                    + "\"alert_code\":\"EVT_ENGINE_OVERHEAT_FAST\",\"severity_hint\":\"P0\","
                    + "\"rule_type\":\"" + ruleType + "\","
                    + ("absence".equals(ruleType) ? "\"absence_ms\":" + absenceMs + "," : "")
                    + "\"enabled\":" + enabled + ","
                    + "\"condition\":\"signal(257) >= 250\","
                    + "\"clear\":{\"condition\":\"signal(257) < 220\",\"hold_ms\":300000,\"max_open_ms\":43200000},"
                    + "\"inputs\":[{\"signal_id\":257,\"unit\":\"°F\",\"max_interval_ms\":30000,"
                    + "\"valid_min\":-40,\"valid_max\":300}]}";
            return (ObjectNode) MAPPER.readTree(json);
        } catch (Exception e) {
            throw new IllegalStateException(e);
        }
    }

    static ObjectNode absenceRow() {
        return row(ABS, "absence", 1, true);
    }

    private EngineHarness start(JsonNode... rows) throws Exception {
        EngineHarness e = EngineHarness.start("abs-" + (seq++), EngineHarness.rules(List.of(rows)));
        open.add(e);
        return e;
    }

    private static Records coolant(long carTimeMs, double v) {
        return Records.sim(V, carTimeMs).put("coolant_temp", v);
    }

    private static List<InMemoryEpisodeStore.Stored> eps(EngineHarness e, String eventId) {
        return e.store.episodes(V, eventId);
    }

    // ── tests ─────────────────────────────────────────────────────────────────

    @Test
    public void trueReadingThenSilence30s_oneNotifiedEpisode_evidenceAndCompletingTime() throws Exception {
        EngineHarness e = start(absenceRow());
        e.feed(coolant(T0, 260), P0);
        assertEquals("one absence timer armed", 1, e.h.numProcessingTimeTimers());
        e.advanceTo(P0 + ABSENCE - 1);
        assertTrue("no episode before 30 s of silence", eps(e, ABS).isEmpty());
        e.advanceTo(P0 + ABSENCE);
        List<InMemoryEpisodeStore.Stored> got = eps(e, ABS);
        assertEquals(1, got.size());
        Episode ep = got.get(0).opened;
        assertTrue(ep.notified);
        assertTrue(got.get(0).notified);
        assertEquals(Episode.Status.OPEN, got.get(0).status);
        assertEquals("completing car time = lastTrueCarMs + absence_ms", T0 + 30_000L, ep.openedAtCarMs);
        assertEquals(Episode.TRIGGER_CLOUD, ep.trigger);
        assertEquals("EVT_ENGINE_OVERHEAT_FAST", ep.alertCode);
        assertFalse("evidence non-empty", ep.evidence.isEmpty());
        Episode.EvidenceReading r = ep.evidence.get(0);
        assertEquals(257, r.signalId);
        assertEquals("coolant_temp", r.field);
        assertEquals("the input's latest reading, with its car time", T0, r.carTimeMs);
        assertEquals(260.0, r.value, 0.0);
        assertEquals(0L, e.engine.staleMatches());
    }

    @Test
    public void readingAt29s_rearms_noEpisodeAt30s_oneAt59s() throws Exception {
        EngineHarness e = start(absenceRow());
        e.feed(coolant(T0, 260), P0);
        e.feed(coolant(T0 + 29_000L, 261), P0 + 29_000L);
        assertEquals("the 30 s timer was deleted; only the 59 s one is left", 1, e.h.numProcessingTimeTimers());
        e.advanceTo(P0 + 30_000L);
        assertTrue("no episode at 30 s", eps(e, ABS).isEmpty());
        e.advanceTo(P0 + 58_999L);
        assertTrue(eps(e, ABS).isEmpty());
        e.advanceTo(P0 + 59_000L);
        List<InMemoryEpisodeStore.Stored> got = eps(e, ABS);
        assertEquals(1, got.size());
        assertEquals(T0 + 29_000L + 30_000L, got.get(0).opened.openedAtCarMs);
    }

    @Test
    public void falseReading_disarms_noEpisode() throws Exception {
        EngineHarness e = start(absenceRow());
        e.feed(coolant(T0, 260), P0);
        e.feed(coolant(T0 + 10_000L, 200), P0 + 10_000L);
        assertEquals("timer deleted on disarm", 0, e.h.numProcessingTimeTimers());
        e.advanceTo(P0 + 120_000L);
        assertTrue(eps(e, ABS).isEmpty());
        assertEquals(0L, e.engine.staleMatches());
    }

    @Test
    public void fireWithWallClockPastFreshness_noEpisode_staleCounted() throws Exception {
        EngineHarness e = start(absenceRow());
        e.feed(coolant(T0, 260), P0);
        // The timer fires late: now - (T0 + 30 s) = 60 s + 1 ms > the 60 s cutoff
        e.advanceTo(T0 + ABSENCE + CriticalEventEngine.FRESHNESS_CUTOFF_MS + 1);
        assertTrue(eps(e, ABS).isEmpty());
        assertEquals(1L, e.engine.staleMatches());
        assertEquals("disarmed: nothing left to fire", 0, e.h.numProcessingTimeTimers());
    }

    @Test
    public void fireExactlyAtFreshnessBound_notifies() throws Exception {
        EngineHarness e = start(absenceRow());
        e.feed(coolant(T0, 260), P0);
        e.advanceTo(T0 + ABSENCE + CriticalEventEngine.FRESHNESS_CUTOFF_MS);
        assertEquals(1, eps(e, ABS).size());
        assertEquals(0L, e.engine.staleMatches());
    }

    @Test
    public void episodeAlreadyOpen_noSecond() throws Exception {
        EngineHarness e = start(absenceRow());
        e.feed(coolant(T0, 260), P0);
        e.advanceTo(P0 + ABSENCE);
        assertEquals(1, eps(e, ABS).size());
        assertEquals("the episode's expiry timer only", 1, e.h.numProcessingTimeTimers());
        // The car speaks again (still TRUE), then goes silent again
        e.feed(coolant(T0 + 40_000L, 262), P0 + 40_000L);
        assertEquals("no arming while the rule's own episode is open (C1)", 1, e.h.numProcessingTimeTimers());
        e.advanceTo(P0 + 40_000L + ABSENCE);
        e.advanceTo(P0 + 200_000L);
        assertEquals("one episode per (vehicle, event) while open", 1, eps(e, ABS).size());
        assertEquals(1, e.store.notifiedCount(V, ABS));
    }

    @Test
    public void conditionRowInSameSnapshot_unchanged() throws Exception {
        EngineHarness e = start(absenceRow(), row(COND, "condition", 1, true));
        // A condition form is runnable from its third reading (stage 1); the absence row arms on every TRUE one
        for (int i = 0; i < 3; i++) e.feed(coolant(T0 + i * 10_000L, 260), P0 + i * 10_000L);
        assertEquals("the condition row opens on the reading", 1, eps(e, COND).size());
        assertTrue(eps(e, COND).get(0).notified);
        assertEquals(T0 + 20_000L, eps(e, COND).get(0).opened.openedAtCarMs);
        assertTrue("the absence row does not", eps(e, ABS).isEmpty());
        e.advanceTo(P0 + 20_000L + ABSENCE - 1);
        assertTrue(eps(e, ABS).isEmpty());
        e.advanceTo(P0 + 20_000L + ABSENCE);
        assertEquals(1, eps(e, ABS).size());
        assertEquals(T0 + 20_000L + ABSENCE, eps(e, ABS).get(0).opened.openedAtCarMs);
        assertEquals(1, eps(e, COND).size());
    }

    @Test
    public void absenceRow_neverOpenedByAReading() throws Exception {
        EngineHarness e = start(absenceRow());
        for (int i = 0; i < 6; i++) {
            e.feed(coolant(T0 + i * 5_000L, 260 + i), P0 + i * 5_000L);
            assertTrue("reading " + i + " must not open the absence row", eps(e, ABS).isEmpty());
        }
        assertEquals(0, e.store.calls.getOrDefault("open", 0).intValue());
    }

    @Test
    public void ruleVersionChange_clearsTracker() throws Exception {
        EngineHarness e = start(absenceRow());
        e.feed(coolant(T0, 260), P0);
        e.setRules(EngineHarness.rules(List.of(row(ABS, "absence", 2, true))));
        // A FALSE v2 reading: the v1 tracker is dropped and its timer deleted on the record path
        e.feed(coolant(T0 + 5_000L, 200), P0 + 5_000L);
        assertEquals(0, e.h.numProcessingTimeTimers());
        e.advanceTo(P0 + ABSENCE);
        assertTrue("an armed v1 tracker doesn't fire under v2", eps(e, ABS).isEmpty());
        // Under v2 a TRUE reading arms afresh
        e.feed(coolant(T0 + 40_000L, 260), P0 + 40_000L);
        e.advanceTo(P0 + 40_000L + ABSENCE);
        assertEquals(1, eps(e, ABS).size());
        assertEquals(2, eps(e, ABS).get(0).opened.ruleVersion);
    }

    @Test
    public void disabledRule_trackerDroppedOnTimer_noEpisode() throws Exception {
        EngineHarness e = start(absenceRow());
        e.feed(coolant(T0, 260), P0);
        e.setRules(EngineHarness.rules(List.of(row(ABS, "absence", 1, false))));
        e.advanceTo(P0 + ABSENCE);
        assertTrue(eps(e, ABS).isEmpty());
        assertEquals("timer path dropped the tracker", 0, e.h.numProcessingTimeTimers());
        assertTrue(eps(e, ABS).isEmpty());
        // Re-enabled: the dropped tracker can't fire; nothing is armed until a TRUE reading
        e.setRules(EngineHarness.rules(List.of(absenceRow())));
        e.advanceTo(P0 + 200_000L);
        assertTrue(eps(e, ABS).isEmpty());
    }

    @Test
    public void disabledRule_trackerDroppedOnRecord_timerDeleted() throws Exception {
        EngineHarness e = start(absenceRow());
        e.feed(coolant(T0, 260), P0);
        assertEquals(1, e.h.numProcessingTimeTimers());
        e.setRules(EngineHarness.rules(List.of(row(ABS, "absence", 1, false))));
        e.feed(coolant(T0 + 10_000L, 260), P0 + 10_000L);
        assertEquals("record path deleted the timer", 0, e.h.numProcessingTimeTimers());
        e.advanceTo(P0 + 200_000L);
        assertTrue(eps(e, ABS).isEmpty());
    }

    @Test
    public void removedRule_trackerDroppedOnRecord_timerDeleted() throws Exception {
        EngineHarness e = start(absenceRow(), row(COND, "condition", 1, true));
        e.feed(coolant(T0, 200), P0); // FALSE for both: nothing armed, nothing opened
        // Arms the absence row; the condition row needs three readings to run, so it doesn't open
        e.feed(coolant(T0 + 10_000L, 260), P0 + 10_000L);
        assertEquals(1, e.h.numProcessingTimeTimers());
        e.setRules(EngineHarness.rules(List.of(row(COND, "condition", 1, true))));
        e.feed(coolant(T0 + 20_000L, 200), P0 + 20_000L);
        assertEquals("record path deleted the removed rule's timer", 0, e.h.numProcessingTimeTimers());
        e.advanceTo(P0 + 200_000L);
        assertTrue(eps(e, ABS).isEmpty());
        assertTrue(eps(e, COND).isEmpty());
    }

    // ── review cycle 1 (p373 fix A) ──────────────────────────────────────────

    /** Raw operator with a powertrain map and a known-place lookup (the EngineHarness has neither). */
    private KeyedOneInputStreamOperatorTestHarness<String, String, String> startRaw(
            String id, List<EventRule> rules, HashMap<String, String> powertrains, KnownPlaceLookup places)
            throws Exception {
        CriticalEventEngine engine = new CriticalEventEngine(FixedRuleSource.of(id, TestCatalog.catalog(), rules),
                InMemoryEpisodeStore.factory(id), (PowertrainLookup.Source) powertrains::get, places);
        KeyedOneInputStreamOperatorTestHarness<String, String, String> h =
                new KeyedOneInputStreamOperatorTestHarness<>(new KeyedProcessOperator<>(engine),
                        CriticalEventEngine.VEHICLE_ID, Types.STRING);
        h.open();
        raw.add(h);
        return h;
    }

    private static void feedRaw(KeyedOneInputStreamOperatorTestHarness<String, String, String> h, Records r,
                                long procMs) throws Exception {
        h.setStateTtlProcessingTime(procMs);
        h.setProcessingTime(procMs);
        h.processElement(r.json(), procMs);
    }

    private static void advanceRaw(KeyedOneInputStreamOperatorTestHarness<String, String, String> h, long procMs)
            throws Exception {
        h.setStateTtlProcessingTime(procMs);
        h.setProcessingTime(procMs);
    }

    @Test
    public void s1_evidenceLabelledAbsence_windowStartIsLastTrueReading() throws Exception {
        EngineHarness e = start(absenceRow());
        e.feed(coolant(T0, 260), P0);
        e.advanceTo(P0 + ABSENCE);
        Episode.EvidenceReading r = eps(e, ABS).get(0).opened.evidence.get(0);
        assertEquals("absence", r.window);
        assertEquals("the silence began at the last TRUE reading", T0, r.windowStartMs);
    }

    @Test
    public void c1_openConditionEpisode_600TrueReadings_timerCountBounded() throws Exception {
        EngineHarness e = start(absenceRow(), row(COND, "condition", 1, true));
        for (int i = 0; i < 3; i++) e.feed(coolant(T0 + i * 1_000L, 260), P0 + i * 1_000L);
        assertEquals("the condition episode is open", 1, eps(e, COND).size());
        for (int i = 3; i < 603; i++) e.feed(coolant(T0 + i * 1_000L, 260), P0 + i * 1_000L);
        assertEquals("condition expiry + one absence timer", 2, e.h.numProcessingTimeTimers());
        long last = P0 + 602_000L;
        // Past every predecessor's time and the live timer's: the absence fires once, at most one sweep is added
        e.advanceTo(last + ABSENCE);
        assertEquals(1, eps(e, ABS).size());
        assertEquals("condition expiry + absence expiry + one sweep", 3, e.h.numProcessingTimeTimers());
        e.advanceTo(last + 600_000L);
        assertEquals(3, e.h.numProcessingTimeTimers());
        // Both episodes expire within 12 h; the sweep fires within 24 h and is not re-registered
        e.advanceTo(last + 2L * CriticalEventEngine.EXPIRY_SWEEP_INTERVAL_MS);
        assertEquals(0, e.h.numProcessingTimeTimers());
    }

    @Test
    public void c1_firedAbsenceTimersWhileEpisodeOpen_shareOneSweepTime() throws Exception {
        EngineHarness e = start(absenceRow(), row(COND, "condition", 1, true));
        for (int i = 0; i < 3; i++) e.feed(coolant(T0 + i * 10_000L, 260), P0 + i * 10_000L);
        assertEquals(1, eps(e, COND).size());
        // The absence timer fires late (STALE): the condition episode is open, so a sweep is registered
        long p1 = P0 + 20_000L + ABSENCE + 120_000L;
        e.advanceTo(p1);
        assertEquals(1L, e.engine.staleMatches());
        assertEquals("condition expiry + sweep", 2, e.h.numProcessingTimeTimers());
        // Again, from another arming: the second fired timer registers the same sweep time
        e.feed(coolant(p1 - LAG, 260), p1);
        long p2 = p1 + ABSENCE + 120_000L;
        e.advanceTo(p2);
        assertEquals(2L, e.engine.staleMatches());
        assertEquals("still one sweep", 2, e.h.numProcessingTimeTimers());
    }

    @Test
    public void nextSweepTime_perCarFixedPhase_withinOneInterval() {
        long day = CriticalEventEngine.EXPIRY_SWEEP_INTERVAL_MS;
        long a = CriticalEventEngine.nextSweepTime(V, T0);
        assertTrue(a > T0 && a <= T0 + day);
        assertEquals(a, CriticalEventEngine.nextSweepTime(V, T0 + 1_234L));
        assertEquals(a, CriticalEventEngine.nextSweepTime(V, a - 1));
        assertEquals(a + day, CriticalEventEngine.nextSweepTime(V, a));
        assertTrue(CriticalEventEngine.isSweepTime(V, a));
        assertFalse(CriticalEventEngine.isSweepTime(V, a + 1));
    }

    @Test
    public void c1_previousTimerSharingAnExpiryTime_notDeleted() throws Exception {
        EngineHarness e = start(absenceRow(), row(COND, "condition", 1, true));
        for (int i = 0; i < 3; i++) e.feed(coolant(T0 + i * 10_000L, 260), P0 + i * 10_000L);
        long expiryTimer = eps(e, COND).get(0).opened.expiresAtMs + 1;
        e.feed(coolant(T0 + 25_000L, 200), P0 + 25_000L); // disarms the absence row; the condition stays open
        assertEquals("condition expiry only", 1, e.h.numProcessingTimeTimers());
        long x = expiryTimer - ABSENCE; // the absence timer armed here shares the expiry timer's time
        e.feed(coolant(x - LAG, 260), x);
        e.feed(coolant(x - LAG + 1_000L, 260), x + 1_000L); // re-arm: the shared timer must stay
        assertEquals(2, e.h.numProcessingTimeTimers());
        e.advanceTo(expiryTimer);
        assertEquals("the expiry timer fired", Episode.Status.EXPIRED, eps(e, COND).get(0).status);
    }

    @Test
    public void c1_previousTimerSharingTheSweepTime_notDeleted() throws Exception {
        long target = CriticalEventEngine.nextSweepTime(V, T0 + 10_800_000L);
        long base = target - 7_200_000L;
        EngineHarness e = start(absenceRow(), row(COND, "condition", 1, true));
        for (int i = 0; i < 3; i++) e.feed(coolant(base - LAG + i * 10_000L, 260), base + i * 10_000L);
        assertEquals(1, eps(e, COND).size());
        e.advanceTo(base + 20_000L + ABSENCE + 120_000L); // STALE fire with the episode open: sweep at target
        assertEquals("condition expiry + sweep", 2, e.h.numProcessingTimeTimers());
        long x = target - ABSENCE; // the absence timer armed here shares the sweep time
        e.feed(coolant(x - LAG, 260), x);
        e.feed(coolant(x - LAG + 1_000L, 260), x + 1_000L);
        assertEquals("expiry + sweep + absence", 3, e.h.numProcessingTimeTimers());
    }

    @Test
    public void c2_storeFailureOnFire_retried_oneNotifiedEpisode() throws Exception {
        EngineHarness e = start(absenceRow());
        e.feed(coolant(T0, 260), P0);
        e.store.failNext("open", 1);
        e.advanceTo(P0 + ABSENCE);
        assertTrue(eps(e, ABS).isEmpty());
        assertEquals(1L, e.engine.writeFailures());
        assertEquals("retry timer armed", 1, e.h.numProcessingTimeTimers());
        e.advanceTo(P0 + ABSENCE + CriticalEventEngine.ABSENCE_RETRY_INTERVAL_MS);
        List<InMemoryEpisodeStore.Stored> got = eps(e, ABS);
        assertEquals(1, got.size());
        assertTrue(got.get(0).notified);
        assertEquals(T0 + ABSENCE, got.get(0).opened.openedAtCarMs);
    }

    @Test
    public void c2_storeDownPastFreshness_retriesStop_stale() throws Exception {
        EngineHarness e = start(absenceRow());
        e.feed(coolant(T0, 260), P0);
        e.store.failNext("open", 1_000);
        for (long p = P0 + ABSENCE; p <= P0 + ABSENCE + 120_000L; p += CriticalEventEngine.ABSENCE_RETRY_INTERVAL_MS) {
            e.advanceTo(p);
        }
        assertTrue(eps(e, ABS).isEmpty());
        assertEquals(1L, e.engine.staleMatches());
        assertEquals("no retry left", 0, e.h.numProcessingTimeTimers());
    }

    @Test
    public void w1_stubRecordsOnly_doNotCountAsTalking_fires() throws Exception {
        EngineHarness e = start(absenceRow());
        e.feed(coolant(T0, 260), P0);
        for (int i = 1; i <= 40; i++) {
            e.feed(Records.sim(V, T0 + i * 1_000L).put("door_open", 1), P0 + i * 1_000L);
        }
        assertEquals(1, eps(e, ABS).size());
        assertTrue(eps(e, ABS).get(0).notified);
        assertEquals(T0 + ABSENCE, eps(e, ABS).get(0).opened.openedAtCarMs);
    }

    @Test
    public void w1_outOfOrderRecord_rearms() throws Exception {
        EngineHarness e = start(absenceRow());
        e.feed(coolant(T0, 260), P0);
        e.feed(coolant(T0 - 5_000L, 261), P0 + 20_000L); // older car time: the car is still talking
        assertEquals(1, e.h.numProcessingTimeTimers());
        e.advanceTo(P0 + ABSENCE);
        assertTrue("re-armed: no episode at the first timer's time", eps(e, ABS).isEmpty());
        e.advanceTo(P0 + 20_000L + ABSENCE);
        assertEquals(1, eps(e, ABS).size());
        assertEquals("armed at the car's newest car time", T0 + ABSENCE, eps(e, ABS).get(0).opened.openedAtCarMs);
    }

    @Test
    public void w1_rateLimitedRecord_rearms() throws Exception {
        EngineHarness e = start(absenceRow());
        e.feed(coolant(T0, 260), P0);
        e.feed(coolant(T0 + 500L, 261), P0 + 20_000L); // 500 ms after the newest: rate-limited
        assertEquals(1L, e.engine.rateLimited());
        e.advanceTo(P0 + ABSENCE);
        assertTrue("re-armed", eps(e, ABS).isEmpty());
        e.advanceTo(P0 + 20_000L + ABSENCE);
        assertEquals(1, eps(e, ABS).size());
        assertEquals(T0 + 500L + ABSENCE, eps(e, ABS).get(0).opened.openedAtCarMs);
    }

    @Test
    public void w2_termInputSilentPast3xMaxInterval_disarms() throws Exception {
        ObjectNode tires = row(COND, "condition", 1, true);
        tires.put("condition", "signal(196) < 10");
        ((ObjectNode) tires.get("clear")).put("condition", "signal(196) >= 10");
        tires.putArray("inputs").addObject().put("signal_id", 196).put("unit", "PSI")
                .put("max_interval_ms", 10_000).put("valid_min", 0).put("valid_max", 100);
        EngineHarness e = start(absenceRow(), tires);
        e.feed(coolant(T0, 260), P0);
        // Tire-only records keep the car talking; coolant (max_interval 30 s) stops reporting
        for (int i = 1; i <= 9; i++) {
            e.feed(Records.sim(V, T0 + i * 10_000L).put("tire_pressure_fl", 30), P0 + i * 10_000L);
        }
        assertEquals("coolant silent 90 s = 3 x 30 s: still armed", 1, e.h.numProcessingTimeTimers());
        e.feed(Records.sim(V, T0 + 100_000L).put("tire_pressure_fl", 30), P0 + 100_000L);
        assertEquals("silent 100 s > 90 s: disarmed", 0, e.h.numProcessingTimeTimers());
        e.advanceTo(P0 + 300_000L);
        assertTrue(eps(e, ABS).isEmpty());
    }

    @Test
    public void w2_oneReadingThenSilence_stillAlerts_noMinimumReadings() throws Exception {
        EngineHarness e = start(absenceRow());
        e.feed(coolant(T0, 260), P0);
        e.advanceTo(P0 + ABSENCE);
        assertEquals("one crash reading before silence alerts", 1, e.store.notifiedCount(V, ABS));
    }

    @Test
    public void w3_outsideKnownPlaces_absence120s_freshLocation_fires() throws Exception {
        ObjectNode r = row(ABS, "absence", 1, true, 120_000L);
        r.put("outside_known_places", true);
        String id = "abs-raw-" + (seq++);
        KnownPlaceLookup away = new KnownPlaceLookup("vehicles", "geofences", "fleet-locations", "us-west-2",
                vehicleId -> null, fleetId -> List.of(),
                vehicleId -> List.of(KnownPlaceLookup.Place.circle("home", 10.0, 10.0, 200.0)));
        InMemoryEpisodeStore store = InMemoryEpisodeStore.register(id);
        KeyedOneInputStreamOperatorTestHarness<String, String, String> h =
                startRaw(id, EngineHarness.rules(List.of(r)), new HashMap<>(), away);
        feedRaw(h, coolant(T0, 260).put("lat", 47.6).put("lng", -122.3), P0);
        advanceRaw(h, P0 + 120_000L - 1);
        assertTrue(store.episodes(V, ABS).isEmpty());
        advanceRaw(h, P0 + 120_000L);
        List<InMemoryEpisodeStore.Stored> got = store.episodes(V, ABS);
        assertEquals("the place verdict is about the last reading's car time", 1, got.size());
        assertTrue(got.get(0).notified);
        assertNotNull(got.get(0).opened.knownPlace);
        assertFalse(got.get(0).opened.knownPlace.inside);
    }

    @Test
    public void w4_lastReadingPastFutureTolerance_neverCompletes_stale() throws Exception {
        EngineHarness e = start(absenceRow());
        // Car time 10 s ahead of processing time (lag -9.5 s): past FUTURE_TOLERANCE_MS
        e.feed(coolant(P0 + 9_500L, 260), P0);
        e.advanceTo(P0 + ABSENCE);
        assertTrue(eps(e, ABS).isEmpty());
        assertEquals(1L, e.engine.staleMatches());
    }

    @Test
    public void w4_lastReadingAtFutureTolerance_completes() throws Exception {
        EngineHarness e = start(absenceRow());
        e.feed(coolant(P0 + CriticalEventEngine.FUTURE_TOLERANCE_MS, 260), P0);
        e.advanceTo(P0 + ABSENCE);
        assertEquals(1, e.store.notifiedCount(V, ABS));
    }

    @Test
    public void w5_powertrainGatedOut_trackerCleared_noEpisode() throws Exception {
        ObjectNode r = absenceRow();
        r.putArray("powertrains").add("ICE");
        String id = "abs-raw-" + (seq++);
        InMemoryEpisodeStore store = InMemoryEpisodeStore.register(id);
        HashMap<String, String> pt = new HashMap<>();
        KeyedOneInputStreamOperatorTestHarness<String, String, String> h =
                startRaw(id, EngineHarness.rules(List.of(r)), pt, null);
        feedRaw(h, coolant(T0, 260), P0); // powertrain unknown: the rule runs and arms
        assertEquals(1, h.numProcessingTimeTimers());
        pt.put(V, "EV");
        feedRaw(h, coolant(T0 + 10_000L, 260), P0 + 10_000L);
        assertEquals("gated out: tracker and timer dropped", 0, h.numProcessingTimeTimers());
        advanceRaw(h, P0 + 200_000L);
        assertEquals(0, h.numProcessingTimeTimers());
        assertTrue(store.episodes(V, ABS).isEmpty());
    }

    // ── review g6b cycle 2 (p373 fix B3) ─────────────────────────────────────

    @Test
    public void c2w1_powertrainKnownAndExcludedAfterArming_timerPath_noEpisode() throws Exception {
        ObjectNode r = absenceRow();
        r.putArray("powertrains").add("ICE");
        String id = "abs-raw-" + (seq++);
        InMemoryEpisodeStore store = InMemoryEpisodeStore.register(id);
        HashMap<String, String> pt = new HashMap<>();
        KeyedOneInputStreamOperatorTestHarness<String, String, String> h =
                startRaw(id, EngineHarness.rules(List.of(r)), pt, null);
        feedRaw(h, coolant(T0, 260), P0); // powertrain unknown: the rule runs and arms
        assertEquals(1, h.numProcessingTimeTimers());
        pt.put(V, "EV"); // known and excluded; the car goes silent before another full record
        advanceRaw(h, P0 + ABSENCE);
        assertTrue("gated out on the timer path: no episode", store.episodes(V, ABS).isEmpty());
        assertEquals("tracker dropped, no timer left", 0, h.numProcessingTimeTimers());
        advanceRaw(h, P0 + 200_000L);
        assertTrue(store.episodes(V, ABS).isEmpty());
    }

    @Test
    public void c2w1_rateLimitedRecord_gatedOut_clearsTracker() throws Exception {
        ObjectNode r = absenceRow();
        r.putArray("powertrains").add("ICE");
        String id = "abs-raw-" + (seq++);
        InMemoryEpisodeStore store = InMemoryEpisodeStore.register(id);
        HashMap<String, String> pt = new HashMap<>();
        KeyedOneInputStreamOperatorTestHarness<String, String, String> h =
                startRaw(id, EngineHarness.rules(List.of(r)), pt, null);
        feedRaw(h, coolant(T0, 260), P0);
        assertEquals(1, h.numProcessingTimeTimers());
        pt.put(V, "EV");
        feedRaw(h, coolant(T0 + 500L, 261), P0 + 10_000L); // rate-limited: rearmAbsence's gate clears
        assertEquals("rate-limited record dropped the gated tracker and its timer", 0, h.numProcessingTimeTimers());
        advanceRaw(h, P0 + 200_000L);
        assertTrue(store.episodes(V, ABS).isEmpty());
    }

    @Test
    public void c2w1_rateLimitedRecord_disabledRule_clearsTracker() throws Exception {
        EngineHarness e = start(absenceRow());
        e.feed(coolant(T0, 260), P0);
        assertEquals(1, e.h.numProcessingTimeTimers());
        e.setRules(EngineHarness.rules(List.of(row(ABS, "absence", 1, false))));
        e.feed(coolant(T0 + 500L, 261), P0 + 10_000L);
        assertEquals(1L, e.engine.rateLimited());
        assertEquals("rate-limited record dropped the disabled tracker", 0, e.h.numProcessingTimeTimers());
        e.advanceTo(P0 + 200_000L);
        assertTrue(eps(e, ABS).isEmpty());
    }

    @Test
    public void c2w1_rateLimitedRecord_versionChange_clearsTracker() throws Exception {
        EngineHarness e = start(absenceRow());
        e.feed(coolant(T0, 260), P0);
        assertEquals(1, e.h.numProcessingTimeTimers());
        e.setRules(EngineHarness.rules(List.of(row(ABS, "absence", 2, true))));
        e.feed(coolant(T0 + 500L, 261), P0 + 10_000L);
        assertEquals(1L, e.engine.rateLimited());
        assertEquals("rate-limited record dropped the v1 tracker", 0, e.h.numProcessingTimeTimers());
        e.advanceTo(P0 + 200_000L);
        assertTrue(eps(e, ABS).isEmpty());
    }

    @Test
    public void s3_twoAbsenceRowsSharingATimer_oneDisarms_otherStillFires() throws Exception {
        String abs2 = "critical_event.absence_fixture_2";
        ObjectNode second = row(abs2, "absence", 1, true);
        second.put("condition", "signal(257) >= 255");
        // ABS is processed first: on the second record it re-arms to the same time (no delete), then abs2 disarms
        EngineHarness e = start(absenceRow(), second);
        e.feed(coolant(T0, 260), P0); // both TRUE: one shared timer at P0 + ABSENCE
        assertEquals(1, e.h.numProcessingTimeTimers());
        e.feed(coolant(T0 + 1_000L, 252), P0); // same processing time: ABS TRUE (next == prev), abs2 FALSE
        assertEquals("abs2's disarm kept ABS's live timer", 1, e.h.numProcessingTimeTimers());
        e.advanceTo(P0 + ABSENCE);
        assertEquals(1, eps(e, ABS).size());
        assertEquals(T0 + 1_000L + ABSENCE, eps(e, ABS).get(0).opened.openedAtCarMs);
        assertTrue(eps(e, abs2).isEmpty());
    }
}
