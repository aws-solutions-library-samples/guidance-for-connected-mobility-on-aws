// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.runtime.checkpoint.OperatorSubtaskState;
import org.apache.flink.streaming.api.operators.KeyedProcessOperator;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;
import org.junit.Test;

import java.util.List;

import static org.junit.Assert.*;

/**
 * T3.1 gap tests (E4): promotion under any runnable form (Task 1), rehydration after a
 * conditional-false from the store (Task 2), and state surviving a snapshot (Task 3).
 * Task 4 (TTL cleanup strategy) is verified by the existing {@code stateTtl_expiresAfter7days}
 * in CriticalEventEngineLifecycleTest staying green after the engine change.
 */
public class CriticalEventEngineGapsTest {

    private static final long T = 15_000L;   // 15 s reading interval
    private static final String EVT_OVH = TestCatalog.EVT_TIRE_OVERHEAT;

    // ── Helpers ──────────────────────────────────────────────────────────────

    /**
     * Combined record: all 4 per-wheel temperatures + tire_temp_max (211) + all 4 pressures.
     * Sending this keeps BOTH per_wheel and car_wide forms runnable.
     */
    private static Records fullReading(String vehicleId, long ct,
                                       double tfl, double tmax, double psi) {
        return Records.sim(vehicleId, ct)
                .put("tire_temp_fl", tfl).put("tire_temp_fr", tfl)
                .put("tire_temp_rl", tfl).put("tire_temp_rr", tfl)
                .put("tire_temp_max", tmax)
                .put("tire_pressure_fl", psi).put("tire_pressure_fr", psi)
                .put("tire_pressure_rl", psi).put("tire_pressure_rr", psi);
    }

    /** Opens a stale tire-overheat episode via per_wheel FL term (tfl 150→165, psi 32→30.5). */
    private static void openStaleTireOverheat(EngineHarness h, String vehicleId) throws Exception {
        final long LAG = 70_000L; // > FRESHNESS_CUTOFF_MS=60000 → stale
        for (int i = 0; i < 4; i++) {
            long ct = i * T;
            h.feed(fullReading(vehicleId, ct, 150, 150, 32.0), ct + LAG);
        }
        for (int i = 4; i < 8; i++) {
            long ct = i * T;
            h.feed(fullReading(vehicleId, ct, 165, 165, 30.5), ct + LAG);
        }
        // Closing reading — fires per_wheel FL term (rise=15, last=165, psi_drop=1.5)
        h.feed(fullReading(vehicleId, 8 * T, 165, 165, 30.5), 8 * T + LAG);
    }

    // ── Task 1 ────────────────────────────────────────────────────────────────

    /**
     * Promotion under ANY runnable form (spec D12 contract, E4 T3.1 gap).
     *
     * <p>Setup: restart() wipes engine keyed state but keeps the store's open episode.
     * Post-restart: per_wheel temperatures stay FLAT (150 °F — no rise → no match),
     * while car_wide builds a fresh rise (150 → 165 °F) in two 60 s windows.
     * Both forms are runnable after 4 readings; per_wheel is selected (forms[0] preference).
     *
     * <p>Contract: the unnotified episode is promoted via the car_wide form match —
     * exactly one {@code store.promote} call and exactly one notified episode.
     *
     * <p>Mutation "promote only under the selected form" (per_wheel): per_wheel has rise=0 &lt; 10
     * → firstMatch returns null → promotion never attempted → test FAILS.
     * Mutation "promote only under the episode's own form" (also per_wheel): same failure.
     */
    @Test
    public void promotionUnderAnyRunnableForm_carWideMatchWhilePerWheelSelected() throws Exception {
        try (EngineHarness h = EngineHarness.start("gaps-t1", EngineHarness.stage1Rules())) {
            final String CAR = "gaps-t1";
            openStaleTireOverheat(h, CAR);

            List<InMemoryEpisodeStore.Stored> eps0 = h.store.episodes(CAR, EVT_OVH);
            assertEquals("stale match opens exactly 1 episode", 1, eps0.size());
            assertFalse("stale episode not yet notified", eps0.get(0).notified);
            assertEquals("episode form is per_wheel", "per_wheel", eps0.get(0).opened.form);

            // Restart: wipes engine keyed state; store's episode (open, not notified) survives.
            h.restart();

            // Post-restart: build two 60 s windows starting at base=240000.
            // Per_wheel temps: 150 °F in BOTH windows → rise=0 < 10 → no per_wheel match.
            // Car_wide 211: 150 (prev window) → 165 (last window) → rise=15 ≥ 10 → CAR_WIDE MATCH.
            // Pressures: 32 (prev) → 30.5 (last) → drop=1.5 ≥ 1 ✓
            long base = 240_000L; // aligned to 60 000 ms boundary
            long pt = 8 * T + 70_000L + 1; // monotonic: starts above last stale pt

            // Prev window [base, base+60000): per_wheel flat, car_wide prev
            for (int i = 0; i < 4; i++) {
                long ct = base + i * T;
                pt = Math.max(ct + 1, pt + 1);
                h.feed(fullReading(CAR, ct, 150, 150, 32.0), pt);
            }

            // Last window [base+60000, base+120000): per_wheel still flat, car_wide hot
            for (int i = 4; i < 8; i++) {
                long ct = base + i * T;
                pt = Math.max(ct + 1, pt + 1);
                h.feed(fullReading(CAR, ct, 150, 165, 30.5), pt);
            }

            // Closing reading: closes [base+60000, base+120000)
            long closingCt = base + 8 * T;
            pt = Math.max(closingCt + 1, pt + 1);
            h.feed(fullReading(CAR, closingCt, 150, 165, 30.5), pt);

            // Expected: car_wide matched fresh → exactly 1 promotion
            assertEquals("still exactly 1 episode after promotion", 1,
                    h.store.episodes(CAR, EVT_OVH).size());
            assertEquals("exactly 1 notification (via car_wide form)", 1,
                    h.store.notifiedCount(CAR, EVT_OVH));
            assertEquals("store.promote called exactly once", 1,
                    (int) h.store.calls.getOrDefault("promote", 0));
            assertEquals("episode form unchanged (per_wheel opened it)", "per_wheel",
                    h.store.episodes(CAR, EVT_OVH).get(0).opened.form);
        }
    }

    // ── Task 2 ────────────────────────────────────────────────────────────────

    /**
     * Rehydration after a conditional-false from the store (E4 T3.1 gap, C3 ghost fix).
     *
     * <p>An episode in the store is closed by an operator while the engine holds a ghost. The
     * leak continues with no clear signal (PSI stays low), so the engine keeps trying to promote
     * the ghost on each fresh match. The first promote returns false → rehydratedState cleared.
     * On the next record the engine reads openMarkers again (store returns nothing, ghost cleared
     * by C3 reset), and a subsequent fresh match opens a NEW, notified episode.
     *
     * <p>Mutation "no C3 ghost reset": ghost persists → new episode never opens → test FAILS.
     */
    @Test
    public void rehydrateAfterConditionalFailure_falsePromote() throws Exception {
        try (EngineHarness h = EngineHarness.start("gaps-t2", EngineHarness.stage1Rules())) {
            final String CAR = "gaps-t2";
            final String EVT = TestCatalog.EVT_FAST_LEAK;

            // Open stale tire-fast-leak episode (not notified)
            final long LAG = 70_000L;
            for (int i = 0; i < 4; i++) h.feed(EngineHarness.tires(CAR, i * T, 32, 32, 32, 32), i * T + LAG);
            for (int i = 4; i < 8; i++) h.feed(EngineHarness.tires(CAR, i * T, 25, 32, 32, 32), i * T + LAG);
            h.feed(EngineHarness.tires(CAR, 8 * T, 25, 32, 32, 32), 8 * T + LAG);

            assertEquals("stale open: 1 episode", 1, h.store.episodes(CAR, EVT).size());
            assertFalse("not notified (stale)", h.store.episodes(CAR, EVT).get(0).notified);

            // Operator closes the episode in the store (engine's ghost survives in Flink state)
            h.store.closeByOperator(CAR, EVT);
            assertEquals("store now shows episode CLEARED by operator", Episode.Status.CLEARED,
                    h.store.episodes(CAR, EVT).get(0).status);

            int markersBeforePromote = h.store.calls.getOrDefault("openMarkers", 0);

            // Leak continues at ~30→25 PSI (drop=5>=3 triggers promote, stays below 28 → no clear).
            // The completing reading fires promote → false → rehydratedState cleared.
            long base2 = 960_000L;
            for (int i = 0; i < 4; i++) h.feed(EngineHarness.tires(CAR, base2 + i * T, 30, 32, 32, 32), base2 + i * T + 1);
            for (int i = 4; i < 8; i++) h.feed(EngineHarness.tires(CAR, base2 + i * T, 25, 32, 32, 32), base2 + i * T + 1);
            h.feed(EngineHarness.tires(CAR, base2 + 8 * T, 25, 32, 32, 32), base2 + 8 * T + 1);

            // PSI stays well below 28 (no clear): 25 PSI continues
            long neutral1 = base2 + 9 * T;
            h.feed(EngineHarness.tires(CAR, neutral1, 25, 32, 32, 32), neutral1 + 1);

            int markersAfterRehydrate = h.store.calls.getOrDefault("openMarkers", 0);
            assertTrue("openMarkers called at least once more after false promote (rehydration)",
                    markersAfterRehydrate > markersBeforePromote);

            // After rehydration+C3 reset, hasOpenEpisode=false. A new fresh match opens a NEW episode.
            long base3 = 1_200_000L;
            for (int i = 0; i < 4; i++) h.feed(EngineHarness.tires(CAR, base3 + i * T, 30, 32, 32, 32), base3 + i * T + 1);
            for (int i = 4; i < 8; i++) h.feed(EngineHarness.tires(CAR, base3 + i * T, 25, 32, 32, 32), base3 + i * T + 1);
            h.feed(EngineHarness.tires(CAR, base3 + 8 * T, 25, 32, 32, 32), base3 + 8 * T + 1);

            List<InMemoryEpisodeStore.Stored> all = h.store.episodes(CAR, EVT);
            assertEquals("exactly 2 episodes: stale + new", 2, all.size());
            assertEquals("second episode is OPEN", Episode.Status.OPEN, all.get(1).status);
            assertTrue("second episode is notified (fresh match)", all.get(1).notified);
        }
    }

    // ── Task 3 ────────────────────────────────────────────────────────────────

    /**
     * State survives a Flink snapshot/restore (E4 T3.1 gap).
     *
     * <p>Open a stale tire-fast-leak episode (not notified); feed a partial fresh window
     * (2 readings — not enough to trigger a match); take a snapshot; restore in a new operator;
     * complete the 2-window fresh match; assert: exactly one notification (promote, not re-open),
     * and the episode clears correctly.
     *
     * <p>If serialization of RuleState fails (Kryo), the snapshot/restore throws and the test
     * fails rather than needing a fix here — see E4 notes on the heap-incremental-cleanup cause.
     */
    @Test
    public void stateSurvivesSnapshot_episodeNotRenotifiedAndClearsAfterRestore() throws Exception {
        final String id = "gaps-t3";
        final String CAR = id;
        final String EVT = TestCatalog.EVT_FAST_LEAK;

        EngineHarness h = EngineHarness.start(id, EngineHarness.stage1Rules());
        try {
            // 1. Open stale episode (not notified) using the same stale pattern.
            final long LAG = 70_000L;
            for (int i = 0; i < 4; i++) h.feed(EngineHarness.tires(CAR, i * T, 32, 32, 32, 32), i * T + LAG);
            for (int i = 4; i < 8; i++) h.feed(EngineHarness.tires(CAR, i * T, 25, 32, 32, 32), i * T + LAG);
            h.feed(EngineHarness.tires(CAR, 8 * T, 25, 32, 32, 32), 8 * T + LAG);

            assertEquals("stale open: 1 episode", 1, h.store.episodes(CAR, EVT).size());
            assertFalse("not yet notified", h.store.episodes(CAR, EVT).get(0).notified);

            // 2. Feed 2 fresh readings (prev-window [960000, 1020000)) — no match yet.
            long base = 960_000L;
            long pt = 8 * T + LAG + 1;
            for (int i = 0; i < 2; i++) {
                long ct = base + i * T;
                pt = Math.max(ct + 1, pt + 1);
                h.feed(EngineHarness.tires(CAR, ct, 32, 32, 32, 32), pt);
            }

            // 3. Snapshot with the partial window state in flight.
            OperatorSubtaskState snap = h.h.snapshot(1L, pt);
            long resumePt = pt;
            h.h.close();

            // 4. Restore in a new operator using the same store and rule source.
            CriticalEventEngine engine2 = new CriticalEventEngine(
                    FixedRuleSource.ref(id), InMemoryEpisodeStore.factory(id), v -> null);
            KeyedOneInputStreamOperatorTestHarness<String, String, String> h2 =
                    new KeyedOneInputStreamOperatorTestHarness<>(
                            new KeyedProcessOperator<>(engine2),
                            CriticalEventEngine.VEHICLE_ID, Types.STRING);
            h2.initializeState(snap);
            h2.open();
            h2.setStateTtlProcessingTime(resumePt);
            h2.setProcessingTime(resumePt);

            try {
                // 5. Complete the prev window (2 more readings → 4 total) + build last window + close.
                for (int i = 2; i < 4; i++) {
                    long ct = base + i * T;
                    resumePt = Math.max(ct + 1, resumePt + 1);
                    h2.setStateTtlProcessingTime(resumePt);
                    h2.setProcessingTime(resumePt);
                    h2.processElement(EngineHarness.tires(CAR, ct, 32, 32, 32, 32).json(), resumePt);
                }
                // Last window [1020000, 1080000): FL drops to 25 PSI
                for (int i = 4; i < 8; i++) {
                    long ct = base + i * T;
                    resumePt = Math.max(ct + 1, resumePt + 1);
                    h2.setStateTtlProcessingTime(resumePt);
                    h2.setProcessingTime(resumePt);
                    h2.processElement(EngineHarness.tires(CAR, ct, 25, 32, 32, 32).json(), resumePt);
                }
                // Closing reading: closes [1020000, 1080000) → FL term fires → promote
                long closingCt = base + 8 * T;
                resumePt = Math.max(closingCt + 1, resumePt + 1);
                h2.setStateTtlProcessingTime(resumePt);
                h2.setProcessingTime(resumePt);
                h2.processElement(EngineHarness.tires(CAR, closingCt, 25, 32, 32, 32).json(), resumePt);

                // 6. Assert: 1 episode, promoted (not re-opened), clears correctly.
                assertEquals("snapshot restore: 1 episode (not re-opened)", 1,
                        h.store.episodes(CAR, EVT).size());
                assertEquals("snapshot restore: exactly 1 notification after restore+complete",
                        1, h.store.notifiedCount(CAR, EVT));
                assertNotNull("notifiedAtMs set", h.store.episodes(CAR, EVT).get(0).notifiedAtMs);

                // 7. Clear: 2 min of PSI ≥ 28 (hold_ms=120000) → CLEARED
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

                assertEquals("episode CLEARED after hold", Episode.Status.CLEARED,
                        h.store.episodes(CAR, EVT).get(0).status);
            } finally {
                h2.close();
            }
        } finally {
            h.h.close();
        }
    }
}
