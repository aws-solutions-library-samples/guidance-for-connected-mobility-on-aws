// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import org.junit.Test;

import java.util.List;

import static org.junit.Assert.*;

/**
 * Tests for the input-carrying check introduced to fix staging replay failures: stubs (records with no
 * reading for any rule input signal) must not count toward S5's rate limit or D3's in-order newest-car-time.
 */
public class CriticalEventEngineInputRecordsTest {

    // ── helpers ───────────────────────────────────────────────────────────────

    /**
     * Fast-leak sequence interleaved with stubs: for every reading at car time {@code ct}, one stub at {@code ct}
     * and one at {@code ct+200} are injected. Processing times are assigned to remain monotonically increasing.
     */
    private static void feedInterleavedFL(EngineHarness h, long carBase, double flPressure) throws Exception {
        // prev window: 4 readings at 15 s intervals, all 32 PSI
        for (int i = 0; i < 4; i++) {
            long ct = carBase + (long) i * 15_000;
            h.feed(Records.sim(h.id, ct), ct);           // stub @ ct
            h.feed(EngineHarness.tires(h.id, ct, 32, 32, 32, 32), ct);  // reading @ ct
            h.feed(Records.sim(h.id, ct + 200), ct + 200); // stub @ ct+200
        }
        // last window: 4 readings at 15 s intervals, FL = flPressure
        for (int i = 0; i < 4; i++) {
            long ct = carBase + 60_000 + (long) i * 15_000;
            h.feed(Records.sim(h.id, ct), ct);
            h.feed(EngineHarness.tires(h.id, ct, flPressure, 32, 32, 32), ct);
            h.feed(Records.sim(h.id, ct + 200), ct + 200);
        }
        // completing reading (closes last window, triggers evaluation)
        long ct = carBase + 120_000;
        h.feed(EngineHarness.tires(h.id, ct, flPressure, 32, 32, 32), ct);
    }

    // ── tests ─────────────────────────────────────────────────────────────────

    /**
     * T1: fast-leak sequence interleaved with stubs → exactly one notified episode and rateLimited() == 0
     * (same as the sequence without stubs).
     */
    @Test
    public void fl_interleaved_stubs_one_notified_zero_rate_limited() throws Exception {
        try (EngineHarness h = EngineHarness.start("ir-t1", EngineHarness.stage1Rules())) {
            feedInterleavedFL(h, 0, 25.0);
            assertEquals("exactly one notified episode",
                    1, h.store.notifiedCount(h.id, TestCatalog.EVT_FAST_LEAK));
            assertEquals("stubs must not count toward rate limit",
                    0, h.engine.rateLimited());
        }
    }

    /**
     * T2: two input-carrying records 500 ms apart → second is rate-limited (counter == 1), S5 still holds.
     */
    @Test
    public void two_input_records_500ms_apart_second_rate_limited() throws Exception {
        try (EngineHarness h = EngineHarness.start("ir-t2", EngineHarness.stage1Rules())) {
            // First real reading: newestBefore = null, not rate-limited
            h.feed(EngineHarness.tires(h.id, 0, 32, 32, 32, 32), 0);
            assertEquals("first reading must not be rate-limited", 0, h.engine.rateLimited());
            // Second real reading 500 ms later: 0 <= 500 < 1000 ms → rate-limited
            h.feed(EngineHarness.tires(h.id, 500, 32, 32, 32, 32), 500);
            assertEquals("second reading 500 ms later must be rate-limited", 1, h.engine.rateLimited());
        }
    }

    /**
     * T3: stub with car time one hour in the future, then fast-leak sequence → still exactly one notified
     * episode (the stub must not advance D3's newest-car-time and make real readings out-of-order).
     */
    @Test
    public void future_stub_does_not_make_real_readings_out_of_order() throws Exception {
        try (EngineHarness h = EngineHarness.start("ir-t3", EngineHarness.stage1Rules())) {
            // Stub with car time 1 hour in the future; processing time is minimal so freshness is irrelevant
            long futureCarTime = 3_600_000L; // 1 hour
            h.feed(Records.sim(h.id, futureCarTime), 1);
            // Real fast-leak sequence starting at carBase=0 must still produce a notified episode
            feedInterleavedFL(h, 0, 25.0);
            assertEquals("future stub must not make real readings out-of-order",
                    1, h.store.notifiedCount(h.id, TestCatalog.EVT_FAST_LEAK));
        }
    }

    /**
     * T4: after feeding only stubs, the store saw no {@code openMarkers} call — rehydration waits for a
     * real (input-carrying) reading.
     */
    @Test
    public void stubs_only_no_open_markers_call() throws Exception {
        try (EngineHarness h = EngineHarness.start("ir-t4", EngineHarness.stage1Rules())) {
            for (int i = 0; i < 5; i++) {
                h.feed(Records.sim(h.id, (long) i * 1_000), (long) i * 1_000);
            }
            int openMarkersCalls = h.store.calls.getOrDefault("openMarkers", 0);
            assertEquals("stubs alone must never call openMarkers (no rehydration)", 0, openMarkersCalls);
        }
    }
}
