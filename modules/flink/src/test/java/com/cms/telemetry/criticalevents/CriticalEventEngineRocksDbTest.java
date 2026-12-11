// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.contrib.streaming.state.EmbeddedRocksDBStateBackend;
import org.apache.flink.runtime.checkpoint.OperatorSubtaskState;
import org.apache.flink.streaming.api.operators.KeyedProcessOperator;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;
import org.junit.Test;

import java.util.List;

import static org.junit.Assert.*;

/**
 * E5: Verifies that every class reachable from keyed state is Kryo-safe with the
 * EmbeddedRocksDBStateBackend (every read deserializes via Kryo; immutable JDK
 * collections throw UnsupportedOperationException on the first deserialize+add call).
 *
 * <p>These tests fail on the pre-fix code (List.copyOf / Map.copyOf in WindowState.Stats
 * and EpisodeStore.CoverageItem / FormCoverage) and pass after the fix.
 *
 * <p>Uses {@link EngineHarness#startWithRocksDb} (added by E5) for the first two tests;
 * the snapshot/restore test wires the backend manually (same pattern as GapsTest T3).
 */
public class CriticalEventEngineRocksDbTest {

    private static final long T = 15_000L; // reading interval (4 per 60-s window)

    // ── helpers ───────────────────────────────────────────────────────────────

    /** Feed two 60-s windows of 4 readings each: prev all 32 PSI, last FL = flPsi (others 32). */
    private static void feedTwoWindowsFL(EngineHarness h, long carBase, double flPsi) throws Exception {
        for (int i = 0; i < 4; i++) {
            long ct = carBase + i * T;
            h.feed(EngineHarness.tires(h.id, ct, 32, 32, 32, 32), ct + 1);
        }
        for (int i = 0; i < 4; i++) {
            long ct = carBase + 60_000 + i * T;
            h.feed(EngineHarness.tires(h.id, ct, flPsi, 32, 32, 32), ct + 1);
        }
    }

    private static void feedClosing(EngineHarness h, long carBase) throws Exception {
        long ct = carBase + 120_000;
        h.feed(EngineHarness.tires(h.id, ct, 25, 32, 32, 32), ct + 1);
    }

    /**
     * Feed a tire-overheat per_wheel FL pattern: prev window temp=150 & pressure=32,
     * last window temp=160 & pressure=31; closing reading in window 3 triggers evaluation.
     * Condition FL: last_avg(T_FL,60s) - prev_avg(T_FL,60s) >= 10 AND last_avg(T_FL,60s) >= 160
     *               AND prev_avg(P_FL,60s) - last_avg(P_FL,60s) >= 1.
     */
    private static void feedOverheatPerWheelFL(EngineHarness h, long carBase) throws Exception {
        // prev window [carBase, carBase+60000): temp_fl=150, pressure_fl=32
        for (int i = 0; i < 4; i++) {
            long ct = carBase + i * T;
            h.feed(Records.sim(h.id, ct)
                    .put("tire_temp_fl", 150).put("tire_temp_fr", 100)
                    .put("tire_temp_rl", 100).put("tire_temp_rr", 100)
                    .put("tire_pressure_fl", 32).put("tire_pressure_fr", 32)
                    .put("tire_pressure_rl", 32).put("tire_pressure_rr", 32), ct + 1);
        }
        // last window [carBase+60000, carBase+120000): temp_fl=160, pressure_fl=31
        for (int i = 0; i < 4; i++) {
            long ct = carBase + 60_000 + i * T;
            h.feed(Records.sim(h.id, ct)
                    .put("tire_temp_fl", 160).put("tire_temp_fr", 100)
                    .put("tire_temp_rl", 100).put("tire_temp_rr", 100)
                    .put("tire_pressure_fl", 31).put("tire_pressure_fr", 32)
                    .put("tire_pressure_rl", 32).put("tire_pressure_rr", 32), ct + 1);
        }
        // closing reading in window 3 (closes last window → triggers evaluation)
        long ct = carBase + 120_000;
        h.feed(Records.sim(h.id, ct)
                .put("tire_temp_fl", 160).put("tire_temp_fr", 100)
                .put("tire_temp_rl", 100).put("tire_temp_rr", 100)
                .put("tire_pressure_fl", 31).put("tire_pressure_fr", 32)
                .put("tire_pressure_rl", 32).put("tire_pressure_rr", 32), ct + 1);
    }

    // ── tests ─────────────────────────────────────────────────────────────────

    /**
     * RocksDB: fast-leak open, notify, then clear. Exercises Stats.readings deserialization
     * on the second window read (the most direct trigger of the pre-fix KryoException).
     */
    @Test
    public void rocksDb_fastLeak_openNotifyClear() throws Exception {
        try (EngineHarness h = EngineHarness.startWithRocksDb("rdb-fl1", EngineHarness.stage1Rules())) {
            // Open episode
            feedTwoWindowsFL(h, 0, 25);
            feedClosing(h, 0);

            List<InMemoryEpisodeStore.Stored> eps = h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK);
            assertEquals("1 episode opened", 1, eps.size());
            assertTrue("episode notified", eps.get(0).notified);
            assertEquals("episode OPEN", Episode.Status.OPEN, eps.get(0).status);

            // Clear: 2 min of PSI ≥ 28 (hold_ms = 120000)
            long clrBase = 150_000;
            h.feed(EngineHarness.tires(h.id, clrBase, 29, 29, 29, 29), clrBase + 1);
            h.feed(EngineHarness.tires(h.id, clrBase + 120_000, 29, 29, 29, 29), clrBase + 120_001);
            assertEquals("episode CLEARED", Episode.Status.CLEARED,
                    h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK).get(0).status);
        }
    }

    /**
     * RocksDB: tire-overheat per_wheel FL match after two windows have closed. The Stats objects
     * (holding readings) are serialized to RocksDB when the first window closes; the fix ensures
     * they can be deserialized when the second window close triggers evaluation.
     */
    @Test
    public void rocksDb_tireOverheat_perWheelMatchAfterWindowsClosed() throws Exception {
        try (EngineHarness h = EngineHarness.startWithRocksDb("rdb-to1", EngineHarness.stage1Rules())) {
            feedOverheatPerWheelFL(h, 0);

            List<InMemoryEpisodeStore.Stored> eps = h.store.episodes(h.id, TestCatalog.EVT_TIRE_OVERHEAT);
            assertEquals("1 tire-overheat episode (per_wheel form, FL)", 1, eps.size());
            assertTrue("notified", eps.get(0).notified);
            assertEquals("form is per_wheel", "per_wheel", eps.get(0).opened.form);
        }
    }

    /**
     * RocksDB: snapshot → restore in new RocksDB harness → no re-notification, clear still closes.
     * Tests that the serialized state round-trips correctly through RocksDB.
     */
    @Test
    public void rocksDb_snapshotRestore_noRenotifyAndClearCloses() throws Exception {
        final String id = "rdb-snap1";
        final String CAR = id;
        final String EVT = TestCatalog.EVT_FAST_LEAK;

        EngineHarness h = EngineHarness.startWithRocksDb(id, EngineHarness.stage1Rules());
        try {
            // Open a notified episode
            feedTwoWindowsFL(h, 0, 25);
            feedClosing(h, 0);
            assertTrue("notified before snapshot", h.store.episodes(CAR, EVT).get(0).notified);
            int notifiesBefore = h.store.notifiedCount(CAR, EVT);

            // Take snapshot with two partial readings in state
            long base = 960_000L;
            long pt = 120_002L;
            for (int i = 0; i < 2; i++) {
                long ct = base + i * T;
                pt = Math.max(ct + 1, pt + 1);
                h.feed(EngineHarness.tires(CAR, ct, 32, 32, 32, 32), pt);
            }
            OperatorSubtaskState snap = h.h.snapshot(1L, pt);
            long resumePt = pt;
            h.h.close();

            // Restore in a new RocksDB-backed harness
            CriticalEventEngine engine2 = new CriticalEventEngine(
                    FixedRuleSource.ref(id), InMemoryEpisodeStore.factory(id), v -> null);
            KeyedOneInputStreamOperatorTestHarness<String, String, String> h2 =
                    new KeyedOneInputStreamOperatorTestHarness<>(
                            new KeyedProcessOperator<>(engine2),
                            CriticalEventEngine.VEHICLE_ID, Types.STRING);
            h2.setStateBackend(new EmbeddedRocksDBStateBackend());
            h2.initializeState(snap);
            h2.open();
            h2.setStateTtlProcessingTime(resumePt);
            h2.setProcessingTime(resumePt);

            try {
                // Complete the prev window + build last + close (same as GapsTest pattern)
                for (int i = 2; i < 4; i++) {
                    long ct = base + i * T;
                    resumePt = Math.max(ct + 1, resumePt + 1);
                    h2.setStateTtlProcessingTime(resumePt);
                    h2.setProcessingTime(resumePt);
                    h2.processElement(EngineHarness.tires(CAR, ct, 32, 32, 32, 32).json(), resumePt);
                }
                for (int i = 4; i < 8; i++) {
                    long ct = base + i * T;
                    resumePt = Math.max(ct + 1, resumePt + 1);
                    h2.setStateTtlProcessingTime(resumePt);
                    h2.setProcessingTime(resumePt);
                    h2.processElement(EngineHarness.tires(CAR, ct, 25, 32, 32, 32).json(), resumePt);
                }
                long closingCt = base + 8 * T;
                resumePt = Math.max(closingCt + 1, resumePt + 1);
                h2.setStateTtlProcessingTime(resumePt);
                h2.setProcessingTime(resumePt);
                h2.processElement(EngineHarness.tires(CAR, closingCt, 25, 32, 32, 32).json(), resumePt);

                assertEquals("1 episode (not re-opened)", 1, h.store.episodes(CAR, EVT).size());
                assertEquals("no extra notify after restore", notifiesBefore,
                        h.store.notifiedCount(CAR, EVT));

                // Clear: hold for 120000 ms of car time
                long clrBase = closingCt + T;
                resumePt = Math.max(clrBase + 1, resumePt + 1);
                h2.setStateTtlProcessingTime(resumePt);
                h2.setProcessingTime(resumePt);
                h2.processElement(EngineHarness.tires(CAR, clrBase, 29, 29, 29, 29).json(), resumePt);
                long clrEnd = clrBase + 120_000L;
                resumePt = Math.max(clrEnd + 1, resumePt + 1);
                h2.setStateTtlProcessingTime(resumePt);
                h2.setProcessingTime(resumePt);
                h2.processElement(EngineHarness.tires(CAR, clrEnd, 29, 29, 29, 29).json(), resumePt);

                assertEquals("CLEARED after restore+hold", Episode.Status.CLEARED,
                        h.store.episodes(CAR, EVT).get(0).status);
            } finally {
                h2.close();
            }
        } finally {
            try { h.h.close(); } catch (Exception ignored) {}
        }
    }
}
