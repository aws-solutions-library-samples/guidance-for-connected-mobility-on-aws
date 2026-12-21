// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import org.junit.Test;

import java.util.List;

import static org.junit.Assert.*;

/**
 * T1.3c red tests for D12 (forms) of the tire-overheat rule.
 * All tests throw UnsupportedOperationException from stub T2.1 / T3.1 until implemented.
 *
 * <p><b>Working match pattern (per_wheel FL, car-time aligned to 0):</b>
 * Windows are 60 s = floor(t/60000)*60000. A window closes when the next reading of the
 * same signal falls in a later window. prev_last_window_avg / last_window_avg require >= 2
 * readings in the closed window. Processing time = carTime + 1 (fresh + inOrder).
 * <pre>
 *   Window [0, 60 000):   FL_temp=150, all_psi=32    — 4 readings at t=0,15 000,30 000,45 000
 *   Window [60 000,120 000): FL_temp=165, all_psi=30.5 — 4 readings at t=60 000..105 000
 *   t=120 000: closing reading (closes [60 000,120 000)) → FL term evaluates:
 *      last(T_FL)=165, prev(T_FL)=150 → rise=15 >= 10 ✓; last>=160 ✓; prev(P_FL)-last(P_FL)=1.5>=1 ✓
 * </pre>
 * Form is runnable after the third reading (t=30 000): 3 readings per input, seen within 90 s,
 * median interval 15 000 ms <= 30 000 ms. RUNNABLE_MIN_READINGS=3, RUNNABLE_SILENCE_FACTOR=3.
 */
public class CriticalEventEngineFormsTest {

    private static final String EVT = TestCatalog.EVT_TIRE_OVERHEAT;
    private static final long T = 15_000L;   // 15 s reading interval

    private static final String CAR_A = "FORMS-TEST-A";   // per_wheel car
    private static final String CAR_B = "FORMS-TEST-B";   // car_wide car
    private static final String CAR_C = "FORMS-TEST-C";   // no tire temp

    // ── Helpers ──────────────────────────────────────────────────────────────

    private static Records pressures(String vehicleId, long t, double p) {
        return Records.sim(vehicleId, t)
                .put("tire_pressure_fl", p).put("tire_pressure_fr", p)
                .put("tire_pressure_rl", p).put("tire_pressure_rr", p);
    }

    private static Records perWheelReading(String vehicleId, long t,
                                           double tfl, double tfr, double trl, double trr, double p) {
        return pressures(vehicleId, t, p)
                .put("tire_temp_fl", tfl).put("tire_temp_fr", tfr)
                .put("tire_temp_rl", trl).put("tire_temp_rr", trr);
    }

    private static Records carWideReading(String vehicleId, long t, double tmax, double p) {
        return pressures(vehicleId, t, p).put("tire_temp_max", tmax);
    }

    /**
     * Feeds the standard per_wheel FL-match pattern: prev-window FL=150 psi=32,
     * last-window FL=165 psi=30.5, closing reading. Base must be aligned to a 60 000 ms boundary.
     * Opens exactly one episode (form=per_wheel, label=FL) if the form was already runnable.
     * Sets processing time = carTime + 1 on every feed.
     */
    private static void feedPerWheelMatch(EngineHarness h, String vehicleId, long base) throws Exception {
        // prev window [base, base+60 000): FL=150, others=120, psi=32
        for (int i = 0; i < 4; i++) {
            long ct = base + i * T;
            h.feed(perWheelReading(vehicleId, ct, 150, 120, 120, 120, 32.0), ct + 1);
        }
        // last window [base+60 000, base+120 000): FL=165, others=120, psi=30.5
        for (int i = 4; i < 8; i++) {
            long ct = base + i * T;
            h.feed(perWheelReading(vehicleId, ct, 165, 120, 120, 120, 30.5), ct + 1);
        }
        // closing reading in [base+120 000, ...): closes last window → FL term fires
        long ct = base + 8 * T;
        h.feed(perWheelReading(vehicleId, ct, 165, 120, 120, 120, 30.5), ct + 1);
    }

    /** Same shape as feedPerWheelMatch but uses tire_temp_max (car_wide form). */
    private static void feedCarWideMatch(EngineHarness h, String vehicleId, long base) throws Exception {
        for (int i = 0; i < 4; i++) {
            long ct = base + i * T;
            h.feed(carWideReading(vehicleId, ct, 150, 32.0), ct + 1);
        }
        for (int i = 4; i < 8; i++) {
            long ct = base + i * T;
            h.feed(carWideReading(vehicleId, ct, 165, 30.5), ct + 1);
        }
        long ct = base + 8 * T;
        h.feed(carWideReading(vehicleId, ct, 165, 30.5), ct + 1);
    }

    // ── 1. Form selection by input type ──────────────────────────────────────

    @Test
    public void perWheelCarOpensEpisodeWithFormPerWheel() throws Exception {
        List<EventRule> rules = EngineHarness.stage1Rules();
        try (EngineHarness h = EngineHarness.start("forms-sel-pw", rules)) {
            feedPerWheelMatch(h, CAR_A, 0L);
            List<InMemoryEpisodeStore.Stored> eps = h.store.episodes(CAR_A, EVT);
            assertEquals("exactly one episode", 1, eps.size());
            assertEquals("per_wheel", eps.get(0).opened.form);
            assertEquals("FL", eps.get(0).opened.matchedLabel);
            assertEquals("notifiedCount", 1, h.store.notifiedCount(CAR_A, EVT));
        }
    }

    @Test
    public void carWideCarOpensEpisodeWithFormCarWide() throws Exception {
        List<EventRule> rules = EngineHarness.stage1Rules();
        try (EngineHarness h = EngineHarness.start("forms-sel-cw", rules)) {
            feedCarWideMatch(h, CAR_B, 0L);
            List<InMemoryEpisodeStore.Stored> eps = h.store.episodes(CAR_B, EVT);
            assertEquals("exactly one episode", 1, eps.size());
            assertEquals("car_wide", eps.get(0).opened.form);
            assertNotNull("matchedLabel not null", eps.get(0).opened.matchedLabel);
            assertEquals("notifiedCount", 1, h.store.notifiedCount(CAR_B, EVT));
        }
    }

    // ── 2. Start state ────────────────────────────────────────────────────────

    /**
     * With fewer than 3 readings per input no form is runnable; even a temperature/pressure
     * pattern that would satisfy the FL term must not open an episode.
     */
    @Test
    public void beforeThreeReadingsNoMatchOpensNothing() throws Exception {
        List<EventRule> rules = EngineHarness.stage1Rules();
        try (EngineHarness h = EngineHarness.start("forms-startstate", rules)) {
            // 2 readings only: form NOT runnable (needs 3)
            h.feed(perWheelReading(CAR_A, 0,     150, 120, 120, 120, 32.0), 1L);
            h.feed(perWheelReading(CAR_A, T,     165, 120, 120, 120, 30.5), T + 1);
            assertEquals("0 episodes before form is runnable", 0, h.store.episodes(CAR_A, EVT).size());
        }
    }

    /**
     * Control: 3 readings per input makes the form runnable; the full two-window match then
     * opens exactly one episode.
     */
    @Test
    public void threeReadingsPerInputThenMatchOpensOneEpisode() throws Exception {
        List<EventRule> rules = EngineHarness.stage1Rules();
        try (EngineHarness h = EngineHarness.start("forms-startctrl", rules)) {
            // 3 prime readings in [0,60 000) make form runnable; they also serve as prev window
            // prev-window contribution: 3 readings of FL=150, psi=32
            for (int i = 0; i < 3; i++) {
                long ct = i * T;
                h.feed(perWheelReading(CAR_A, ct, 150, 120, 120, 120, 32.0), ct + 1);
            }
            // 4 readings in last window [60 000,120 000): FL=165, psi=30.5
            for (int i = 4; i < 8; i++) {
                long ct = i * T;
                h.feed(perWheelReading(CAR_A, ct, 165, 120, 120, 120, 30.5), ct + 1);
            }
            // closing reading closes [60 000,120 000) → fires FL term
            long ct = 8 * T;
            h.feed(perWheelReading(CAR_A, ct, 165, 120, 120, 120, 30.5), ct + 1);
            assertEquals("exactly 1 episode after full match with 3-reading prime", 1,
                    h.store.episodes(CAR_A, EVT).size());
        }
    }

    // ── 3. No temperatures → no episode; coverage formInUse null, both forms NOT_RECEIVED ──

    @Test
    public void carWithNoTireTempNeverOpensTireOverheatEpisode() throws Exception {
        List<EventRule> rules = EngineHarness.stage1Rules();
        try (EngineHarness h = EngineHarness.start("forms-notemp", rules)) {
            for (int i = 0; i < 20; i++) {
                h.feed(pressures(CAR_C, i * T, 32.0), i * T + 1);
            }
            assertEquals("0 episodes — no tire temp signals", 0,
                    h.store.episodes(CAR_C, EVT).size());
        }
    }

    @Test
    public void coverageForNoTempCarHasFormInUseNullAndBothFormsNotReceived() throws Exception {
        List<EventRule> rules = EngineHarness.stage1Rules();
        try (EngineHarness h = EngineHarness.start("forms-notemp-cov", rules)) {
            for (int i = 0; i < 20; i++) {
                h.feed(pressures(CAR_C, i * T, 32.0), i * T + 1);
            }
            List<EpisodeStore.CoverageItem> writes = h.store.coverageWrites();
            assertFalse("at least one coverage write expected for a pressure-only car", writes.isEmpty());
            EpisodeStore.CoverageItem last = writes.get(writes.size() - 1);
            assertNull("formInUse must be null when no tire temp received", last.formInUse);
            assertEquals("forms map must have per_wheel key",
                    EpisodeStore.CoverageItem.FormState.NOT_RECEIVED,
                    last.forms.get("per_wheel").state);
            assertEquals("forms map must have car_wide key",
                    EpisodeStore.CoverageItem.FormState.NOT_RECEIVED,
                    last.forms.get("car_wide").state);
        }
    }

    // ── 4. Silent per-wheel: before hysteresis nothing, after hysteresis car_wide episode ──

    /**
     * per_wheel established; tire_temp_fl..rr stop (only 211 + pressures continue).
     * A car_wide match attempt placed entirely within the 2-window hysteresis period (before
     * the form switch completes) must NOT open an episode.
     * After the hysteresis completes (2 consecutive window closes with per_wheel not runnable),
     * the same car_wide match pattern opens exactly one episode with form "car_wide".
     * Catches "never fall back" and "a silent input counted runnable".
     *
     * Timeline (all readings processing-time = carTime + 1):
     *   t=0..45 000: per_wheel (FL=120, establish form; last temp-input at t=45 000)
     *   t=60 000..: only car_wide readings. Per_wheel unrunnable once newest > 45 000 + 90 000 = 135 000.
     *   Window closes: [0,60k) at t=60k; [60k,120k) at t=120k; [120k,180k) at t=180k; [180k,240k) at t=240k.
     *     t=120 000: newest=120 000, 120 000-45 000=75 000 <=90 000 → per_wheel still runnable → no candidate change.
     *     t=180 000: newest=180 000, 180 000-45 000=135 000 > 90 000 → per_wheel NOT runnable → hysteresis win 1.
     *     t=240 000: hysteresis win 2 → SWITCH to car_wide.
     *   "Before" match: car_wide match pattern spanning windows [60k,120k) and [120k,180k), close at t=180 000.
     *     At t=180 000, car_wide is NOT yet selected (hysteresis win 1 only) → 0 episodes.
     *   "After" match: car_wide match pattern in [240k,300k) and [300k,360k), close at t=360 000.
     *     car_wide is selected → 1 episode, form=car_wide.
     */
    @Test
    public void silentPerWheelBeforeHysteresisOpensNothingAfterHysteresisOpensCarWideEpisode()
            throws Exception {
        List<EventRule> rules = EngineHarness.stage1Rules();
        try (EngineHarness h = EngineHarness.start("forms-silent-pw", rules)) {
            // Establish per_wheel: 4 readings [0,60k) — last per-wheel temp at t=45 000
            for (int i = 0; i < 4; i++) {
                long ct = i * T;
                h.feed(perWheelReading(CAR_A, ct, 120, 120, 120, 120, 32.0), ct + 1);
            }
            // "Before" car_wide match attempt: windows [60k,120k) and [120k,180k)
            // prev=[60k,120k) avg T_MAX=150 psi=32; last=[120k,180k) avg T_MAX=165 psi=30.5
            for (int i = 4; i < 8; i++) {    // [60k,120k): T_MAX=150
                long ct = i * T;
                h.feed(carWideReading(CAR_A, ct, 150, 32.0), ct + 1);
            }
            for (int i = 8; i < 12; i++) {   // [120k,180k): T_MAX=165
                long ct = i * T;
                h.feed(carWideReading(CAR_A, ct, 165, 30.5), ct + 1);
            }
            // t=180 000: closes [120k,180k) — hysteresis window 1 only → no switch yet
            h.feed(carWideReading(CAR_A, 12 * T, 165, 30.5), 12 * T + 1);
            assertEquals("0 episodes during hysteresis (car_wide not yet selected)", 0,
                    h.store.episodes(CAR_A, EVT).size());

            // Advance through hysteresis window 2: t=240 000 closes [180k,240k)
            for (int i = 13; i < 16; i++) {
                long ct = i * T;
                h.feed(carWideReading(CAR_A, ct, 120, 32.0), ct + 1);  // cool, no match
            }
            // t=240 000 = 16*T closes [180k,240k) → hysteresis window 2 → SWITCH to car_wide
            h.feed(carWideReading(CAR_A, 16 * T, 120, 32.0), 16 * T + 1);

            // "After" car_wide match in [240k,300k) and [300k,360k), close at t=360k
            for (int i = 16; i < 20; i++) {  // [240k,300k): T_MAX=150 psi=32
                long ct = i * T;
                h.feed(carWideReading(CAR_A, ct, 150, 32.0), ct + 1);
            }
            for (int i = 20; i < 24; i++) {  // [300k,360k): T_MAX=165 psi=30.5
                long ct = i * T;
                h.feed(carWideReading(CAR_A, ct, 165, 30.5), ct + 1);
            }
            h.feed(carWideReading(CAR_A, 24 * T, 165, 30.5), 24 * T + 1);  // close [300k,360k)

            List<InMemoryEpisodeStore.Stored> eps = h.store.episodes(CAR_A, EVT);
            assertEquals("exactly 1 episode after hysteresis switch", 1, eps.size());
            assertEquals("car_wide", eps.get(0).opened.form);
            assertEquals("notifiedCount", 1, h.store.notifiedCount(CAR_A, EVT));
        }
    }

    // ── 5. Hysteresis: exact switch count with literal ────────────────────────

    /**
     * Per-wheel temps go silent for > 90 s, then return; repeated twice.
     * Exact switch count derivation:
     *   Each "silent then return" cycle produces exactly 2 form changes in coverage
     *   (per_wheel→car_wide and car_wide→per_wheel), because each direction needs
     *   SELECTION_HYSTERESIS_WINDOWS=2 consecutive 60 s window closes.
     *   Alternating at the 1-window rate (as in the old test) cannot complete 2 consecutive
     *   closes, so 0 switches occur with that pattern — that's the vacuous guard the old test
     *   exercised.  With 2 full rounds of "silence (3 window closes) + return (3 window closes)"
     *   starting from per_wheel:
     *     per_wheel→car_wide at round-1 silence (switch 1)
     *     car_wide→per_wheel at round-1 return  (switch 2)
     *     per_wheel→car_wide at round-2 silence (switch 3)
     *     car_wide→per_wheel at round-2 return  (switch 4)
     *   Total = 4 switches.
     *
     * Timeline (each "phase" is 3 windows = 12 readings at 15 s):
     *   Phase 0 (t=0..45k):   establish per_wheel (4 per-wheel readings)
     *   Phase 1 (t=60k..225k): silence; only car_wide; per_wheel becomes unrunnable at t=136k
     *   Phase 2 (t=240k..405k): return; per_wheel readings resume; car_wide continues
     *   Phase 3 (t=420k..585k): silence again
     *   Phase 4 (t=600k..765k): return
     * Form switches (counted from coverage-write formInUse changes, initial null→per_wheel not counted):
     *   per_wheel→car_wide, car_wide→per_wheel, per_wheel→car_wide, car_wide→per_wheel = 4.
     */
    @Test
    public void hysteresisExactSwitchCount() throws Exception {
        List<EventRule> rules = EngineHarness.stage1Rules();
        try (EngineHarness h = EngineHarness.start("forms-hysteresis", rules)) {
            long t = 0;

            // Phase 0: establish per_wheel (4 readings at t=0..45k)
            for (int i = 0; i < 4; i++, t += T) {
                h.feed(perWheelReading(CAR_A, t, 120, 120, 120, 120, 32.0), t + 1);
            }

            // 2 rounds of "silence (12 readings car_wide only) + return (12 readings per_wheel)"
            // 12 readings = 3 full windows = well over the 2-window hysteresis
            for (int round = 0; round < 2; round++) {
                // Silence: 12 car_wide-only readings (per_wheel temps absent >90 s)
                // Per_wheel last seen at the start of this silence; after 6 readings (90s) it's unrunnable
                // The 12 reads cover 3 window closes, ensuring 2 consecutive ones with per_wheel unrunnable
                long silenceStart = t;
                for (int i = 0; i < 24; i++, t += T) {
                    h.feed(carWideReading(CAR_A, t, 120, 32.0), t + 1);
                }

                // Return: 12 per_wheel readings; after 3 readings form is runnable again
                for (int i = 0; i < 24; i++, t += T) {
                    h.feed(perWheelReading(CAR_A, t, 120, 120, 120, 120, 32.0), t + 1);
                }
            }

            // Oracle: the engine's switch counter (coverage writes are throttled to one per 5 min, so they can't
            // count switches). Architect note: phases are 24 readings (6 min) so that, after the choice flips
            // (~90-105 s into a silence, ~30 s into a return), at least 2 window boundaries remain.
            long switches = h.engine.formSwitches();
            assertEquals("exactly 4 form switches over 2 silence+return cycles", 4L, switches);
        }
    }

    // ── 6. Preference: per_wheel wins when both forms are runnable ────────────

    @Test
    public void preferencePerWheelWinsWhenBothFormsAvailable() throws Exception {
        List<EventRule> rules = EngineHarness.stage1Rules();
        try (EngineHarness h = EngineHarness.start("forms-pref-pw", rules)) {
            // Car sends BOTH per-wheel temps AND tire_temp_max: per_wheel should win (forms[0])
            for (int i = 0; i < 4; i++) {
                long ct = i * T;
                h.feed(pressures(CAR_A, ct, 32.0)
                        .put("tire_temp_fl", 150.0).put("tire_temp_fr", 120.0)
                        .put("tire_temp_rl", 120.0).put("tire_temp_rr", 120.0)
                        .put("tire_temp_max", 150.0), ct + 1);
            }
            for (int i = 4; i < 8; i++) {
                long ct = i * T;
                h.feed(pressures(CAR_A, ct, 30.5)
                        .put("tire_temp_fl", 165.0).put("tire_temp_fr", 120.0)
                        .put("tire_temp_rl", 120.0).put("tire_temp_rr", 120.0)
                        .put("tire_temp_max", 165.0), ct + 1);
            }
            long ct = 8 * T;
            h.feed(pressures(CAR_A, ct, 30.5)
                    .put("tire_temp_fl", 165.0).put("tire_temp_fr", 120.0)
                    .put("tire_temp_rl", 120.0).put("tire_temp_rr", 120.0)
                    .put("tire_temp_max", 165.0), ct + 1);

            List<InMemoryEpisodeStore.Stored> eps = h.store.episodes(CAR_A, EVT);
            assertEquals("exactly 1 episode", 1, eps.size());
            assertEquals("per_wheel wins when both forms are available (forms[0] preference)", "per_wheel",
                    eps.get(0).opened.form);
        }
    }

    @Test
    public void carSendingOnly211RunsCarWideForm() throws Exception {
        List<EventRule> rules = EngineHarness.stage1Rules();
        try (EngineHarness h = EngineHarness.start("forms-pref-cw", rules)) {
            feedCarWideMatch(h, CAR_B, 0L);
            List<InMemoryEpisodeStore.Stored> eps = h.store.episodes(CAR_B, EVT);
            assertEquals("exactly 1 episode", 1, eps.size());
            assertEquals("car_wide (only car_wide available)", "car_wide", eps.get(0).opened.form);
        }
    }

    // ── 7. Switch mid-episode ────────────────────────────────────────────────

    /**
     * Open a stale (not-notified) episode under per_wheel. Make per_wheel silent so car_wide
     * is selected. A fresh car_wide match promotes the existing episode (notifiedCount=1,
     * episode form still "per_wheel" — form is fixed at open). Then: a car_wide clear (211 < 140
     * for 300 s) closes it CLEARED; a control where 211 stays hot keeps it OPEN.
     * Catches "promotion only under the episode's own form".
     *
     * Stale match: processing time = carTime + 70 000 (> FRESHNESS_CUTOFF_MS=60 000) → not notified.
     */
    @Test
    public void switchMidEpisodePromotionAndClearUnderOriginalForm() throws Exception {
        List<EventRule> rules = EngineHarness.stage1Rules();
        try (EngineHarness h = EngineHarness.start("forms-midepisode", rules)) {
            final long STALE_OFFSET = 70_000L;  // processingTime = carTime + 70k → stale

            // Open stale per_wheel episode: per-wheel match with processing offset > 60k
            for (int i = 0; i < 4; i++) {
                long ct = i * T;
                h.feed(perWheelReading(CAR_A, ct, 150, 120, 120, 120, 32.0), ct + STALE_OFFSET);
            }
            for (int i = 4; i < 8; i++) {
                long ct = i * T;
                h.feed(perWheelReading(CAR_A, ct, 165, 120, 120, 120, 30.5), ct + STALE_OFFSET);
            }
            h.feed(perWheelReading(CAR_A, 8 * T, 165, 120, 120, 120, 30.5), 8 * T + STALE_OFFSET);

            // Stale episode opened, not notified
            List<InMemoryEpisodeStore.Stored> eps0 = h.store.episodes(CAR_A, EVT);
            assertEquals("stale match opens exactly 1 episode", 1, eps0.size());
            assertFalse("stale episode not yet notified", eps0.get(0).notified);
            assertEquals("episode form fixed at per_wheel", "per_wheel", eps0.get(0).opened.form);

            // Silence per_wheel temps; switch to car_wide via hysteresis
            // Last per-wheel temp at t=8*T=120 000. Need newest > 120 000+90 000=210 000 for unrunnable.
            // Send car_wide only from t=135k; switch at t≈240k (hysteresis: 2 window closes).
            // After the stale match, processing time must continue from at least 8*T+STALE_OFFSET
            // Architect fix: processing time stays monotonic (pt = max(car time + 1, previous pt + 1)); the
            // fresh match's lag is still <= 60 s (55 s at t = 300 s, then shrinking).
            long[] lastPt = {8 * T + STALE_OFFSET};
            java.util.function.LongUnaryOperator mono = want -> { lastPt[0] = Math.max(want, lastPt[0] + 1); return lastPt[0]; };
            for (int i = 9; i < 20; i++) {  // t=135k..285k car_wide-only
                long ct = i * T;
                h.feed(carWideReading(CAR_A, ct, 120, 32.0), mono.applyAsLong(ct + 1));
            }
            // Form is now car_wide (after 2 hysteresis window closes past t=210k)

            // Fresh car_wide match in windows [300k,360k) and [360k,420k), close at t=420k
            for (int i = 20; i < 24; i++) {
                long ct = i * T;
                h.feed(carWideReading(CAR_A, ct, 150, 32.0), mono.applyAsLong(ct + 1));
            }
            for (int i = 24; i < 28; i++) {
                long ct = i * T;
                h.feed(carWideReading(CAR_A, ct, 165, 30.5), mono.applyAsLong(ct + 1));
            }
            h.feed(carWideReading(CAR_A, 28 * T, 165, 30.5), mono.applyAsLong(28 * T + 1));

            // Fresh car_wide match promotes the existing episode
            assertEquals("still exactly 1 episode after promotion", 1,
                    h.store.episodes(CAR_A, EVT).size());
            assertEquals("episode form is per_wheel (fixed at open, not changed by promotion)",
                    "per_wheel", h.store.episodes(CAR_A, EVT).get(0).opened.form);
            assertEquals("exactly 1 notification", 1, h.store.notifiedCount(CAR_A, EVT));

            // Clear: car_wide clear is "signal(211) < 140 for hold_ms=300 000 ms car-time"
            // Form in use for clear = car_wide (the episode's form is per_wheel, which is now NOT
            // runnable; so the engine uses the SELECTED form = car_wide for the clear rule).
            // Send 211=110 (<140) for 300 000 ms of car time: 21 readings at 15 s (the hold starts at the first
            // TRUE reading, as the lifecycle tests pin; architect fix 2026-12-09, E2 report)
            for (int i = 29; i < 50; i++) {
                long ct = i * T;
                h.feed(carWideReading(CAR_A, ct, 110, 32.0), ct + 1);
            }
            // After 300s of clear condition: episode should be CLEARED
            List<InMemoryEpisodeStore.Stored> eps1 = h.store.episodes(CAR_A, EVT);
            assertEquals("1 episode", 1, eps1.size());
            assertEquals("episode CLEARED by car_wide clear rule", Episode.Status.CLEARED,
                    eps1.get(0).status);
        }
    }

    /** Control: 211 stays hot (>=140) → episode remains OPEN (not cleared). */
    @Test
    public void hotCarWideDoesNotClearEpisode() throws Exception {
        List<EventRule> rules = EngineHarness.stage1Rules();
        try (EngineHarness h = EngineHarness.start("forms-noclr", rules)) {
            // Open a fresh per_wheel episode (notified)
            feedPerWheelMatch(h, CAR_A, 0L);
            assertEquals("1 episode", 1, h.store.episodes(CAR_A, EVT).size());

            // Send 211=160 (hot, >=140) for 300s — should NOT satisfy car_wide clear
            for (int i = 9; i < 29; i++) {
                long ct = i * T;
                h.feed(carWideReading(CAR_A, ct, 160, 32.0), ct + 1);
            }
            assertEquals("episode still OPEN (car_wide clear not satisfied)", Episode.Status.OPEN,
                    h.store.episodes(CAR_A, EVT).get(0).status);
        }
    }

    // ── 8. Restart mid-episode ────────────────────────────────────────────────

    /**
     * Episode open under car_wide. restart() (no snapshot). Car keeps sending per_wheel temps
     * AND 211; per_wheel becomes selected after restart. The car_wide clear (211 < 140 for 300 s)
     * closes the episode CLEARED (the rehydrated marker's form is car_wide; car_wide is runnable
     * after restart). Per_wheel temps alone below 140 (211 still hot) must NOT clear it.
     */
    @Test
    public void restartMidEpisodeRehydratesFormForClear() throws Exception {
        List<EventRule> rules = EngineHarness.stage1Rules();
        try (EngineHarness h = EngineHarness.start("forms-restart", rules)) {
            // Open car_wide episode (CAR_B: car_wide car)
            feedCarWideMatch(h, CAR_B, 0L);
            List<InMemoryEpisodeStore.Stored> eps = h.store.episodes(CAR_B, EVT);
            assertEquals("1 car_wide episode open before restart", 1, eps.size());
            assertEquals("car_wide", eps.get(0).opened.form);

            // Restart (no snapshot)
            h.restart();

            // Post-restart: send per_wheel + 211 (both forms runnable; per_wheel preferred)
            // Per_wheel should be selected (RUNNABLE_MIN_READINGS reached after 3 readings)
            long base = 9 * T;
            for (int i = 0; i < 4; i++) {
                long ct = base + i * T;
                h.feed(pressures(CAR_B, ct, 32.0)
                        .put("tire_temp_fl", 120.0).put("tire_temp_fr", 120.0)
                        .put("tire_temp_rl", 120.0).put("tire_temp_rr", 120.0)
                        .put("tire_temp_max", 165.0),   // 211 still "hot" (> 140)
                        ct + 1);
            }
            // Per_wheel is now selected; 211 still hot → 211 clear (car_wide rule) NOT satisfied
            // Send per_wheel temps < 140 alone: should NOT clear the car_wide episode
            for (int i = 4; i < 24; i++) {  // 20 readings = 300 s clear window
                long ct = base + i * T;
                h.feed(pressures(CAR_B, ct, 32.0)
                        .put("tire_temp_fl", 120.0).put("tire_temp_fr", 120.0)
                        .put("tire_temp_rl", 120.0).put("tire_temp_rr", 120.0)
                        .put("tire_temp_max", 165.0),   // 211 stays hot (>=140) → no car_wide clear
                        ct + 1);
            }
            assertEquals("episode NOT cleared by per_wheel temps alone (211 still hot)",
                    Episode.Status.OPEN, h.store.episodes(CAR_B, EVT).get(0).status);

            // Now drop 211 below 140 for 300 s: car_wide clear satisfied → CLEARED
            for (int i = 24; i < 45; i++) {  // 21 readings = 300 s from the first TRUE one
                long ct = base + i * T;
                h.feed(pressures(CAR_B, ct, 32.0)
                        .put("tire_temp_fl", 120.0).put("tire_temp_fr", 120.0)
                        .put("tire_temp_rl", 120.0).put("tire_temp_rr", 120.0)
                        .put("tire_temp_max", 110.0),  // 211 < 140 → car_wide clear condition met
                        ct + 1);
            }
            List<InMemoryEpisodeStore.Stored> eps2 = h.store.episodes(CAR_B, EVT);
            assertEquals("1 episode", 1, eps2.size());
            assertEquals("CLEARED by car_wide clear (rehydrated form=car_wide)", Episode.Status.CLEARED,
                    eps2.get(0).status);
        }
    }

    // ── 9. Coverage reason for car_wide car's per_wheel form ──────────────────

    /**
     * For a car that only sends 211 (car_wide), the per_wheel form has never received its
     * temperature inputs. The per_wheel coverage reason must contain "not received" and must
     * not contain "manifest" (D10: reason is derived from observed data, never from the manifest).
     */
    @Test
    public void carWideCoverageReasonForPerWheelContainsNotReceivedNotManifest() throws Exception {
        List<EventRule> rules = EngineHarness.stage1Rules();
        try (EngineHarness h = EngineHarness.start("forms-cov-reason", rules)) {
            for (int i = 0; i < 20; i++) {
                h.feed(carWideReading(CAR_B, i * T, 120, 32.0), i * T + 1);
            }
            List<EpisodeStore.CoverageItem> writes = h.store.coverageWrites();
            assertFalse("at least one coverage write expected", writes.isEmpty());
            EpisodeStore.CoverageItem last = writes.get(writes.size() - 1);
            EpisodeStore.CoverageItem.FormCoverage pwCov = last.forms.get("per_wheel");
            assertNotNull("per_wheel form must be present in coverage", pwCov);
            assertNotNull("per_wheel coverage reason must not be null", pwCov.reason);
            String reason = pwCov.reason.toLowerCase();
            assertTrue("per_wheel coverage reason must contain 'not received'",
                    reason.contains("not received"));
            assertFalse("per_wheel coverage reason must not contain 'manifest' (D10)",
                    reason.contains("manifest"));
        }
    }
}
