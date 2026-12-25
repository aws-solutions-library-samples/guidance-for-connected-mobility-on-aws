// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.node.ObjectNode;
import org.apache.flink.metrics.Counter;
import org.apache.flink.metrics.MetricGroup;
import org.apache.flink.metrics.groups.OperatorMetricGroup;
import org.apache.flink.metrics.SimpleCounter;

import org.junit.Test;

import java.lang.reflect.Proxy;
import java.util.ArrayList;
import java.util.List;

import static org.junit.Assert.*;

/**
 * Fix-group-3 tests for engine metrics (C2), evidence cap (W2), evidence field + kafka
 * timestamp (W6), and the 64 KB byte guard (S3).
 */
public class CriticalEventEngineFixG3MetricsTest {

    // ── C2: registerMetrics helper ────────────────────────────────────────────

    /**
     * Records addGroup/counter/gauge calls via a proxy; any other call is unexpected.
     */
    private static MetricGroup recordingGroup(List<String> calls, SimpleCounter made) {
        return (MetricGroup) Proxy.newProxyInstance(
                MetricGroup.class.getClassLoader(),
                new Class<?>[] {OperatorMetricGroup.class},
                (proxy, method, args) -> {
                    switch (method.getName()) {
                        case "addGroup":
                            calls.add("addGroup:" + args[0]);
                            return proxy;
                        case "counter":
                            calls.add("counter:" + args[0]);
                            return made;
                        case "gauge":
                            calls.add("gauge:" + args[0]);
                            return args[1]; // return the gauge back
                        default:
                            throw new AssertionError("unexpected MetricGroup call: " + method.getName());
                    }
                });
    }

    @Test
    public void registerMetrics_registersAllNamesUnderKinesisanalytics() {
        List<String> calls = new ArrayList<>();
        SimpleCounter made = new SimpleCounter();
        Counter[] counters = CriticalEventEngine.registerMetrics(recordingGroup(calls, made), () -> 3);
        assertEquals(7, counters.length);
        // All counters registered via addGroup("kinesisanalytics") first
        int addGroupIdx = calls.indexOf("addGroup:kinesisanalytics");
        assertTrue("addGroup:kinesisanalytics must be called", addGroupIdx >= 0);
        assertTrue(calls.contains("gauge:CriticalEventRulesLoaded"));
        assertTrue(calls.contains("counter:CriticalEventStaleMatches"));
        assertTrue(calls.contains("counter:CriticalEventRateLimited"));
        assertTrue(calls.contains("counter:CriticalEventInvalidReadings"));
        assertTrue(calls.contains("counter:CriticalEventInvalidRecords"));
        assertTrue(calls.contains("counter:CriticalEventFormSwitches"));
        assertTrue(calls.contains("counter:CriticalEventWriteFailures"));
        assertTrue(calls.contains("counter:EventRulesRefused"));
        // No counter registered before addGroup:kinesisanalytics (all must be under it)
        for (String call : calls) {
            if (call.startsWith("counter:") || call.startsWith("gauge:")) {
                assertTrue("counter/gauge before addGroup:kinesisanalytics",
                        calls.indexOf(call) > addGroupIdx);
            }
        }
    }

    @Test
    public void eventRulesRefused_countedOncePerSnapshotLoad() throws Exception {
        // A RuleSource that returns snap1 for the first call, then snap2 forever
        RuleSource.Snapshot snap1 = new RuleSource.Snapshot(List.of(), TestCatalog.catalog(), 2, 1_000L);
        RuleSource.Snapshot snap2 = new RuleSource.Snapshot(List.of(), TestCatalog.catalog(), 3, 2_000L);
        final int[] callCount = {0};
        RuleSource stepSource = new RuleSource() {
            private static final long serialVersionUID = 1L;
            @Override public void open() {}
            @Override public Snapshot current(long nowMs) {
                return (callCount[0]++ == 0) ? snap1 : snap2;
            }
        };

        InMemoryEpisodeStore store = InMemoryEpisodeStore.register("fixg3-refused-step");
        CriticalEventEngine engine = new CriticalEventEngine(stepSource,
                InMemoryEpisodeStore.factory("fixg3-refused-step"), v -> null);
        try (org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness<String, String, String> h =
                new org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness<>(
                        new org.apache.flink.streaming.api.operators.KeyedProcessOperator<>(engine),
                        CriticalEventEngine.VEHICLE_ID, org.apache.flink.api.common.typeinfo.Types.STRING)) {
            h.open();
            // Record 1 → snap1 (refusedCount=2, loadedAtMs=1000)
            h.processElement(Records.sim("V1", 0L).json(), 100L);
            // Record 2 → snap2 (refusedCount=3, loadedAtMs=2000)
            h.processElement(Records.sim("V1", 1_000L).json(), 1_100L);
            // Record 3 → snap2 again (same loadedAtMs=2000, should NOT count again)
            h.processElement(Records.sim("V1", 2_000L).json(), 2_100L);
        }
        // snap1 refused=2 (once), snap2 refused=3 (once) → total=5
        assertEquals("refused counted once per snapshot load: 2+3=5", 5L, engine.eventRulesRefused());
    }

    @Test
    public void rulesLoaded_gaugeReflectsSnapshotSize() throws Exception {
        try (EngineHarness h = EngineHarness.start("fixg3-gauge", EngineHarness.stage1Rules())) {
            h.feed(Records.sim("V1", 0L).put("tire_pressure_fl", 32.0), 100L);
            // stage1Rules returns 3 rules
            assertEquals(3, h.engine.rulesLoaded());
        }
    }

    // ── W2: evidence cap splits budget across signals ─────────────────────────

    /** Feed one record with all 8 tire-overheat signals (needed to make form runnable). */
    private static Records overheatRecord(String vehicleId, long carTimeMs,
                                          double tempFl, double pressFl) {
        // All 4 temps + all 4 pressures; FR/RL/RR use same values as FL for simplicity.
        return Records.sim(vehicleId, carTimeMs)
                .put("tire_temp_fl",     tempFl)
                .put("tire_temp_fr",     tempFl)
                .put("tire_temp_rl",     tempFl)
                .put("tire_temp_rr",     tempFl)
                .put("tire_pressure_fl", pressFl)
                .put("tire_pressure_fr", pressFl)
                .put("tire_pressure_rl", pressFl)
                .put("tire_pressure_rr", pressFl);
    }

    /**
     * Tire overheat FL: two windowed signals (196 press + 197 temp), 60 readings each per window
     * → 240 total. After fix: 100 kept (50 per signal from last window, newest first).
     * Both signals' last windows must be present and their newest car times must be kept.
     */
    @Test
    public void evidenceCap_splitsBudgetAcrossSignals_bothLastWindowsKept() throws Exception {
        try (EngineHarness h = EngineHarness.start("fixg3-w2", EngineHarness.stage1Rules())) {
            // Window 0 (0..59 s): temp=148, press=25
            for (int i = 0; i < 60; i++) {
                long ct = i * 1_000L;
                h.feed(overheatRecord("V-heat", ct, 148.0, 25.0), ct + 100);
            }
            // Window 1 (60..119 s): temp=160, press=23 (triggers FL: 160-148=12>=10, 160>=160, 25-23=2>=1)
            for (int i = 0; i < 60; i++) {
                long ct = 60_000L + i * 1_000L;
                h.feed(overheatRecord("V-heat", ct, 160.0, 23.0), ct + 100);
            }
            // Trigger: close window 1 at car time 120s
            h.feed(overheatRecord("V-heat", 120_000L, 160.0, 23.0), 120_100L);

            List<InMemoryEpisodeStore.Stored> eps = h.store.episodes("V-heat", TestCatalog.EVT_TIRE_OVERHEAT);
            assertFalse("tire overheat episode must open", eps.isEmpty());
            Episode e = eps.get(0).opened;

            assertEquals("100 readings kept", 100, e.evidence.size());
            assertTrue("evidence truncated flag set", e.evidenceTruncated);
            // Both windowed signals present in last window
            long lastCount196 = e.evidence.stream()
                    .filter(r -> r.signalId == TestCatalog.P_FL && "last".equals(r.window)).count();
            long lastCount197 = e.evidence.stream()
                    .filter(r -> r.signalId == TestCatalog.T_FL && "last".equals(r.window)).count();
            assertTrue("signal 196 last window readings kept", lastCount196 > 0);
            assertTrue("signal 197 last window readings kept", lastCount197 > 0);
            // Newest car time is from the last window (readings at 119s)
            long newestCarMs = e.evidence.stream().mapToLong(r -> r.carTimeMs).max().orElse(-1);
            assertEquals("newest kept car time is 119s (last window)", 119_000L, newestCarMs);
        }
    }

    // ── W6: evidence field and completingKafkaTimestampMs ────────────────────

    @Test
    public void evidenceField_usesRecordFieldNotPlaceholder() throws Exception {
        try (EngineHarness h = EngineHarness.start("fixg3-w6f", EngineHarness.stage1Rules())) {
            for (int i = 0; i < 60; i++) {
                long ct = i * 1_000L;
                h.feed(overheatRecord("V-w6", ct, 148.0, 25.0), ct + 100);
            }
            for (int i = 0; i < 60; i++) {
                long ct = 60_000L + i * 1_000L;
                h.feed(overheatRecord("V-w6", ct, 160.0, 23.0), ct + 100);
            }
            h.feed(overheatRecord("V-w6", 120_000L, 160.0, 23.0), 120_100L);

            Episode e = h.store.episodes("V-w6", TestCatalog.EVT_TIRE_OVERHEAT).get(0).opened;
            // No evidence reading should have a placeholder field
            for (Episode.EvidenceReading r : e.evidence) {
                assertFalse("field must not be a placeholder (got '" + r.field + "' for signalId=" + r.signalId + "')",
                        r.field.startsWith("signal_"));
            }
            // signal 197 reads from "tire_temp_fl", signal 196 from "tire_pressure_fl"
            assertTrue("tire_temp_fl field present for sig 197",
                    e.evidence.stream().anyMatch(r -> r.signalId == TestCatalog.T_FL && "tire_temp_fl".equals(r.field)));
            assertTrue("tire_pressure_fl field present for sig 196",
                    e.evidence.stream().anyMatch(r -> r.signalId == TestCatalog.P_FL && "tire_pressure_fl".equals(r.field)));
        }
    }

    @Test
    public void completingKafkaTimestampMs_equalsCtxTimestamp() throws Exception {
        try (EngineHarness h = EngineHarness.start("fixg3-w6k", EngineHarness.stage1Rules())) {
            for (int i = 0; i < 60; i++) {
                long ct = i * 1_000L;
                h.feed(overheatRecord("V-kt", ct, 148.0, 25.0), ct + 100);
            }
            for (int i = 0; i < 60; i++) {
                long ct = 60_000L + i * 1_000L;
                h.feed(overheatRecord("V-kt", ct, 160.0, 23.0), ct + 100);
            }
            // Trigger with known processing time 120_500L
            h.feed(overheatRecord("V-kt", 120_000L, 160.0, 23.0), 120_500L);

            Episode e = h.store.episodes("V-kt", TestCatalog.EVT_TIRE_OVERHEAT).get(0).opened;
            assertEquals("completingKafkaTimestampMs must equal ctx.timestamp() (the processingTimeMs fed)",
                    Long.valueOf(120_500L), e.completingKafkaTimestampMs);
        }
    }

    // ── S3: 64 KB byte guard uses real serialization ──────────────────────────

    // ── S3: 64 KB byte guard uses real serialization ──────────────────────────

    private static final String S3_TABLE = "cms-staging-critical-events";
    private static final DynamoEpisodeStore.Sleeper S3_NO_SLEEP = ms -> {};

    @Test
    public void capEvidence_dropsReadingsWithLongFieldUntilUnder64KB() throws Exception {
        DynamoEpisodeStoreTest.FakeDdb fake = new DynamoEpisodeStoreTest.FakeDdb();
        // Build readings with a 1000-char field name: 100 readings × ~1050 bytes each ≈ 105 KB > 64 KB
        String longField = "f".repeat(1000);
        List<Episode.EvidenceReading> ev = new ArrayList<>();
        for (int i = 0; i < 100; i++)
            ev.add(new Episode.EvidenceReading(196, longField, 1000L * i, 32.0, "last", 60_000L));
        Episode e = new Episode("V-s3", "critical_event.tire_fast_leak",
                Episode.episodeKey("critical_event.tire_fast_leak", 120_000L),
                "EVT_TIRE_FAST_LEAK", 1, "critical-event-engine/1", "per_wheel", "FL",
                false, null, 120_000L, System.currentTimeMillis(),
                System.currentTimeMillis() + 86_400_000L, System.currentTimeMillis(),
                null, ev, java.util.List.of(), false, 100);
        DynamoEpisodeStore store = new DynamoEpisodeStore(fake, S3_TABLE, S3_NO_SLEEP);
        store.open(e, 1L);

        // Extract the stored evidence JSON size from the DynamoDB item
        software.amazon.awssdk.services.dynamodb.model.Put epPut =
                fake.transactWrites.get(0).transactItems().get(0).put();
        // Count the evidence list items stored
        int stored = epPut.item().get("evidence").l().size();
        // With 100 readings each ~1050 bytes, the guard must drop some to stay under 64 KB
        assertTrue("byte guard must drop readings with long field names; stored=" + stored, stored < 100);
        // And evidenceTruncated must be set
        assertTrue("evidenceTruncated must be true", epPut.item().get("evidenceTruncated").bool());
    }

    /**
     * The gauge is set in open() from {@link RuleSource#peek}, before any record: a quiet fleet sends nothing to
     * refresh it, and a 0 would fire the rules-loaded alarm (prompt 97). Mutation: drop the open() init → fails.
     */
    @Test
    public void rulesLoaded_gaugeSetInOpenBeforeAnyRecord() throws Exception {
        try (EngineHarness h = EngineHarness.start("fixg3-gauge-open", EngineHarness.stage1Rules())) {
            assertEquals(3, h.engine.rulesLoaded());
        }
    }
}
