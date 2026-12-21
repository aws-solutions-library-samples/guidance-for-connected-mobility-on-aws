// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import org.junit.Test;

import java.util.List;
import java.util.Map;

import static org.junit.Assert.*;

/**
 * Red-phase tests for CriticalEventEngine per-record behaviour (spec D3, D4, D5, S5, S6).
 * Every test fails with UnsupportedOperationException until T2.1 and T3.1 are implemented.
 *
 * <p>Fast-leak pattern: 4 readings per 60 s window (every 15 s), carBase aligns to
 * floor(t/60000) window boundaries. Completing reading at carBase+120000 closes window
 * [carBase+60000, carBase+120000) and triggers evaluation.
 */
public class CriticalEventEngineTest {

    // ── helpers ───────────────────────────────────────────────────────────────

    /** Prev window (all 32 PSI) + last window (FL = flPressure, others 32). carBase must be a multiple of 60000. */
    private static void feedTwoWindowsFL(EngineHarness h, long carBase, double flPressure, long lag)
            throws Exception {
        for (int i = 0; i < 4; i++) {
            long ct = carBase + (long) i * 15_000;
            h.feed(EngineHarness.tires(h.id, ct, 32, 32, 32, 32), ct + lag);
        }
        for (int i = 0; i < 4; i++) {
            long ct = carBase + 60_000 + (long) i * 15_000;
            h.feed(EngineHarness.tires(h.id, ct, flPressure, 32, 32, 32), ct + lag);
        }
    }

    /** Completing reading at carBase+120000 (closes the last window, triggering evaluation). */
    private static void feedCompleting(EngineHarness h, long carBase, long lag) throws Exception {
        long ct = carBase + 120_000;
        h.feed(EngineHarness.tires(h.id, ct, 25, 32, 32, 32), ct + lag);
    }

    /** Two windows of coolant_temp: prev avg 220 °F, last avg 230 °F, diff=10 ≥ 10 and avg ≥ 230. */
    private static void feedOverheatPattern(EngineHarness h, long carBase, long lag) throws Exception {
        for (int i = 0; i < 4; i++) {
            long ct = carBase + (long) i * 15_000;
            h.feed(Records.sim(h.id, ct).put("coolant_temp", 220), ct + lag);
        }
        for (int i = 0; i < 4; i++) {
            long ct = carBase + 60_000 + (long) i * 15_000;
            h.feed(Records.sim(h.id, ct).put("coolant_temp", 230), ct + lag);
        }
        h.feed(Records.sim(h.id, carBase + 120_000).put("coolant_temp", 230), carBase + 120_000 + lag);
    }

    // ── freshness boundaries ─────────────────────────────────────────────────

    @Test
    public void freshness_lag59999_notified() throws Exception {
        try (EngineHarness h = EngineHarness.start("eng-f1", EngineHarness.stage1Rules())) {
            feedTwoWindowsFL(h, 0, 25, 59_999);
            feedCompleting(h, 0, 59_999);
            List<InMemoryEpisodeStore.Stored> eps = h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK);
            assertEquals(1, eps.size());
            assertTrue("notified at lag 59999 ms", eps.get(0).notified);
        }
    }

    @Test
    public void freshness_lag60000_notified() throws Exception {
        try (EngineHarness h = EngineHarness.start("eng-f2", EngineHarness.stage1Rules())) {
            feedTwoWindowsFL(h, 0, 25, 60_000);
            feedCompleting(h, 0, 60_000);
            List<InMemoryEpisodeStore.Stored> eps = h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK);
            assertEquals(1, eps.size());
            assertTrue("notified at lag 60000 ms (boundary)", eps.get(0).notified);
        }
    }

    @Test
    public void freshness_lag60001_staleMatch() throws Exception {
        try (EngineHarness h = EngineHarness.start("eng-f3", EngineHarness.stage1Rules())) {
            feedTwoWindowsFL(h, 0, 25, 60_001);
            feedCompleting(h, 0, 60_001);
            List<InMemoryEpisodeStore.Stored> eps = h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK);
            assertEquals(1, eps.size());
            assertFalse("not notified at lag 60001 ms (past freshness cutoff)", eps.get(0).notified);
            assertEquals(1L, h.engine.staleMatches());
        }
    }

    // carTimeBase 120000 so completing at 240000; lag=-5000 → pt=235000 > 0 (car clock 5 s fast)
    @Test
    public void freshness_lagNeg5000_notified() throws Exception {
        try (EngineHarness h = EngineHarness.start("eng-f4", EngineHarness.stage1Rules())) {
            feedTwoWindowsFL(h, 120_000, 25, -5_000);
            feedCompleting(h, 120_000, -5_000);
            List<InMemoryEpisodeStore.Stored> eps = h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK);
            assertEquals(1, eps.size());
            assertTrue("notified when lag = -5000 ms (at future-tolerance boundary)", eps.get(0).notified);
        }
    }

    @Test
    public void freshness_lagNeg5001_notNotified() throws Exception {
        try (EngineHarness h = EngineHarness.start("eng-f5", EngineHarness.stage1Rules())) {
            feedTwoWindowsFL(h, 120_000, 25, -5_001);
            feedCompleting(h, 120_000, -5_001);
            List<InMemoryEpisodeStore.Stored> eps = h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK);
            assertEquals(1, eps.size());
            assertFalse("not notified at lag -5001 ms (past future tolerance)", eps.get(0).notified);
            assertEquals("staleMatches == 1 for lag -5001", 1L, h.engine.staleMatches());
        }
    }

    // ── out-of-order ─────────────────────────────────────────────────────────

    /**
     * Advance newest past the completing record's car time by sending a coolant-only record
     * (no signal 196) at a later car time before the completing record.
     * Processing time is non-decreasing; completing record is fresh (pt-carTime = -4999 ≥ -5000).
     */
    @Test
    public void outOfOrder_notNotified() throws Exception {
        try (EngineHarness h = EngineHarness.start("eng-oo1", EngineHarness.stage1Rules())) {
            feedTwoWindowsFL(h, 0, 25, 100); // last reading ct=105000, pt=105100
            // advance newest to 180000 without closing window [60000,120000) for signal 196
            h.feed(Records.sim(h.id, 180_000).put("coolant_temp", 100), 115_000);
            // completing: carTime=120000 < newest=180000 → inOrder=false; pt-carTime=-4999 → fresh
            h.feed(EngineHarness.tires(h.id, 120_000, 25, 32, 32, 32), 115_001);
            List<InMemoryEpisodeStore.Stored> eps = h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK);
            assertEquals(1, eps.size());
            assertFalse("out-of-order completing reading → notified=false", eps.get(0).notified);
        }
    }

    /** Control: same windows but completing arrives in order → notified. */
    @Test
    public void outOfOrder_inOrder_notified() throws Exception {
        try (EngineHarness h = EngineHarness.start("eng-oo2", EngineHarness.stage1Rules())) {
            feedTwoWindowsFL(h, 0, 25, 100);
            feedCompleting(h, 0, 100); // carTime=120000, newest=105000 → inOrder
            List<InMemoryEpisodeStore.Stored> eps = h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK);
            assertEquals(1, eps.size());
            assertTrue("in-order completing reading → notified=true", eps.get(0).notified);
        }
    }

    // ── stale burst then fresh repeat ────────────────────────────────────────

    @Test
    public void staleBurst_thenFreshRepeat_exactlyOneNotify() throws Exception {
        try (EngineHarness h = EngineHarness.start("eng-stale", EngineHarness.stage1Rules())) {
            // whole pattern at lag 10 min (600000 ms) → opens un-notified episode, store.open=1
            feedTwoWindowsFL(h, 0, 25, 600_000);
            feedCompleting(h, 0, 600_000); // pt=720000, now-carTime=600000>60000 → stale
            assertEquals("stale burst: 0 notified", 0,
                    h.store.notifiedCount(h.id, TestCatalog.EVT_FAST_LEAK));

            // stale continuation: re-matches while episode open and unnotified (lag=600000 → stale)
            double fl = 22;
            for (int w = 2; w <= 3; w++) {
                long base = (long) w * 60_000;
                for (int i = 0; i < 4; i++) {
                    long ct = base + (long) i * 15_000;
                    h.feed(EngineHarness.tires(h.id, ct, fl, 32, 32, 32), ct + 600_000);
                }
                fl -= 3;
            }
            h.feed(EngineHarness.tires(h.id, 4L * 60_000, fl, 32, 32, 32), 4L * 60_000 + 600_000);

            // fresh repeat: carBase=960000, lag=100, all pt > 840000; promotes existing episode
            feedTwoWindowsFL(h, 960_000, 25, 100);
            feedCompleting(h, 960_000, 100); // fresh inOrder → promotes existing episode
            assertEquals("after fresh repeat: exactly 1 notified episode", 1,
                    h.store.notifiedCount(h.id, TestCatalog.EVT_FAST_LEAK));

            // fresh continuation: re-matches while episode open and notified (lag=100 → fresh)
            fl = 22;
            for (int w = 2; w <= 3; w++) {
                long base = 960_000 + (long) w * 60_000;
                for (int i = 0; i < 4; i++) {
                    long ct = base + (long) i * 15_000;
                    h.feed(EngineHarness.tires(h.id, ct, fl, 32, 32, 32), ct + 100);
                }
                fl -= 3;
            }
            h.feed(EngineHarness.tires(h.id, 960_000 + 4L * 60_000, fl, 32, 32, 32),
                    960_000 + 4L * 60_000 + 100);

            assertEquals("one episode only", 1,
                    h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK).size());
            assertNotNull("notifiedAtMs set after promotion",
                    h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK).get(0).notifiedAtMs);
            // correct engine: open() called once; no re-open during stale or fresh continuation
            assertEquals("store.open called exactly once", 1,
                    (int) h.store.calls.getOrDefault("open", 0));
            // correct engine: promote() called exactly once (the fresh repeat)
            assertEquals("store.promote called exactly once", 1,
                    (int) h.store.calls.getOrDefault("promote", 0));
        }
    }

    // ── one notify per episode ────────────────────────────────────────────────

    @Test
    public void oneNotifyPerEpisode_dropContinuing() throws Exception {
        try (EngineHarness h = EngineHarness.start("eng-on", EngineHarness.stage1Rules())) {
            feedTwoWindowsFL(h, 0, 25, 100);
            feedCompleting(h, 0, 100); // notified=true, store.open=1
            assertEquals(1, h.store.notifiedCount(h.id, TestCatalog.EVT_FAST_LEAK));

            // descending drop ≥3 PSI/window (25→22→19→16→13→10→7) so each window close re-matches
            double fl = 22;
            for (int w = 2; w <= 7; w++) {
                long base = (long) w * 60_000;
                for (int i = 0; i < 4; i++) {
                    long ct = base + (long) i * 15_000;
                    h.feed(EngineHarness.tires(h.id, ct, fl, 32, 32, 32), ct + 100);
                }
                fl -= 3;
            }
            h.feed(EngineHarness.tires(h.id, 8L * 60_000, fl, 32, 32, 32), 8L * 60_000 + 100);
            assertEquals("notifiedCount stays 1 after drop continues 5 min", 1,
                    h.store.notifiedCount(h.id, TestCatalog.EVT_FAST_LEAK));
            assertEquals("one episode only", 1,
                    h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK).size());
            // correct engine: open() called once (initial match only), no re-open on re-matches
            assertEquals("store.open called exactly once", 1,
                    (int) h.store.calls.getOrDefault("open", 0));
            // correct engine: no promote() (episode was notified immediately at open)
            assertEquals("store.promote not called (already notified at open)", 0,
                    (int) h.store.calls.getOrDefault("promote", 0));
        }
    }

    // ── rate limit ────────────────────────────────────────────────────────────

    @Test
    public void rateLimit_999ms_dropped() throws Exception {
        try (EngineHarness h = EngineHarness.start("eng-rl1", EngineHarness.stage1Rules())) {
            h.feed(EngineHarness.tires(h.id, 0, 32, 32, 32, 32), 100);
            // carTime 999 ms after newest=0: 0 <= 999 < 1000 → rate-limited
            h.feed(EngineHarness.tires(h.id, 999, 32, 32, 32, 32), 1_099);
            assertEquals(1L, h.engine.rateLimited());
        }
    }

    @Test
    public void rateLimit_1000ms_kept() throws Exception {
        try (EngineHarness h = EngineHarness.start("eng-rl2", EngineHarness.stage1Rules())) {
            h.feed(EngineHarness.tires(h.id, 0, 32, 32, 32, 32), 100);
            // carTime 1000 ms after newest=0: 1000 >= 1000 → not rate-limited
            h.feed(EngineHarness.tires(h.id, 1_000, 32, 32, 32, 32), 1_100);
            assertEquals("not rate-limited at exactly 1000 ms gap", 0L, h.engine.rateLimited());
        }
    }

    // ── invalid readings and records ─────────────────────────────────────────

    @Test
    public void invalidReading_zeroPsiFL_mid_window_exactlyOneCountNoEpisode() throws Exception {
        try (EngineHarness h = EngineHarness.start("eng-inv1", EngineHarness.stage1Rules())) {
            // prev window: steady 32 PSI
            for (int i = 0; i < 4; i++) {
                long ct = (long) i * 15_000;
                h.feed(EngineHarness.tires(h.id, ct, 32, 32, 32, 32), ct + 100);
            }
            // last window: one 0 PSI FL mid-window (invalid_min=1), rest 32
            h.feed(EngineHarness.tires(h.id, 60_000, 0, 32, 32, 32), 60_100);  // 0 PSI → invalid
            for (int i = 1; i < 4; i++) {
                long ct = 60_000 + (long) i * 15_000;
                h.feed(EngineHarness.tires(h.id, ct, 32, 32, 32, 32), ct + 100);
            }
            // completing record closes [60000, 120000): 0 PSI filtered → avg stays near 32, no drop
            h.feed(EngineHarness.tires(h.id, 120_000, 32, 32, 32, 32), 120_100);
            assertEquals("exactly 1 invalid reading (0 PSI FL mid-window)", 1L, h.engine.invalidReadings());
            assertTrue("no episode (0 PSI filtered; last-window avg ≥ 28)",
                    h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK).isEmpty());
        }
    }

    @Test
    public void invalidReadings_twoZeroPsiInOneRecord_exactlyTwo() throws Exception {
        try (EngineHarness h = EngineHarness.start("eng-inv2", EngineHarness.stage1Rules())) {
            // one record with 0 PSI FL and 0 PSI FR → 2 invalid readings (once per signal ID)
            h.feed(EngineHarness.tires(h.id, 0, 0, 0, 32, 32), 100);
            assertEquals("exactly 2 invalid readings (0 PSI FL and 0 PSI FR)", 2L, h.engine.invalidReadings());
        }
    }

    @Test
    public void invalidRecord_noCarTime() throws Exception {
        try (EngineHarness h = EngineHarness.start("eng-noct", EngineHarness.stage1Rules())) {
            // JSON record without timestamp field
            String noTs = "{\"vehicleId\":\"" + h.id + "\",\"tire_pressure_fl\":32.0}";
            h.h.setProcessingTime(1_000);
            h.h.processElement(noTs, 1_000);
            assertEquals(1L, h.engine.invalidRecords());
        }
    }

    // ── fuel gate ────────────────────────────────────────────────────────────

    /** " Electric " trimmed+lowercased = "electric", a no-engine fuel type → requires_engine rule skipped. */
    @Test
    public void fuelGate_electric_trimmed_skipped() throws Exception {
        try (EngineHarness h = EngineHarness.start("eng-elec", EngineHarness.stage1Rules(),
                Map.of("eng-elec", " Electric "))) {
            feedOverheatPattern(h, 0, 100);
            assertTrue("no episode for ' Electric ' vehicle",
                    h.store.episodes(h.id, TestCatalog.EVT_OVERHEAT).isEmpty());
        }
    }

    /** Control: "gasoline" has an engine → requires_engine rule runs → episode opened. */
    @Test
    public void fuelGate_gasoline_runs() throws Exception {
        try (EngineHarness h = EngineHarness.start("eng-gas", EngineHarness.stage1Rules(),
                Map.of("eng-gas", "gasoline"))) {
            feedOverheatPattern(h, 0, 100);
            assertEquals("episode for gasoline vehicle", 1,
                    h.store.episodes(h.id, TestCatalog.EVT_OVERHEAT).size());
        }
    }

    /** Control: absent from map → fuelTypeOf returns null → unknown → runs every rule. */
    @Test
    public void fuelGate_unknown_runs() throws Exception {
        try (EngineHarness h = EngineHarness.start("eng-unk", EngineHarness.stage1Rules())) {
            feedOverheatPattern(h, 0, 100);
            assertEquals("episode for unknown fuel type", 1,
                    h.store.episodes(h.id, TestCatalog.EVT_OVERHEAT).size());
        }
    }

    /** "PHEV" (plug-in hybrid with an engine) is not electric → requires_engine rule runs. */
    @Test
    public void fuelGate_phev_runs() throws Exception {
        try (EngineHarness h = EngineHarness.start("eng-phev", EngineHarness.stage1Rules(),
                Map.of("eng-phev", "PHEV"))) {
            feedOverheatPattern(h, 0, 100);
            assertEquals("episode for PHEV (hybrid with engine)", 1,
                    h.store.episodes(h.id, TestCatalog.EVT_OVERHEAT).size());
        }
    }

    /** A FuelTypeLookup that throws is treated as unknown → the rule runs (fail toward alerting). */
    @Test
    public void fuelGate_throwingLookup_runsRule() throws Exception {
        CriticalEventEngine.FuelTypeLookup throwing = v -> { throw new RuntimeException("lookup failed"); };
        try (EngineHarness h = EngineHarness.startWith("eng-fuelthrow", EngineHarness.stage1Rules(), throwing)) {
            feedOverheatPattern(h, 0, 100);
            assertEquals("episode when fuel lookup throws (fail-open: rule runs)", 1,
                    h.store.episodes(h.id, TestCatalog.EVT_OVERHEAT).size());
        }
    }

    /**
     * "hev" (hybrid) runs: the user kept {@code requires_engine} over a fuel-type allowlist because an allowlist
     * would skip hybrids (decisions.md, prompt 93). "bev" and "ev" are skipped like "electric".
     */
    @Test
    public void fuelGate_hev_runs_bev_and_ev_skipped() throws Exception {
        try (EngineHarness h = EngineHarness.start("eng-hev", EngineHarness.stage1Rules(),
                Map.of("eng-hev", "hev"))) {
            feedOverheatPattern(h, 0, 100);
            assertEquals("episode for hev", 1, h.store.episodes(h.id, TestCatalog.EVT_OVERHEAT).size());
        }
        for (String fuel : new String[] {"bev", "ev"}) {
            try (EngineHarness h = EngineHarness.start("eng-" + fuel, EngineHarness.stage1Rules(),
                    Map.of("eng-" + fuel, fuel))) {
                feedOverheatPattern(h, 0, 100);
                assertTrue("no episode for " + fuel, h.store.episodes(h.id, TestCatalog.EVT_OVERHEAT).isEmpty());
            }
        }
    }

    // ── episode fields ────────────────────────────────────────────────────────

    @Test
    public void episodeFields() throws Exception {
        try (EngineHarness h = EngineHarness.start("eng-ep", EngineHarness.stage1Rules())) {
            feedTwoWindowsFL(h, 0, 25, 100); // completing at ct=120000, pt=120100
            feedCompleting(h, 0, 100);
            List<InMemoryEpisodeStore.Stored> eps = h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK);
            assertEquals(1, eps.size());
            Episode e = eps.get(0).opened;

            assertEquals("EVT_TIRE_FAST_LEAK", e.alertCode);
            assertEquals("default", e.form);
            assertEquals("FL", e.matchedLabel);
            assertEquals(120_000L, e.openedAtCarMs);
            // processing-time fields as literals (completing record pt = carBase+120000+lag = 120100)
            assertEquals("detectedAtMs is processing time at open", 120_100L, e.detectedAtMs);
            assertEquals("completingArrivalMs is processing time at open", 120_100L, e.completingArrivalMs);
            assertEquals("expiresAtMs = detectedAtMs + 86400000", 120_100L + 86_400_000L, e.expiresAtMs);
            assertEquals("critical-event-engine/1", e.engineVersion);
            assertEquals(1, e.ruleVersion);
            assertEquals("EP#critical_event.tire_fast_leak#120000", e.episodeKey);

            // windows: one WindowSummary for signal 196 (tire_pressure_fl)
            assertEquals("one WindowSummary", 1, e.windows.size());
            Episode.WindowSummary ws = e.windows.get(0);
            assertEquals("signal 196", 196, ws.signalId);
            assertEquals("period 60000 ms", 60_000L, ws.periodMs);
            assertEquals("prevStartMs 0", 0L, ws.prevStartMs);
            assertEquals("prevAvg 32.0 (four 32-PSI readings)", 32.0, ws.prevAvg, 0.001);
            assertEquals("lastStartMs 60000", 60_000L, ws.lastStartMs);
            assertEquals("lastAvg 25.0 (four 25-PSI readings)", 25.0, ws.lastAvg, 0.001);
            assertEquals("delta = lastAvg - prevAvg = -7.0", -7.0, ws.delta, 0.001);

            // evidence: signal 196 from both windows
            assertTrue("evidence has signal 196 from prev window",
                    e.evidence.stream().anyMatch(r -> r.signalId == 196 && "prev".equals(r.window)));
            assertTrue("evidence has signal 196 from last window",
                    e.evidence.stream().anyMatch(r -> r.signalId == 196 && "last".equals(r.window)));

            // no location field ever (spec S6)
            assertTrue("no location field in evidence", e.evidence.stream().noneMatch(r ->
                    r.field != null && (r.field.contains("lat") || r.field.contains("lon")
                            || r.field.contains("location") || r.field.contains("coordinate"))));
        }
    }

    /**
     * Windowed rule evidence is exactly the two windows' readings of the matched term's signal: no "hold" entries
     * (issue 2026-12-13-ce-hold-rule-empty-evidence), sorted by car time, evidenceCount = 8.
     */
    @Test
    public void windowedRuleEvidence_unchangedByHoldEvidence() throws Exception {
        try (EngineHarness h = EngineHarness.start("eng-ep-win", EngineHarness.stage1Rules())) {
            feedTwoWindowsFL(h, 0, 25, 100);
            feedCompleting(h, 0, 100);
            Episode e = h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK).get(0).opened;
            assertEquals(8, e.evidence.size());
            assertEquals(8, e.evidenceCount);
            assertFalse(e.evidenceTruncated);
            long prevCt = Long.MIN_VALUE;
            int prev = 0, last = 0;
            for (Episode.EvidenceReading r : e.evidence) {
                assertEquals(196, r.signalId);
                assertTrue("window " + r.window, "prev".equals(r.window) || "last".equals(r.window));
                if ("prev".equals(r.window)) { prev++; assertEquals(0L, r.windowStartMs); }
                else { last++; assertEquals(60_000L, r.windowStartMs); }
                assertTrue("sorted by car time", r.carTimeMs >= prevCt);
                prevCt = r.carTimeMs;
            }
            assertEquals(4, prev);
            assertEquals(4, last);
        }
    }

    // ── dedupe: same car time ignored ────────────────────────────────────────

    /**
     * A re-delivered signal (same signalTime, different vehicleTime ≥ 1000 ms later → not rate-limited) must not
     * change the window average. Uses FW records so the signal's carTimeMs comes from signalTimes, not vehicleTime.
     * Without dedup: last-window avg=(32+32+32+25+20)/5=28.2, drop=3.8≥3 → match (test fails).
     * With dedup:  last-window avg=(32+32+32+25)/4=30.25, drop=1.75<3 → no episode.
     */
    @Test
    public void dedupe_redeliveredSameCarTime_windowAverageUnchanged() throws Exception {
        try (EngineHarness h = EngineHarness.start("eng-dup", EngineHarness.stage1Rules())) {
            // prev window [0,60000): 4 FW readings with per-signal signalTimes at 0,15000,30000,45000
            for (int i = 0; i < 4; i++) {
                long st = (long) i * 15_000;
                h.feed(Records.fw(h.id, st + 10)
                        .put("tire_pressure_fl", 32, st).put("tire_pressure_fr", 32, st)
                        .put("tire_pressure_rl", 32, st).put("tire_pressure_rr", 32, st), st + 10);
            }
            // last window [60000,120000): 3 readings at 32 PSI
            for (int i = 0; i < 3; i++) {
                long st = 60_000 + (long) i * 15_000;
                h.feed(Records.fw(h.id, st + 10)
                        .put("tire_pressure_fl", 32, st).put("tire_pressure_fr", 32, st)
                        .put("tire_pressure_rl", 32, st).put("tire_pressure_rr", 32, st), st + 10);
            }
            // FL=25, signalTime=105000 → first delivery
            h.feed(Records.fw(h.id, 105_010)
                    .put("tire_pressure_fl", 25, 105_000).put("tire_pressure_fr", 32, 105_000)
                    .put("tire_pressure_rl", 32, 105_000).put("tire_pressure_rr", 32, 105_000), 105_010);
            // Re-delivery: vehicleTime=106100 (1100ms > MIN_RECORD_INTERVAL_MS → not rate-limited),
            // but FL's signalTime=105000 equals lastSeenCarMs(196)=105000 → signal-level DEDUP
            h.feed(Records.fw(h.id, 106_100)
                    .put("tire_pressure_fl", 20, 105_000)   // signalTime = 105000 → deduped
                    .put("tire_pressure_fr", 32, 106_000)
                    .put("tire_pressure_rl", 32, 106_000).put("tire_pressure_rr", 32, 106_000), 106_100);
            // Completing: signalTime=120000 closes [60000,120000)
            h.feed(Records.fw(h.id, 120_010)
                    .put("tire_pressure_fl", 25, 120_000).put("tire_pressure_fr", 32, 120_000)
                    .put("tire_pressure_rl", 32, 120_000).put("tire_pressure_rr", 32, 120_000), 120_010);
            assertTrue("dedupe: no episode after duplicate signal-carTime reading ignored",
                    h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK).isEmpty());
        }
    }

    // ── evidence cap ──────────────────────────────────────────────────────────

    /** Evidence is truncated to EVIDENCE_MAX_READINGS when a matched window has more readings. */
    @Test
    public void evidenceCap_truncatedAt100Readings() throws Exception {
        try (EngineHarness h = EngineHarness.start("eng-evicap", EngineHarness.stage1Rules())) {
            // prev window [0,60000): 51 readings at 1 s intervals
            for (int i = 0; i < 51; i++) {
                h.feed(EngineHarness.tires(h.id, (long) i * 1_000, 32, 32, 32, 32), (long) i * 1_000 + 100);
            }
            // last window [60000,120000): 51 readings at 1 s intervals, FL drops to 25
            for (int i = 0; i < 51; i++) {
                long ct = 60_000 + (long) i * 1_000;
                h.feed(EngineHarness.tires(h.id, ct, 25, 32, 32, 32), ct + 100);
            }
            // completing: closes [60000,120000) and triggers evaluation
            h.feed(EngineHarness.tires(h.id, 120_000, 25, 32, 32, 32), 120_100);
            List<InMemoryEpisodeStore.Stored> eps = h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK);
            assertEquals("one episode", 1, eps.size());
            Episode e = eps.get(0).opened;
            assertTrue("evidence truncated when > 100 readings", e.evidenceTruncated);
            assertEquals("evidence capped at 100", Episode.EVIDENCE_MAX_READINGS, e.evidence.size());
            assertTrue("evidenceCount > 100", e.evidenceCount > Episode.EVIDENCE_MAX_READINGS);
        }
    }

    // ── store failure then retry ──────────────────────────────────────────────

    @Test
    public void storeFailure_thenRetry() throws Exception {
        try (EngineHarness h = EngineHarness.start("eng-fail", EngineHarness.stage1Rules())) {
            h.store.failNext("open", 1);
            feedTwoWindowsFL(h, 0, 25, 100);
            feedCompleting(h, 0, 100); // first open → store throws → writeFailures++
            assertEquals(1L, h.engine.writeFailures());
            assertTrue("no episode after store failure",
                    h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK).isEmpty());

            // retry: second pattern in [120000,240000) with FL drop; rehydration then fresh match
            for (int i = 1; i < 4; i++) { // 3 readings at 135000, 150000, 165000 → prev window
                long ct = 120_000 + (long) i * 15_000;
                h.feed(EngineHarness.tires(h.id, ct, 32, 32, 32, 32), ct + 100);
            }
            for (int i = 0; i < 4; i++) { // 4 readings at 180000..225000 → last window, FL drops
                long ct = 180_000 + (long) i * 15_000;
                h.feed(EngineHarness.tires(h.id, ct, 25, 32, 32, 32), ct + 100);
            }
            h.feed(EngineHarness.tires(h.id, 240_000, 25, 32, 32, 32), 240_100);
            assertEquals("episode opens on retry", 1,
                    h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK).size());
        }
    }
}
