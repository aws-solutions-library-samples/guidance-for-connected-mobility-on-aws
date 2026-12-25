// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.node.ObjectNode;
import org.junit.Test;

import java.util.List;

import static org.junit.Assert.*;

/**
 * Red-phase lifecycle tests for CriticalEventEngine (spec D3, D5, S5, S6): clear, expiry,
 * restart/rehydration, rule-version reset, and state TTL. All tests fail with
 * UnsupportedOperationException until T2.1 and T3.1 are implemented.
 */
public class CriticalEventEngineLifecycleTest {

    // ── helpers ───────────────────────────────────────────────────────────────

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

    private static void feedCompleting(EngineHarness h, long carBase, long lag) throws Exception {
        h.feed(EngineHarness.tires(h.id, carBase + 120_000, 25, 32, 32, 32),
                carBase + 120_000 + lag);
    }

    /** Opens a tire-fast-leak episode and returns its detected processing time. */
    private static long openEpisode(EngineHarness h, long carBase, long lag) throws Exception {
        feedTwoWindowsFL(h, carBase, 25, lag);
        long completingPt = carBase + 120_000 + lag;
        h.feed(EngineHarness.tires(h.id, carBase + 120_000, 25, 32, 32, 32), completingPt);
        return completingPt; // detectedAtMs ≈ completingPt (engine uses processing time at open)
    }

    // ── clear: hold boundary ─────────────────────────────────────────────────

    /**
     * Hold starts on the first clear-true reading after the episode opens.
     * Episode opened at carTime=120000; first clear reading at ct=135000 (hold_start=135000);
     * 120000 ms later at ct=255000 → CLEARED.
     */
    @Test
    public void clear_at120000ms_closes() throws Exception {
        try (EngineHarness h = EngineHarness.start("lc-cl1", EngineHarness.stage1Rules())) {
            openEpisode(h, 0, 100);
            // hold starts at ct=135000 (first all-≥28 reading after opening at ct=120000 w/ FL=25)
            h.feed(EngineHarness.tires(h.id, 135_000, 29, 29, 29, 29), 135_100);
            // 120000 ms of car-time hold elapsed: ct=255000 → CLEARED
            h.feed(EngineHarness.tires(h.id, 255_000, 29, 29, 29, 29), 255_100);
            List<InMemoryEpisodeStore.Stored> eps = h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK);
            assertEquals(1, eps.size());
            assertEquals(Episode.Status.CLEARED, eps.get(0).status);
        }
    }

    /** At 119999 ms of hold the episode is still OPEN. */
    @Test
    public void clear_at119999ms_stillOpen() throws Exception {
        try (EngineHarness h = EngineHarness.start("lc-cl2", EngineHarness.stage1Rules())) {
            openEpisode(h, 0, 100);
            h.feed(EngineHarness.tires(h.id, 135_000, 29, 29, 29, 29), 135_100);
            // 119999 ms of hold: ct = 135000 + 119999 = 254999
            h.feed(EngineHarness.tires(h.id, 254_999, 29, 29, 29, 29), 255_099);
            List<InMemoryEpisodeStore.Stored> eps = h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK);
            assertEquals(1, eps.size());
            assertEquals("119999 ms hold → still OPEN", Episode.Status.OPEN, eps.get(0).status);
        }
    }

    /** A dip below 28 PSI resets the hold; 120000 ms after recovery → CLEARED. */
    @Test
    public void clear_dipBelow28_restartsHold() throws Exception {
        try (EngineHarness h = EngineHarness.start("lc-cl3", EngineHarness.stage1Rules())) {
            openEpisode(h, 0, 100);
            h.feed(EngineHarness.tires(h.id, 135_000, 29, 29, 29, 29), 135_100); // hold starts
            h.feed(EngineHarness.tires(h.id, 200_000, 29, 29, 29, 29), 200_100); // 65000 ms in
            h.feed(EngineHarness.tires(h.id, 215_000, 27, 29, 29, 29), 215_100); // dip → reset
            // episode still open (< 120000 ms before dip)
            assertEquals(Episode.Status.OPEN,
                    h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK).get(0).status);
            h.feed(EngineHarness.tires(h.id, 230_000, 29, 29, 29, 29), 230_100); // hold restarts
            h.feed(EngineHarness.tires(h.id, 350_000, 29, 29, 29, 29), 350_100); // 120000 ms → CLEARED
            assertEquals(Episode.Status.CLEARED,
                    h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK).get(0).status);
        }
    }

    // ── two episodes, one per closed event ───────────────────────────────────

    @Test
    public void secondEpisode_onlyAfterFirstClosed() throws Exception {
        try (EngineHarness h = EngineHarness.start("lc-2ep", EngineHarness.stage1Rules())) {
            openEpisode(h, 0, 100); // first episode at ct=120000
            // clear first episode: hold start 135000, cleared at 255000
            h.feed(EngineHarness.tires(h.id, 135_000, 29, 29, 29, 29), 135_100);
            h.feed(EngineHarness.tires(h.id, 255_000, 29, 29, 29, 29), 255_100);
            assertEquals(Episode.Status.CLEARED,
                    h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK).get(0).status);

            // second drop: carBase=360000 (window [360000,480000))
            openEpisode(h, 360_000, 100);
            List<InMemoryEpisodeStore.Stored> all = h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK);
            assertEquals("two separate episodes", 2, all.size());
            assertEquals("first CLEARED", Episode.Status.CLEARED, all.get(0).status);
            assertEquals("second OPEN", Episode.Status.OPEN, all.get(1).status);
            // exact store call counts: two opens (one per episode), no promotes (both fresh)
            assertEquals("store.open called exactly twice", 2,
                    (int) h.store.calls.getOrDefault("open", 0));
            assertEquals("no promote calls (both episodes fresh/notified at open)", 0,
                    (int) h.store.calls.getOrDefault("promote", 0));
        }
    }

    // ── expiry ────────────────────────────────────────────────────────────────

    @Test
    public void expiry_closesEpisode_newMatchOpensNew() throws Exception {
        try (EngineHarness h = EngineHarness.start("lc-exp", EngineHarness.stage1Rules())) {
            long detectedPt = openEpisode(h, 0, 100); // detectedAtMs ≈ 120100
            long expiresAt = detectedPt + 86_400_000L;

            // advance processing time 1 ms past expiresAtMs; any record triggers expiry check
            h.advanceTo(expiresAt + 1);
            h.feed(EngineHarness.tires(h.id, 300_000, 32, 32, 32, 32), expiresAt + 1);
            assertEquals("episode closed EXPIRED after processing time passes expiresAtMs",
                    Episode.Status.EXPIRED,
                    h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK).get(0).status);

            // new match: carBase = expiresAt so pt = expiresAt+100..expiresAt+120100 > expiresAt+1
            feedTwoWindowsFL(h, expiresAt, 25, 100);
            h.feed(EngineHarness.tires(h.id, expiresAt + 120_000, 25, 32, 32, 32),
                    expiresAt + 120_000 + 100);
            assertEquals("new episode opens after expiry", 2,
                    h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK).size());
            assertEquals("new episode OPEN", Episode.Status.OPEN,
                    h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK).get(1).status);
        }
    }

    // ── restart: case A (rehydration, no second notify) ──────────────────────

    @Test
    public void restart_caseA_rehydratesNoSecondNotify() throws Exception {
        try (EngineHarness h = EngineHarness.start("lc-rA", EngineHarness.stage1Rules())) {
            openEpisode(h, 0, 100); // notified=true
            int markersAfterFirst = h.store.calls.getOrDefault("openMarkers", 0);

            h.restart(); // new operator, same store; keyed state empty

            // repeat the drop pattern at later car times → triggers rehydration on first record
            feedTwoWindowsFL(h, 960_000, 25, 100);
            feedCompleting(h, 960_000, 100);

            int markersAfterRestart = h.store.calls.getOrDefault("openMarkers", 0);
            assertTrue("openMarkers called again after restart (rehydration)",
                    markersAfterRestart > markersAfterFirst);
            assertEquals("no second notify", 1,
                    h.store.notifiedCount(h.id, TestCatalog.EVT_FAST_LEAK));

            // clear closes the rehydrated episode
            h.feed(EngineHarness.tires(h.id, 960_000 + 120_000 + 15_000, 29, 29, 29, 29),
                    960_000 + 120_000 + 15_100);
            h.feed(EngineHarness.tires(h.id, 960_000 + 120_000 + 15_000 + 120_000, 29, 29, 29, 29),
                    960_000 + 120_000 + 15_000 + 120_100);
            assertEquals("CLEARED after hold", Episode.Status.CLEARED,
                    h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK).get(0).status);
        }
    }

    // ── restart: case B (expires after restart) ───────────────────────────────

    @Test
    public void restart_caseB_expiresAfterRestart() throws Exception {
        try (EngineHarness h = EngineHarness.start("lc-rB", EngineHarness.stage1Rules())) {
            long detectedPt = openEpisode(h, 0, 100); // notified=true
            long expiresAt = detectedPt + 86_400_000L;

            h.restart(); // new operator, same store

            // advance past expiresAtMs; next record rehydrates then closes EXPIRED
            h.advanceTo(expiresAt + 1);
            h.feed(EngineHarness.tires(h.id, 300_000, 32, 32, 32, 32), expiresAt + 1);
            assertEquals("episode EXPIRED after restart + processing-time advance",
                    Episode.Status.EXPIRED,
                    h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK).get(0).status);
        }
    }

    // ── expiry sweep timer (car stops sending) ────────────────────────────────

    @Test
    public void expirySweepTimer_noRecordsAdvanced() throws Exception {
        try (EngineHarness h = EngineHarness.start("lc-sw", EngineHarness.stage1Rules())) {
            long detectedPt = openEpisode(h, 0, 100); // detectedAtMs ≈ 120100
            long expiresAt = detectedPt + 86_400_000L;

            // S1: timer is registered at expiresAtMs+1; first sweep fires as soon as the episode expires
            h.advanceTo(expiresAt + 1);

            assertEquals("episode EXPIRED by sweep timer", Episode.Status.EXPIRED,
                    h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK).get(0).status);
        }
    }

    // ── rule version reset ────────────────────────────────────────────────────

    /**
     * Bump rule_version from 1 to 2 between the prev window and the last window.
     * State resets on the version change → no match from windows straddling the bump.
     * A complete 2-window pattern entirely after the bump → matches.
     */
    @Test
    public void ruleVersionReset_straddle_noMatch_thenMatch() throws Exception {
        // Build a rule list with rule_version=2 for the fast-leak row
        ObjectNode row2 = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        row2.put("rule_version", 2);
        List<EventRule> rules2 = EngineHarness.rules(java.util.List.of(
                row2,
                TestCatalog.row(TestCatalog.EVT_OVERHEAT),
                TestCatalog.row(TestCatalog.EVT_TIRE_OVERHEAT)));

        try (EngineHarness h = EngineHarness.start("lc-rv", EngineHarness.stage1Rules())) {
            // prev window (rule_version=1)
            for (int i = 0; i < 4; i++) {
                long ct = (long) i * 15_000;
                h.feed(EngineHarness.tires(h.id, ct, 32, 32, 32, 32), ct + 100);
            }
            // bump to rule_version=2 before the last window
            h.setRules(rules2);
            // last window (rule_version=2 seen by engine from next record onward)
            for (int i = 0; i < 4; i++) {
                long ct = 60_000 + (long) i * 15_000;
                h.feed(EngineHarness.tires(h.id, ct, 25, 32, 32, 32), ct + 100);
            }
            // completing reading: straddle → no match
            h.feed(EngineHarness.tires(h.id, 120_000, 25, 32, 32, 32), 120_100);
            assertTrue("no episode from straddling windows",
                    h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK).isEmpty());

            // fresh 2-window pattern entirely under rule_version=2 → matches
            for (int i = 0; i < 4; i++) {
                long ct = 240_000 + (long) i * 15_000;
                h.feed(EngineHarness.tires(h.id, ct, 32, 32, 32, 32), ct + 100);
            }
            for (int i = 0; i < 4; i++) {
                long ct = 300_000 + (long) i * 15_000;
                h.feed(EngineHarness.tires(h.id, ct, 25, 32, 32, 32), ct + 100);
            }
            h.feed(EngineHarness.tires(h.id, 360_000, 25, 32, 32, 32), 360_100);
            assertEquals("episode opens from complete v2 windows", 1,
                    h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK).size());
            assertEquals(2, h.store.episodes(h.id, TestCatalog.EVT_FAST_LEAK).get(0).opened.ruleVersion);
        }
    }

    // ── state TTL ─────────────────────────────────────────────────────────────

    /**
     * After STATE_TTL_MS (7 days) + 1 ms of processing time with no records, keyed state
     * expires. The next record triggers openMarkers again (call count grows by exactly 1).
     * TTL clock is driven by EngineHarness.advanceTo/feed (setStateTtlProcessingTime).
     */
    @Test
    public void stateTtl_expiresAfter7days() throws Exception {
        try (EngineHarness h = EngineHarness.start("lc-ttl", EngineHarness.stage1Rules())) {
            // first record establishes keyed state; triggers initial openMarkers
            h.feed(EngineHarness.tires(h.id, 10_000, 32, 32, 32, 32), 10_100);
            int openMarkers1 = h.store.calls.getOrDefault("openMarkers", 0);

            // advance 7 days + 1 ms: keyed state TTL expires (harness moves TTL clock)
            h.advanceTo(10_100L + 604_800_001L);

            // next record sees empty keyed state → openMarkers called exactly once more
            h.feed(EngineHarness.tires(h.id, 604_810_000L, 32, 32, 32, 32), 10_100L + 604_800_002L);
            int openMarkers2 = h.store.calls.getOrDefault("openMarkers", 0);
            assertEquals("openMarkers called exactly once more after state TTL",
                    openMarkers1 + 1, openMarkers2);
        }
    }
}
