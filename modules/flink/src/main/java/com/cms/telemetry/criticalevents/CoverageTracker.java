// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import java.io.Serializable;
import java.util.*;

/**
 * Tracks input coverage per {@code (vehicleId, eventId)} (spec D9, D12).
 * <p>Kept in keyed state inside {@link CriticalEventEngine.RuleState}. Pure Java, Serializable.
 *
 * <p>Called once per record after form selection. Computes per-form coverage verdicts
 * (RUNNABLE / TOO_SLOW / NOT_RECEIVED) and returns a {@link EpisodeStore.CoverageItem} when the
 * verdict changes (after two consecutive 60 s car-time window boundaries on the new side), subject
 * to at most one write per {@link CriticalEventEngine#COVERAGE_MIN_WRITE_INTERVAL_MS}.
 * A change inside the interval is deferred and written on the first record after the interval passes.
 */
public final class CoverageTracker implements Serializable {
    private static final long serialVersionUID = 1L;

    // Last written verdict (sentinel values so first real record triggers a write)
    private String lastWrittenFormInUse = "__unset__";
    private Map<String, EpisodeStore.CoverageItem.FormState> lastWrittenStates = null;

    // Hysteresis: candidate new verdict and how many window boundaries it has held
    private String candidateFormInUse;
    private Map<String, EpisodeStore.CoverageItem.FormState> candidateStates;
    private int candidateWindowCount;
    private long candidateLastWindow;

    // Rate-limit: processing-time of last write; pending deferred item
    private long lastWriteMs = -CriticalEventEngine.COVERAGE_MIN_WRITE_INTERVAL_MS;
    private EpisodeStore.CoverageItem deferredItem = null;

    private static final long WINDOW_MS = 60_000L;
    private static final int HYSTERESIS_WINDOWS = 2;

    // ── Public API ────────────────────────────────────────────────────────────

    /**
     * Called on every record. Returns a {@link EpisodeStore.CoverageItem} or null.
     *
     * @param vehicleId     vehicle key
     * @param eventId       event ID
     * @param ruleVersion   current rule version
     * @param forms         form list (in preference order)
     * @param formSignals   form-name → CarSignals (from engine RuleState)
     * @param selectedForm  currently selected form (null if none)
     * @param newestCarMs   newest car time (for silence check)
     * @param recordCarTime this record's car time (for window boundary counting)
     * @param nowMs         processing time (for rate limiting)
     */
    public EpisodeStore.CoverageItem update(
            String vehicleId, String eventId, int ruleVersion,
            List<EventRule.Form> forms, Map<String, CarSignals> formSignals,
            String selectedForm, long newestCarMs, long recordCarTime, long nowMs) {

        // 1. Compute per-form states and build FormCoverage map
        Map<String, EpisodeStore.CoverageItem.FormState> currentStates = new LinkedHashMap<>();
        Map<String, EpisodeStore.CoverageItem.FormCoverage> coverages = new LinkedHashMap<>();

        for (EventRule.Form form : forms) {
            CarSignals cs = formSignals.get(form.name);
            FormVerdictResult fvr = computeFormVerdict(form, cs, newestCarMs);
            currentStates.put(form.name, fvr.state);
            coverages.put(form.name, new EpisodeStore.CoverageItem.FormCoverage(
                    fvr.state, fvr.reason, fvr.lastSeenAtCarMs, fvr.medianIntervalMs));
        }

        // 2. Check if verdict (formInUse + all form states) differs from last written/deferred
        // If a deferred item exists, compare against it (not the last written) to allow flush
        String refFormInUse = deferredItem != null ? deferredItem.formInUse : lastWrittenFormInUse;
        Map<String, EpisodeStore.CoverageItem.FormState> refStates =
                deferredItem != null ? extractStates(deferredItem) : lastWrittenStates;
        boolean verdictChanged = !Objects.equals(selectedForm, refFormInUse)
                || !currentStates.equals(refStates);

        if (!verdictChanged) {
            // No change; flush deferred if interval has passed
            if (deferredItem != null
                    && nowMs - lastWriteMs >= CriticalEventEngine.COVERAGE_MIN_WRITE_INTERVAL_MS) {
                EpisodeStore.CoverageItem item = deferredItem;
                deferredItem = null;
                lastWriteMs = nowMs;
                lastWrittenFormInUse = item.formInUse;
                lastWrittenStates = extractStates(item);
                return item;
            }
            return null;
        }

        // 3. Hysteresis: does this record confirm the candidate?
        long curWindow = Math.floorDiv(recordCarTime, WINDOW_MS);

        if (!Objects.equals(selectedForm, candidateFormInUse)
                || !currentStates.equals(candidateStates)) {
            // New candidate
            candidateFormInUse = selectedForm;
            candidateStates = new LinkedHashMap<>(currentStates);
            candidateWindowCount = 0;
            candidateLastWindow = curWindow;
        } else if (curWindow != candidateLastWindow) {
            candidateWindowCount++;
            candidateLastWindow = curWindow;
        }

        if (candidateWindowCount < HYSTERESIS_WINDOWS) {
            return null; // not enough hysteresis yet
        }

        // 4. Verdict confirmed; build item
        EpisodeStore.CoverageItem item = new EpisodeStore.CoverageItem(
                vehicleId, eventId, ruleVersion, selectedForm, coverages, nowMs);

        // Reset candidate (verdict committed)
        candidateFormInUse = null;
        candidateStates = null;
        candidateWindowCount = 0;

        // 5. Rate limit
        if (nowMs - lastWriteMs < CriticalEventEngine.COVERAGE_MIN_WRITE_INTERVAL_MS) {
            deferredItem = item;
            return null;
        }

        lastWriteMs = nowMs;
        lastWrittenFormInUse = selectedForm;
        lastWrittenStates = new LinkedHashMap<>(currentStates);
        deferredItem = null;
        return item;
    }

    /**
     * The rule does not apply to this car (stage 2 powertrain gate, D5): every form is
     * {@code NOT_APPLICABLE} with {@code reason} (e.g. {@code "powertrain EV"}), no form in use.
     * Written once per verdict change, at most one write per
     * {@link CriticalEventEngine#COVERAGE_MIN_WRITE_INTERVAL_MS} (same throttle as {@link #update}):
     * a change inside the interval is deferred and returned by the first call after it passes.
     * No hysteresis: the gate is a car property, not a flapping signal.
     *
     * @return the item to write, or null
     */
    public EpisodeStore.CoverageItem notApplicable(String vehicleId, EventRule rule, String reason, long nowMs) {
        Map<String, EpisodeStore.CoverageItem.FormState> states = new LinkedHashMap<>();
        Map<String, EpisodeStore.CoverageItem.FormCoverage> coverages = new LinkedHashMap<>();
        for (EventRule.Form form : rule.forms) {
            states.put(form.name, EpisodeStore.CoverageItem.FormState.NOT_APPLICABLE);
            coverages.put(form.name, new EpisodeStore.CoverageItem.FormCoverage(
                    EpisodeStore.CoverageItem.FormState.NOT_APPLICABLE, reason,
                    Collections.emptyMap(), Collections.emptyMap()));
        }

        // Already written and nothing pending: nothing to do.
        if (deferredItem == null && lastWrittenFormInUse == null && states.equals(lastWrittenStates)) {
            return null;
        }

        candidateFormInUse = null;
        candidateStates = null;
        candidateWindowCount = 0;

        EpisodeStore.CoverageItem item = new EpisodeStore.CoverageItem(
                vehicleId, rule.eventId, rule.ruleVersion, null, coverages, nowMs);
        if (nowMs - lastWriteMs < CriticalEventEngine.COVERAGE_MIN_WRITE_INTERVAL_MS) {
            deferredItem = item;
            return null;
        }
        lastWriteMs = nowMs;
        lastWrittenFormInUse = null;
        lastWrittenStates = states;
        deferredItem = null;
        return item;
    }

    // ── Package-visible helpers (for unit tests) ───────────────────────────────

    /** Compute the coverage verdict for one form. Package-visible for unit testing. */
    static FormVerdictResult computeFormVerdict(EventRule.Form form, CarSignals cs, long newestCarMs) {
        Map<Integer, Long> lastSeenMap = new LinkedHashMap<>();
        Map<Integer, Long> medianMap = new LinkedHashMap<>();

        if (cs != null) {
            for (EventRule.Input inp : form.inputs) {
                long ls = cs.lastSeenCarMs(inp.signalId);
                if (ls >= 0) lastSeenMap.put(inp.signalId, ls);
                long med = cs.medianIntervalMs(inp.signalId);
                if (med >= 0) medianMap.put(inp.signalId, med);
            }
        }

        // Find the worst state across inputs
        EpisodeStore.CoverageItem.FormState worstState = EpisodeStore.CoverageItem.FormState.RUNNABLE;
        String worstReason = null;

        for (EventRule.Input inp : form.inputs) {
            int count = cs == null ? 0 : cs.readingCount(inp.signalId);
            long lastSeen = cs == null ? -1L : cs.lastSeenCarMs(inp.signalId);
            long median = cs == null ? -1L : cs.medianIntervalMs(inp.signalId);

            EpisodeStore.CoverageItem.FormState state;
            String reason;

            if (count < CriticalEventEngine.RUNNABLE_MIN_READINGS
                    || lastSeen < 0
                    || (newestCarMs - lastSeen
                            > (long) CriticalEventEngine.RUNNABLE_SILENCE_FACTOR * inp.maxIntervalMs)) {
                state = EpisodeStore.CoverageItem.FormState.NOT_RECEIVED;
                long silenceSec =
                        (CriticalEventEngine.RUNNABLE_SILENCE_FACTOR * inp.maxIntervalMs) / 1000L;
                reason = "not received in the last " + silenceSec + " s";
            } else if (median > inp.maxIntervalMs) {
                state = EpisodeStore.CoverageItem.FormState.TOO_SLOW;
                reason = "median interval " + median + " ms > max_interval_ms " + inp.maxIntervalMs;
            } else {
                state = EpisodeStore.CoverageItem.FormState.RUNNABLE;
                reason = null;
            }

            // NOT_RECEIVED > TOO_SLOW > RUNNABLE
            if (state == EpisodeStore.CoverageItem.FormState.NOT_RECEIVED) {
                worstState = state;
                worstReason = reason;
                break; // can't get worse
            } else if (state == EpisodeStore.CoverageItem.FormState.TOO_SLOW
                    && worstState == EpisodeStore.CoverageItem.FormState.RUNNABLE) {
                worstState = state;
                worstReason = reason;
            }
        }

        return new FormVerdictResult(worstState, worstReason, lastSeenMap, medianMap);
    }

    /** Verdict result for one form. Package-visible for unit testing. */
    static final class FormVerdictResult {
        final EpisodeStore.CoverageItem.FormState state;
        final String reason;
        final Map<Integer, Long> lastSeenAtCarMs;
        final Map<Integer, Long> medianIntervalMs;

        FormVerdictResult(EpisodeStore.CoverageItem.FormState state, String reason,
                          Map<Integer, Long> lastSeenAtCarMs, Map<Integer, Long> medianIntervalMs) {
            this.state = state;
            this.reason = reason;
            this.lastSeenAtCarMs = lastSeenAtCarMs;
            this.medianIntervalMs = medianIntervalMs;
        }
    }

    /** Extract form-name → FormState from a CoverageItem (for lastWrittenStates comparison). */
    private static Map<String, EpisodeStore.CoverageItem.FormState> extractStates(
            EpisodeStore.CoverageItem item) {
        Map<String, EpisodeStore.CoverageItem.FormState> m = new LinkedHashMap<>();
        for (Map.Entry<String, EpisodeStore.CoverageItem.FormCoverage> e : item.forms.entrySet()) {
            m.put(e.getKey(), e.getValue().state);
        }
        return m;
    }
}
