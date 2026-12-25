// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import org.junit.Test;

import java.util.List;

import static org.junit.Assert.*;

/**
 * Fix-group-3 state-correctness tests: C3, W1(a/b/c), W3, W4, W5(a/b), S2.
 * Each test names the mutation that causes it to fail.
 */
public class CriticalEventEngineFixG3StateTest {

    private static final long T = 15_000L;
    private static final String EVT = TestCatalog.EVT_FAST_LEAK;
    private static final String EVT_OVH = TestCatalog.EVT_TIRE_OVERHEAT;

    // ── Helpers ──────────────────────────────────────────────────────────────

    /** Opens a notified fast-leak episode (fresh: PT offset=100ms). Returns last processing time. */
    private static long openFreshLeak(EngineHarness h) throws Exception {
        for (int i = 0; i < 4; i++) h.feed(EngineHarness.tires(h.id, i * T, 32, 32, 32, 32), i * T + 100);
        for (int i = 4; i < 8; i++) h.feed(EngineHarness.tires(h.id, i * T, 25, 32, 32, 32), i * T + 100);
        h.feed(EngineHarness.tires(h.id, 8 * T, 25, 32, 32, 32), 8 * T + 100);
        return 8 * T + 100;
    }

    /** Record with T_FL/FR/RL/RR + T_MAX + all 4 pressures — both forms runnable. */
    private static Records fullOvh(String car, long ct, double tfl, double tmax, double psi) {
        return Records.sim(car, ct)
                .put("tire_temp_fl", tfl).put("tire_temp_fr", tfl)
                .put("tire_temp_rl", tfl).put("tire_temp_rr", tfl)
                .put("tire_temp_max", tmax)
                .put("tire_pressure_fl", psi).put("tire_pressure_fr", psi)
                .put("tire_pressure_rl", psi).put("tire_pressure_rr", psi);
    }

    /** Record with only T_MAX + pressures — car_wide runnable but per_wheel T inputs silent. */
    private static Records cwOnly(String car, long ct, double tmax, double psi) {
        return Records.sim(car, ct)
                .put("tire_temp_max", tmax)
                .put("tire_pressure_fl", psi).put("tire_pressure_fr", psi)
                .put("tire_pressure_rl", psi).put("tire_pressure_rr", psi);
    }

    /** Record with only T_FL/FR/RL/RR + pressures — per_wheel runnable but T_MAX absent. */
    private static Records perWheelOnly(String car, long ct, double tfl, double psi) {
        return Records.sim(car, ct)
                .put("tire_temp_fl", tfl).put("tire_temp_fr", tfl)
                .put("tire_temp_rl", tfl).put("tire_temp_rr", tfl)
                .put("tire_pressure_fl", psi).put("tire_pressure_fr", psi)
                .put("tire_pressure_rl", psi).put("tire_pressure_rr", psi);
    }



    /**
     * If openMarkers throws, rehydratedState must remain null so the next record retries.
     * Mutation: move rehydratedState.update(true) before openMarkers → retry never happens
     * → open episode never enters state → clear never fires → test fails.
     */
    @Test
    public void rehydrationFailure_retriedOnNextRecord() throws Exception {
        try (EngineHarness h = EngineHarness.start("fg3-w1a", EngineHarness.stage1Rules())) {
            openFreshLeak(h);
            h.restart();
            int callsBefore = h.store.calls.getOrDefault("openMarkers", 0);

            h.store.failNext("openMarkers", 1); // first rehydration throws
            h.feed(EngineHarness.tires(h.id, 960_000L, 25, 32, 32, 32), 960_100L);
            assertEquals("first openMarkers attempted but threw",
                    callsBefore + 1, (int) h.store.calls.getOrDefault("openMarkers", 0));

            // Second record retries rehydration
            h.feed(EngineHarness.tires(h.id, 975_000L, 32, 32, 32, 32), 975_100L);
            assertEquals("second openMarkers call: retry",
                    callsBefore + 2, (int) h.store.calls.getOrDefault("openMarkers", 0));

            // Episode rehydrated; run clear for 2+ min of car time
            long base = 1_200_000L;
            for (int i = 0; i < 20; i++) {
                h.feed(EngineHarness.tires(h.id, base + i * T, 32, 32, 32, 32), base + i * T + 100);
            }
            assertEquals("episode CLEARED after rehydration",
                    Episode.Status.CLEARED, h.store.episodes(h.id, EVT).get(0).status);
        }
    }

    // ── W1(b): rehydrated marker gets a sweep timer ───────────────────────────

    /**
     * An open marker rehydrated after restart must register a sweep timer.
     * Mutation: remove registerProcessingTimeTimer in the rehydration loop → timer absent
     * → advanceTo(expiresAt+1) fires nothing → episode stays OPEN → test fails.
     */
    @Test
    public void rehydratedMarker_expiresBySweepWhenCarSilent() throws Exception {
        try (EngineHarness h = EngineHarness.start("fg3-w1b", EngineHarness.stage1Rules())) {
            long pt = openFreshLeak(h);
            long expiresAt = pt + 86_400_000L;
            h.restart();
            // One record rehydrates the open episode and registers its sweep timer at expiresAt+1
            h.feed(EngineHarness.tires(h.id, 300_000L, 25, 32, 32, 32), 300_100L);
            h.advanceTo(expiresAt + 1);
            assertEquals("rehydrated episode EXPIRED by sweep",
                    Episode.Status.EXPIRED, h.store.episodes(h.id, EVT).get(0).status);
        }
    }

    // ── W1(c): timer close throws → keep state and re-register timer ──────────

    /**
     * If store.close throws in onTimer, the episode must stay open and the timer re-registered.
     * Mutation: always set hasOpenEpisode=false in onTimer regardless of throw → episode
     * never retried → stays OPEN in store → test fails.
     */
    @Test
    public void timerClose_onThrow_stateKeptAndTimerReregistered() throws Exception {
        try (EngineHarness h = EngineHarness.start("fg3-w1c", EngineHarness.stage1Rules())) {
            long pt = openFreshLeak(h);
            long expiresAt = pt + 86_400_000L;
            h.store.failNext("close", 1); // next close attempt (the first timer sweep) throws
            h.advanceTo(expiresAt + 1);
            assertEquals("episode OPEN after failed timer close",
                    Episode.Status.OPEN, h.store.episodes(h.id, EVT).get(0).status);
            // Retry timer re-registered EXPIRY_RETRY_INTERVAL_MS later; it fires again and succeeds
            h.advanceTo(expiresAt + 1 + CriticalEventEngine.EXPIRY_RETRY_INTERVAL_MS + 1);
            assertEquals("episode EXPIRED on second timer attempt",
                    Episode.Status.EXPIRED, h.store.episodes(h.id, EVT).get(0).status);
        }
    }

    // ── W3: out-of-order record → no promote ─────────────────────────────────

    /**
     * A FRESH but out-of-order record (carTime < newestCarTime, lag <= 60 s) must not promote
     * an unnotified episode.
     *
     * <p>Design: all stale records (pt = ct + 70 000 ms > FRESHNESS_CUTOFF_MS=60 000) open an
     * episode and keep it not-notified. An empty record at ct=330 000 advances newestCarTime to
     * 330 000. The final tire record (ct=315 000, pt=370 002, lag=55 002 ms ≤ 60 000 → FRESH) is
     * out-of-order (315 000 &lt; 330 000) and updates the signals' latestValue, triggering promotion
     * evaluation. The real code skips it because {@code !inOrder}; the mutant (drop {@code || !inOrder})
     * proceeds to {@code store.promote()} and the assert fails.
     *
     * <p>Mutation: drop {@code || !inOrder} from
     * {@code if (!isFresh(now, promoteCt) || !inOrder) continue;}.
     */
    @Test
    public void outOfOrderRecord_noPromote() throws Exception {
        try (EngineHarness h = EngineHarness.start("fg3-w3", EngineHarness.stage1Rules())) {
            final long LAG = 70_000L; // lag > FRESHNESS_CUTOFF_MS=60 000: all stale, never notify

            // ── Phase 1: open a stale not-notified fast-leak episode ──────────────────────
            // W0 [0,60 s): 32 PSI; W1 [60,120 s): 25 PSI; record at ct=120 000 closes W1 → match
            for (int i = 0; i < 4; i++)
                h.feed(EngineHarness.tires(h.id, i * T, 32, 32, 32, 32), i * T + LAG);
            for (int i = 4; i < 8; i++)
                h.feed(EngineHarness.tires(h.id, i * T, 25, 25, 25, 25), i * T + LAG);
            h.feed(EngineHarness.tires(h.id, 8 * T, 25, 25, 25, 25), 8 * T + LAG);
            assertFalse("stale, not notified", h.store.episodes(h.id, EVT).get(0).notified);

            // ── Phase 2: continue stale (all stale → no promote, maintains runnability) ──
            // W2 [120,180 s): 25; W3 [180,240 s): 32 (clear hold starts but resets at W4);
            // W4 [240,300 s): 25; ct=300 000 closes W4 (stale match, isFresh=false → no promote)
            for (int i = 9; i < 12; i++)
                h.feed(EngineHarness.tires(h.id, i * T, 25, 25, 25, 25), i * T + LAG);
            for (int i = 12; i < 20; i++) {
                double psi = i < 16 ? 32 : 25;
                h.feed(EngineHarness.tires(h.id, i * T, psi, psi, psi, psi), i * T + LAG);
            }
            // ct=20*T=300 000 (W5 start, closes W4); pt=370 000
            h.feed(EngineHarness.tires(h.id, 20 * T, 25, 25, 25, 25), 20 * T + LAG);

            // ── Phase 3: advance newestCarTime to 330 000 via a reading of another rule's input ──
            // (coolant, engine overheat's input: a record with no rule input no longer moves newest car time,
            // prompt 118). It doesn't touch the fast-leak windows, so nothing is promoted here.
            // pt=370 001 > prev pt=370 000; fresh (lag=40 001 ≤ 60 000); in-order (330 000 > 300 000)
            h.feed(Records.sim(h.id, 330_000L).put("coolant_temp", 190.0), 370_001L);

            // ── Phase 4: out-of-order fresh tire record ──────────────────────────────────
            // ct=315 000 < newest=330 000 → inOrder=false
            // lag=370 002−315 000=55 002 ms ≤ 60 000 → FRESH
            // 315 000 > 300 000 (last tire ct) → latestUpdated=true → evaluation triggers
            // term TRUE (prev_win=32 PSI, last_win=25 PSI, drop=7 ≥ 3)
            // real code: !inOrder gate → no promote; mutant (drop ||!inOrder): promotes → fail
            int promotesBefore = h.store.calls.getOrDefault("promote", 0);
            h.feed(EngineHarness.tires(h.id, 315_000L, 25, 25, 25, 25), 370_002L);
            assertEquals("out-of-order fresh record must not attempt promote",
                    promotesBefore, (int) h.store.calls.getOrDefault("promote", 0));
            assertFalse("episode must remain not-notified",
                    h.store.episodes(h.id, EVT).get(0).notified);
        }
    }

    // ── W4: rule version change → no second notify ───────────────────────────

    /**
     * After a rule version bump, a notified open episode must not be re-notified.
     * No code change expected; this confirms the existing guard works.
     */
    @Test
    public void ruleVersionChange_noRenotify() throws Exception {
        try (EngineHarness h = EngineHarness.start("fg3-w4", EngineHarness.stage1Rules())) {
            openFreshLeak(h);
            assertEquals("1 notify", 1, h.store.notifiedCount(h.id, EVT));

            com.fasterxml.jackson.databind.node.ObjectNode row2 = TestCatalog.row(EVT);
            row2.put("rule_version", 2);
            h.setRules(EngineHarness.rules(List.of(
                    row2, TestCatalog.row(TestCatalog.EVT_OVERHEAT), TestCatalog.row(EVT_OVH))));

            long base = 960_000L;
            for (int i = 0; i < 4; i++) h.feed(EngineHarness.tires(h.id, base + i * T, 32, 32, 32, 32), base + i * T + 100);
            for (int i = 4; i < 8; i++) h.feed(EngineHarness.tires(h.id, base + i * T, 25, 32, 32, 32), base + i * T + 100);
            h.feed(EngineHarness.tires(h.id, base + 8 * T, 25, 32, 32, 32), base + 8 * T + 100);

            assertEquals("still exactly 1 notify after rule version bump",
                    1, h.store.notifiedCount(h.id, EVT));
        }
    }

    // ── W5(a): determineClearForm null when form not runnable ─────────────────

    /**
     * determineClearForm must return null when neither the episode's form nor the selected
     * form is runnable (D12: "with no form runnable the episode closes only by max_open_ms").
     * Mutation: drop runnability check on selectedForm fallback in determineClearForm
     * → stale PSI >= 28 triggers clear even though inputs are silent → episode closes early
     * → test fails.
     */
    @Test
    public void clearForm_nullWhenNotRunnable_noEarlyClear() throws Exception {
        try (EngineHarness h = EngineHarness.start("fg3-w5a", EngineHarness.stage1Rules())) {
            // Open stale episode
            final long LAG = 70_000L;
            for (int i = 0; i < 4; i++) h.feed(EngineHarness.tires(h.id, i * T, 32, 32, 32, 32), i * T + LAG);
            for (int i = 4; i < 8; i++) h.feed(EngineHarness.tires(h.id, i * T, 25, 32, 32, 32), i * T + LAG);
            h.feed(EngineHarness.tires(h.id, 8 * T, 25, 32, 32, 32), 8 * T + LAG);

            // Bring PSI back to >= 28 (3 readings per signal so CarSignals holds 32)
            long base = 960_000L;
            for (int i = 0; i < 4; i++) h.feed(EngineHarness.tires(h.id, base + i * T, 32, 32, 32, 32), base + i * T + 1);

            // Silence all pressure inputs: advance newestCarMs by 90001ms with an empty record
            long silentCt = base + 4 * T + 90_001L;
            h.feed(Records.sim(h.id, silentCt), silentCt + 1); // form NOT runnable after this

            // Advance car time by hold_ms=120001ms more via empty records
            h.feed(Records.sim(h.id, silentCt + 60_001L), silentCt + 60_002L);
            h.feed(Records.sim(h.id, silentCt + 120_001L), silentCt + 120_002L);

            // With fix: determineClearForm returns null (no runnable form) → no clear
            assertEquals("episode still OPEN (form not runnable, no clear)",
                    Episode.Status.OPEN, h.store.episodes(h.id, EVT).get(0).status);
        }
    }

    // ── W5(b): clearHoldStartCarMs resets when clear form changes ─────────────

    /**
     * Direct clear-form change B→A (car_wide→per_wheel) with no null phase in between.
     *
     * <p>Scenario: tire_overheat episode opens under car_wide (B) while per_wheel (A) inputs are
     * absent. After per_wheel inputs arrive and selection switches to A via two boundaries, the
     * clear hold begins under B (episodeForm=car_wide, still runnable). T_MAX then goes silent;
     * car_wide becomes non-runnable while per_wheel stays runnable. {@code determineClearForm}
     * falls back directly from B to A — no null phase because selectedForm is already "per_wheel"
     * before the transition.
     *
     * <p>With the W5 fix the hold resets and 120 s of per_wheel clear (< hold_ms=300 s) leaves the
     * episode OPEN. Without the fix the 165 s of car_wide hold + 120 s of per_wheel hold =
     * 285 s carries past 300 s and closes the episode early.
     *
     * <p>Mutation: drop the hold reset when clearFormInUse changes → episode CLEARED early.
     */
    @Test
    public void clearFormChange_resetsHold() throws Exception {
        try (EngineHarness h = EngineHarness.start("fg3-w5b", EngineHarness.stage1Rules())) {
            final String CAR = h.id;
            final long LAG = 70_000L;

            // ── Phase 1: open stale car_wide episode ───────────────────────────────────
            // W0 [0,60 s): T_MAX=150, P=32; W1 [60,120 s): T_MAX=165, P=31
            // Record at ct=120 000 closes W1 → T_MAX_rise=15≥10, T_MAX_last=165≥160, P_drop=1≥1
            // → car_wide FL term matches; episode opens (stale, notified=false, episodeForm=car_wide)
            for (int i = 0; i < 4; i++)
                h.feed(cwOnly(CAR, i * T, 150, 32), i * T + LAG);
            for (int i = 4; i < 8; i++)
                h.feed(cwOnly(CAR, i * T, 165, 31), i * T + LAG);
            h.feed(cwOnly(CAR, 8 * T, 165, 31), 8 * T + LAG);

            List<InMemoryEpisodeStore.Stored> eps = h.store.episodes(CAR, EVT_OVH);
            assertEquals("car_wide episode opened", 1, eps.size());
            assertEquals("car_wide form", "car_wide", eps.get(0).opened.form);
            assertFalse("stale, not notified", eps.get(0).notified);

            // ── Phase 2: bring per_wheel runnable, switch selectedForm to per_wheel ────
            // fullOvh with T_FL=165, T_MAX=165, P=31 (fresh pt=ct+1; per_wheel T term is
            // T_FL_rise≥10 AND T_FL_last≥160; with T_FL=165 in only one window, rise=0 → no match)
            // 3 records in W2 → per_wheel runnable; then 2 boundary crossings → switch
            for (int i = 9; i <= 15; i++)  // ct=135 000..225 000, boundaries 2 and 3
                h.feed(fullOvh(CAR, i * T, 165, 165, 31), i * T + 1);
            // ct=240 000 (boundary 4): hysteresisWindowCount=2 → selectedForm="per_wheel"
            h.feed(fullOvh(CAR, 16 * T, 165, 165, 31), 16 * T + 1);

            // ── Phase 3: car_wide clear hold for 165 000 ms ────────────────────────────
            // determineClearForm: episodeForm=car_wide (runnable) → returns car_wide
            // car_wide clear: T_MAX=120 < 140 → TRUE → clearHoldStartCarMs=255 000
            // T_FL=120 < 140 also but per_wheel clear not evaluated here
            for (int i = 17; i <= 28; i++) // ct=255 000..420 000 (12 records, 165 000 ms)
                h.feed(fullOvh(CAR, i * T, 120, 120, 31), i * T + 1);
            // After ct=420 000: hold=420 000-255 000=165 000 ms < 300 000 ms ✓

            // ── Phase 4: silence T_MAX → car_wide becomes non-runnable; per_wheel stays up ──
            // Last T_MAX at ct=420 000. perWheelOnly sends T_FL/P only (no T_MAX).
            // At ct=510 000: T_MAX silence=90 000 ms (not yet > 90 000) → car_wide still runnable
            // At ct=510 001: T_MAX silence=90 001 ms → car_wide NOT runnable; per_wheel runnable
            // determineClearForm: car_wide not runnable → fallback selectedForm=per_wheel → "per_wheel"
            // DIRECT change car_wide→per_wheel; no null phase (selectedForm was already per_wheel)
            for (int i = 29; i <= 34; i++) // ct=435 000..510 000 (6 records, T_MAX silence ≤ 90 000)
                h.feed(perWheelOnly(CAR, i * T, 120, 31), i * T + 1);
            // Transition record: T_MAX silence=90 001 ms → car_wide NOT runnable
            h.feed(perWheelOnly(CAR, 510_001L, 120, 31), 510_002L);

            assertEquals("still OPEN after direct form change (hold reset, 0 ms per_wheel clear so far)",
                    Episode.Status.OPEN, eps.get(0).status);

            // ── Phase 5: per_wheel clear for 120 000 ms < hold_ms=300 000 ms ───────────
            // WITH FIX:    clearHoldStartCarMs reset at 510 001 → after 8 records (120 000 ms) hold=120 000 < 300 000 → OPEN
            // WITHOUT FIX: clearHoldStartCarMs=255 000 → 510 001+8T−255 000=375 001 ≥ 300 000 → CLEARED
            for (int i = 1; i <= 8; i++)
                h.feed(perWheelOnly(CAR, 510_001L + i * T, 120, 31), 510_001L + i * T + 1);

            assertEquals("episode still OPEN after form switch (hold reset, only 120 s per_wheel clear)",
                    Episode.Status.OPEN, eps.get(0).status);
        }
    }

    // ── S2: sentinel ensures "switch to no form" needs two boundaries ─────────

    /**
     * Deselection from a selected form to "no form" must require two window-boundary
     * crossings (SELECTION_HYSTERESIS_WINDOWS), not one.
     * Without the HYSTERESIS_NO_FORM sentinel, the null candidate equals the initial
     * "no candidate" null; the first silence record inherits a stale boundary count and
     * deselects after 1 crossing instead of 2. This causes car_wide to get fast-selected
     * (from null) instead of going through 2-boundary hysteresis from per_wheel, so
     * formSwitches never increments (null→car_wide doesn't count).
     *
     * <p>With sentinel (fix): per_wheel stays selected through 2 null boundaries, then
     * car_wide hysteresis needs 2 more boundary crossings → formSwitches=1 (per_wheel→car_wide).
     * Mutation: replace HYSTERESIS_NO_FORM sentinel with null → switch-to-null at boundary 1
     * instead of boundary 2 → car_wide fast-selects → formSwitches=0 → test fails.
     */
    @Test
    public void hysteresisSwitchToNone_needsTwoBoundaries() throws Exception {
        try (EngineHarness h = EngineHarness.start("fg3-s2", EngineHarness.stage1Rules())) {
            final String CAR = h.id;
            // Phase 1 (B=0, ct=0..45000): build per_wheel form.
            // selectedForm="per_wheel", lastWindowBoundary=0, candidate=null, count=0.
            for (int i = 0; i < 4; i++) {
                h.feed(fullOvh(CAR, i * T, 120, 120, 30.5), i * T + 1);
            }

            // Phase 2 (B=2, ct=135001): all silent — per_wheel T inputs now 90001ms stale,
            // no T_MAX either → firstRunnable=null.
            // With fix: sentinel restart → count=0, LB=2.
            // Without fix: null==null, 2!=0 (stale LB=0) → count=1.
            h.feed(Records.sim(CAR, 135_001L), 135_002L);

            // Phase 3 (B=3, ct=195001): still all silent.
            // With fix: count=1 → per_wheel still selected.
            // Without fix: count=2 → SWITCH to null → selectedForm=null.
            h.feed(Records.sim(CAR, 195_001L), 195_002L);

            // Phase 4 (B=3, ct=195002..225002): start car_wide (T_MAX + P), 3 records → runnable.
            // Without fix: selectedForm=null → fast-select "car_wide" immediately (0 boundaries used).
            // With fix: selectedForm="per_wheel" → restart hysteresis toward "car_wide" (count=0, LB=3).
            for (int i = 0; i < 3; i++) {
                long ct = 195_002L + i * T;
                h.feed(cwOnly(CAR, ct, 120, 30.5), ct + 1);
            }

            // Phase 5 (B=4, ct=255001): car_wide continues.
            // Without fix: selectedForm="car_wide", same → formSwitches=0.
            // With fix: count=1 (4!=3) → still per_wheel, formSwitches=0.
            h.feed(cwOnly(CAR, 255_001L, 120, 30.5), 255_002L);

            // Phase 6 (B=5, ct=315001): car_wide continues.
            // Without fix: selectedForm="car_wide", same → formSwitches=0.
            // With fix: count=2 → SWITCH per_wheel→car_wide → formSwitches=1!
            h.feed(cwOnly(CAR, 315_001L, 120, 30.5), 315_002L);

            assertEquals("formSwitches must be 1 (per_wheel→car_wide via correct hysteresis)",
                    1L, (long) h.engine.formSwitches());
        }
    }
}
