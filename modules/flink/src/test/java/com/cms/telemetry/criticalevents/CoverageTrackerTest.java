// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import org.junit.Test;

import java.util.List;
import java.util.Map;

import static org.junit.Assert.*;

/**
 * Unit tests for {@link CoverageTracker} (spec D9, D12):
 * - Rate-limit boundary (literal times 299 999 / 300 000 ms for COVERAGE_MIN_WRITE_INTERVAL_MS)
 * - Hysteresis: a verdict flap inside 2 window boundaries writes nothing
 * - Reason text: NOT_RECEIVED contains "not received", TOO_SLOW contains "median interval", neither contains "manifest"
 */
public class CoverageTrackerTest {

    private static final long INTERVAL = CriticalEventEngine.COVERAGE_MIN_WRITE_INTERVAL_MS; // 300_000
    private static final long WINDOW_MS = 60_000L;
    private static final int HYSTERESIS = CriticalEventEngine.SELECTION_HYSTERESIS_WINDOWS; // 2

    // ── Helpers ───────────────────────────────────────────────────────────────

    /** Build a CarSignals with n identical readings at t=0,15s,30s,... for each signal in form. */
    private static CarSignals buildCs(EventRule.Form form, int nReadings, long lastCarMs, long medianIntervalMs) {
        CarSignals cs = new CarSignals();
        CriticalEventEvaluator.trackForm(form, cs);
        for (EventRule.Input inp : form.inputs) {
            // Insert n readings spaced by medianIntervalMs
            for (int i = 0; i < nReadings; i++) {
                long ct = lastCarMs - (nReadings - 1 - i) * medianIntervalMs;
                cs.apply(inp.signalId, ct, 10.0); // value=10, always valid
            }
        }
        return cs;
    }

    /** Call tracker.update with simple per-form state (all RUNNABLE). */
    private EpisodeStore.CoverageItem updateRunnable(CoverageTracker tracker, EventRule rule,
                                                      String selectedForm, long carTime, long nowMs) {
        Map<String, CarSignals> formSigs = new java.util.LinkedHashMap<>();
        for (EventRule.Form form : rule.forms) {
            // 5 readings at 15s intervals, all within silence window
            formSigs.put(form.name, buildCs(form, 5, carTime, 15_000L));
        }
        return tracker.update("V1", rule.eventId, rule.ruleVersion,
                rule.forms, formSigs, selectedForm, carTime, carTime, nowMs);
    }

    private static List<EventRule> stage1Rules() {
        return EngineHarness.stage1Rules();
    }

    private static EventRule tireOverheatRule() {
        for (EventRule r : stage1Rules()) {
            if (TestCatalog.EVT_TIRE_OVERHEAT.equals(r.eventId)) return r;
        }
        throw new IllegalStateException("rule not found");
    }

    // ── 1. Rate-limit boundary: 299 999 ms since last write → still deferred ──

    @Test
    public void rateLimitAt299999ms_nothingWritten() {
        CoverageTracker tracker = new CoverageTracker();
        EventRule rule = tireOverheatRule();
        Map<String, CarSignals> emptyFormSigs = new java.util.LinkedHashMap<>();
        for (EventRule.Form form : rule.forms) {
            emptyFormSigs.put(form.name, new CarSignals());
        }

        // Advance hysteresis for null-verdict (no form runnable) → first write at nowMs=1
        // Windows 0→1→2 trigger count=2
        for (int w = 0; w <= HYSTERESIS; w++) {
            long ct = w * WINDOW_MS;
            tracker.update("V1", rule.eventId, rule.ruleVersion,
                    rule.forms, emptyFormSigs, null, ct, ct, 1L + w);
        }
        // first write happened at nowMs ≈ 1+HYSTERESIS = 3; lastWriteMs ≈ 3

        // Now advance time to firstWrite + INTERVAL - 1 and try another verdict change
        // Use per_wheel runnable as the new verdict
        Map<String, CarSignals> runnableFormSigs = new java.util.LinkedHashMap<>();
        for (EventRule.Form form : rule.forms) {
            runnableFormSigs.put(form.name, buildCs(form, 5, 500_000L, 15_000L));
        }
        // Trigger hysteresis for per_wheel over 2 window boundaries, all within the interval
        // nowMs stays below (lastWriteMs + INTERVAL - 1)
        long lastWriteMs = 1L + HYSTERESIS; // ≈ 3
        long windowBase = (HYSTERESIS + 2) * WINDOW_MS;
        EpisodeStore.CoverageItem result = null;
        for (int w = 0; w <= HYSTERESIS; w++) {
            long ct = windowBase + w * WINDOW_MS;
            long now = lastWriteMs + w; // still well below lastWriteMs + INTERVAL
            result = tracker.update("V1", rule.eventId, rule.ruleVersion,
                    rule.forms, runnableFormSigs, "per_wheel", ct, ct, now);
        }
        // The new verdict was confirmed but the interval hasn't elapsed → deferred item, no write yet
        // Now probe: send one more record at lastWriteMs + INTERVAL - 1 (still not elapsed)
        long nowAt299999 = lastWriteMs + INTERVAL - 1; // = 3 + 300_000 - 1 = 300_002
        // No verdict change: same per_wheel runnable
        EpisodeStore.CoverageItem probe = tracker.update("V1", rule.eventId, rule.ruleVersion,
                rule.forms, runnableFormSigs, "per_wheel",
                windowBase + (HYSTERESIS + 1) * WINDOW_MS,
                windowBase + (HYSTERESIS + 1) * WINDOW_MS,
                nowAt299999);
        assertNull("at (lastWriteMs + INTERVAL - 1), deferred item not yet released", probe);
    }

    // ── 2. Rate-limit boundary: exactly 300 000 ms since last write → writes ──

    @Test
    public void rateLimitAt300000ms_writes() {
        CoverageTracker tracker = new CoverageTracker();
        EventRule rule = tireOverheatRule();
        Map<String, CarSignals> emptyFormSigs = new java.util.LinkedHashMap<>();
        for (EventRule.Form form : rule.forms) {
            emptyFormSigs.put(form.name, new CarSignals());
        }

        // First write: null verdict at nowMs ≈ 1+HYSTERESIS
        for (int w = 0; w <= HYSTERESIS; w++) {
            long ct = w * WINDOW_MS;
            tracker.update("V1", rule.eventId, rule.ruleVersion,
                    rule.forms, emptyFormSigs, null, ct, ct, 1L + w);
        }
        long lastWriteMs = 1L + HYSTERESIS; // ≈ 3

        // Second verdict: per_wheel runnable, confirmed with hysteresis at nowMs well below interval
        Map<String, CarSignals> runnableFormSigs = new java.util.LinkedHashMap<>();
        for (EventRule.Form form : rule.forms) {
            runnableFormSigs.put(form.name, buildCs(form, 5, 500_000L, 15_000L));
        }
        long windowBase = (HYSTERESIS + 2) * WINDOW_MS;
        for (int w = 0; w <= HYSTERESIS; w++) {
            long ct = windowBase + w * WINDOW_MS;
            tracker.update("V1", rule.eventId, rule.ruleVersion,
                    rule.forms, runnableFormSigs, "per_wheel", ct, ct, lastWriteMs + w);
        }
        // Deferred item now queued. Flush it at exactly lastWriteMs + INTERVAL
        long nowAt300000 = lastWriteMs + INTERVAL; // = 3 + 300_000 = 300_003
        EpisodeStore.CoverageItem result = tracker.update("V1", rule.eventId, rule.ruleVersion,
                rule.forms, runnableFormSigs, "per_wheel",
                windowBase + (HYSTERESIS + 1) * WINDOW_MS,
                windowBase + (HYSTERESIS + 1) * WINDOW_MS,
                nowAt300000);
        assertNotNull("at exactly (lastWriteMs + INTERVAL), deferred item is released", result);
        assertEquals("released item has per_wheel as formInUse", "per_wheel", result.formInUse);
    }

    // ── 3. Hysteresis: verdict flaps within 1 window boundary → no write ─────

    @Test
    public void hysteresis_flap_writesNothing() {
        CoverageTracker tracker = new CoverageTracker();
        EventRule rule = tireOverheatRule();

        // Establish per_wheel coverage (2 windows → first write)
        for (int w = 0; w <= HYSTERESIS; w++) {
            long ct = w * WINDOW_MS;
            updateRunnable(tracker, rule, "per_wheel", ct, ct + 1);
        }

        // Flap: switch to null for < 2 window boundaries, then back to per_wheel
        // This flap should NOT produce a write (hysteresis not satisfied for null→per_wheel either)
        Map<String, CarSignals> emptyFormSigs = new java.util.LinkedHashMap<>();
        for (EventRule.Form form : rule.forms) {
            emptyFormSigs.put(form.name, new CarSignals());
        }

        long baseCar = (HYSTERESIS + 2) * WINDOW_MS;

        // 1 window boundary of null (less than HYSTERESIS=2 required for switch)
        EpisodeStore.CoverageItem r1 = null;
        for (int w = 0; w < HYSTERESIS; w++) { // only 1 boundary change (w=0: start, w=1: boundary 1)
            long ct = baseCar + w * WINDOW_MS;
            r1 = tracker.update("V1", rule.eventId, rule.ruleVersion,
                    rule.forms, emptyFormSigs, null, ct, ct, ct + 1);
        }
        assertNull("flap of only 1 window boundary should not write (hysteresis=2 required)", r1);

        // Switch back to per_wheel before 2nd boundary — still no write since neither direction completed
        Map<String, CarSignals> runnableFormSigs = new java.util.LinkedHashMap<>();
        for (EventRule.Form form : rule.forms) {
            runnableFormSigs.put(form.name, buildCs(form, 5, baseCar + WINDOW_MS, 15_000L));
        }
        EpisodeStore.CoverageItem r2 = tracker.update("V1", rule.eventId, rule.ruleVersion,
                rule.forms, runnableFormSigs, "per_wheel", baseCar + WINDOW_MS + 1, baseCar + WINDOW_MS + 1,
                baseCar + WINDOW_MS + 2);
        assertNull("switching back before 2 window boundaries produces no additional write", r2);
    }

    // ── 4. NOT_RECEIVED reason text ───────────────────────────────────────────

    @Test
    public void notReceived_reasonText_containsNotReceivedNotManifest() {
        EventRule rule = tireOverheatRule();
        // per_wheel form with no readings
        EventRule.Form perWheelForm = null;
        for (EventRule.Form f : rule.forms) {
            if ("per_wheel".equals(f.name)) { perWheelForm = f; break; }
        }
        assertNotNull(perWheelForm);

        CoverageTracker.FormVerdictResult fvr = CoverageTracker.computeFormVerdict(
                perWheelForm, new CarSignals(), 100_000L);

        assertEquals("form with no readings should be NOT_RECEIVED",
                EpisodeStore.CoverageItem.FormState.NOT_RECEIVED, fvr.state);
        assertNotNull("NOT_RECEIVED reason must not be null", fvr.reason);
        assertTrue("NOT_RECEIVED reason must contain 'not received'",
                fvr.reason.toLowerCase().contains("not received"));
        assertFalse("NOT_RECEIVED reason must not contain 'manifest'",
                fvr.reason.toLowerCase().contains("manifest"));
    }

    // ── 5. TOO_SLOW reason text ───────────────────────────────────────────────

    @Test
    public void tooSlow_reasonText_containsMedianInterval() {
        EventRule rule = tireOverheatRule();
        EventRule.Form carWideForm = null;
        for (EventRule.Form f : rule.forms) {
            if ("car_wide".equals(f.name)) { carWideForm = f; break; }
        }
        assertNotNull(carWideForm);

        // 5 readings at SLOW interval (> maxIntervalMs=30000, e.g., 45s), all within silence window
        EventRule.Input firstInput = carWideForm.inputs.get(0); // signal 211
        long slowInterval = firstInput.maxIntervalMs + 15_000L; // 45_000 ms > 30_000
        CarSignals cs = buildCs(carWideForm, 5, 500_000L, slowInterval);

        CoverageTracker.FormVerdictResult fvr = CoverageTracker.computeFormVerdict(
                carWideForm, cs, 500_000L);

        assertEquals("slow median interval → TOO_SLOW",
                EpisodeStore.CoverageItem.FormState.TOO_SLOW, fvr.state);
        assertNotNull("TOO_SLOW reason must not be null", fvr.reason);
        assertTrue("TOO_SLOW reason must contain 'median interval'",
                fvr.reason.toLowerCase().contains("median interval"));
        assertFalse("TOO_SLOW reason must not contain 'manifest'",
                fvr.reason.toLowerCase().contains("manifest"));
    }

    // ── 6. RUNNABLE reason is null ────────────────────────────────────────────

    @Test
    public void runnable_reasonIsNull() {
        EventRule rule = tireOverheatRule();
        EventRule.Form carWideForm = null;
        for (EventRule.Form f : rule.forms) {
            if ("car_wide".equals(f.name)) { carWideForm = f; break; }
        }
        assertNotNull(carWideForm);

        // 5 readings at exactly maxIntervalMs (within threshold)
        long maxInterval = carWideForm.inputs.get(0).maxIntervalMs; // 30_000
        CarSignals cs = buildCs(carWideForm, 5, 500_000L, maxInterval);

        CoverageTracker.FormVerdictResult fvr = CoverageTracker.computeFormVerdict(
                carWideForm, cs, 500_000L);

        assertEquals("form with good readings should be RUNNABLE",
                EpisodeStore.CoverageItem.FormState.RUNNABLE, fvr.state);
        assertNull("RUNNABLE reason must be null", fvr.reason);
    }

    // ── NOT_APPLICABLE (stage 2, D5): powertrain gate failed ──────────────────

    @Test
    public void notApplicable_everyFormNotApplicable_withReason() {
        CoverageTracker tracker = new CoverageTracker();
        EventRule rule = tireOverheatRule();
        EpisodeStore.CoverageItem item = tracker.notApplicable("V1", rule, "powertrain EV", 1_000L);
        assertNotNull("first NOT_APPLICABLE is written", item);
        assertEquals("V1", item.vehicleId);
        assertEquals(rule.eventId, item.eventId);
        assertEquals(rule.ruleVersion, item.ruleVersion);
        assertNull("no form in use", item.formInUse);
        assertEquals(rule.forms.size(), item.forms.size());
        for (EventRule.Form f : rule.forms) {
            EpisodeStore.CoverageItem.FormCoverage fc = item.forms.get(f.name);
            assertNotNull(f.name, fc);
            assertEquals("NOT_APPLICABLE", fc.state.name());
            assertEquals("powertrain EV", fc.reason);
        }
    }

    @Test
    public void notApplicable_unchanged_notRewritten() {
        CoverageTracker tracker = new CoverageTracker();
        EventRule rule = tireOverheatRule();
        assertNotNull(tracker.notApplicable("V1", rule, "powertrain EV", 1_000L));
        assertNull(tracker.notApplicable("V1", rule, "powertrain EV", 2_000L));
        assertNull(tracker.notApplicable("V1", rule, "powertrain EV", 1_000L + 300_000L));
    }

    @Test
    public void notApplicable_throttledToOncePer5Min() {
        CoverageTracker tracker = new CoverageTracker();
        EventRule rule = tireOverheatRule();
        Map<String, CarSignals> emptyFormSigs = new java.util.LinkedHashMap<>();
        for (EventRule.Form form : rule.forms) emptyFormSigs.put(form.name, new CarSignals());
        // First write via update(): null verdict confirmed at nowMs = 1 + HYSTERESIS
        EpisodeStore.CoverageItem first = null;
        for (int w = 0; w <= HYSTERESIS; w++) {
            long ct = w * WINDOW_MS;
            EpisodeStore.CoverageItem r = tracker.update("V1", rule.eventId, rule.ruleVersion,
                    rule.forms, emptyFormSigs, null, ct, ct, 1L + w);
            if (r != null) first = r;
        }
        assertNotNull(first);
        long lastWriteMs = 1L + HYSTERESIS;
        assertNull("inside 300 000 ms: deferred",
                tracker.notApplicable("V1", rule, "powertrain EV", lastWriteMs + 299_999L));
        EpisodeStore.CoverageItem released =
                tracker.notApplicable("V1", rule, "powertrain EV", lastWriteMs + 300_000L);
        assertNotNull("at 300 000 ms: written", released);
        assertEquals("NOT_APPLICABLE", released.forms.values().iterator().next().state.name());
    }

    @Test
    public void notApplicable_stateRoundTripsThroughEnumName() {
        assertEquals(EpisodeStore.CoverageItem.FormState.NOT_APPLICABLE,
                EpisodeStore.CoverageItem.FormState.valueOf("NOT_APPLICABLE"));
    }
}
