// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
/*
 * Per-template status derivation for FWE Last Known State.
 *
 * Implements spec .kiro/specs/2026-12-01-fwe-last-known-state § D6 step 4.
 * No clock reads, no I/O.  Called from the CampaignSyncProcessor check-in
 * handler (T3.2b) after StateTemplateSync.plan().
 *
 * Uses:
 *   CheckinReconciler.reconcile  — reused unchanged from stage 1
 *   StateTemplateSync.Plan       — planner output consumed by this class
 */
package com.cms.telemetry;

import java.util.ArrayList;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeSet;

/**
 * Pure status derivation for Last Known State state templates.
 *
 * <p>Derives per-template {@link CheckinReconciler.CarState} from a completed
 * {@link StateTemplateSync.Plan} and a car's check-in documents.  Reuses
 * {@link CheckinReconciler#reconcile} unchanged (spec § D6 step 4).
 *
 * <h3>Contract</h3>
 * <ul>
 *   <li>Every template in {@code plan.kept} produces a {@link Result} entry.
 *       The {@code HEALTHY} status requires both the template's sync ID
 *       <em>and</em> the manifest it was sent with in the check-in documents.
 *   <li>The manifest passed to {@code reconcile} is taken from
 *       {@code plan.next.sent.get(syncId).manifest}; when that entry is absent
 *       (the template has not yet been sent or the sent-map entry was evicted),
 *       {@code manifestSyncId} is used as the fallback.
 *   <li>Every template in {@code plan.notSent} produces a {@link Result} with
 *       status {@code NOT_SENT} and its reason from {@code plan.notSent}.
 *   <li>{@code Result.undecodableSignals} is a sorted, de-duplicated list of
 *       the template's signal IDs that are absent from {@code decodableSignalIds}.
 *       Always empty for {@code NOT_SENT} templates (signal list unavailable
 *       from the plan after capping).
 * </ul>
 */
public final class StateTemplateStatus {

    private StateTemplateStatus() {}

    // ── Result type ──────────────────────────────────────────────────────────

    /**
     * Status result for one (car, template) pair.
     *
     * <p>Produced by {@link #derive}; consumed by T3.2b (the guarded call in
     * {@code CampaignSyncProcessor}) to decide whether to write a status item
     * and by T4.2 (the UI pure status derivation).
     */
    public static final class Result {
        /** Reconciled car state (status, held sync ID, since-timestamp, reason). */
        public final CheckinReconciler.CarState state;
        /**
         * {@code true} when the status, held sync ID, or reason differ from
         * {@code previousByName.get(name)}, or when no previous state existed.
         * Drives the "write on change" logic in T3.2b.
         */
        public final boolean changed;
        /**
         * Sorted, de-duplicated signal IDs the car cannot decode (not present in
         * {@code decodableSignalIds}).  Always empty for {@code NOT_SENT} templates.
         */
        public final List<Integer> undecodableSignals;

        public Result(CheckinReconciler.CarState state, boolean changed,
                      List<Integer> undecodableSignals) {
            this.state             = state;
            this.changed           = changed;
            this.undecodableSignals =
                    Collections.unmodifiableList(new ArrayList<>(undecodableSignals));
        }
    }

    // ── Public API ───────────────────────────────────────────────────────────

    /**
     * Derive per-template status for one car.
     *
     * <p>Implements spec § D6 step 4: for each kept template calls
     * {@link CheckinReconciler#reconcile} with base name {@code "lks:" + name},
     * the kept template's sync ID, and the manifest that ID was sent with.
     * For each not-sent template produces {@code NOT_SENT} directly.
     *
     * <p>This method is pure: it reads no clocks and performs no I/O.
     *
     * @param plan                        completed sync plan from {@link StateTemplateSync#plan}
     * @param checkinDocs                 document IDs from the car's FWE check-in
     * @param manifestSyncId              decoder-manifest sync ID CMS is currently sending to this car;
     *                                    used as the fallback manifest when the sent-map entry for a
     *                                    template's sync ID is absent
     * @param decodableSignalIds          signal IDs the car's current manifest can decode;
     *                                    any template signal absent from this set is listed
     *                                    in {@link Result#undecodableSignals}
     * @param previousByName              previous {@link CheckinReconciler.CarState} by template name;
     *                                    {@code null} values and absent keys are treated as first observation
     * @param checkinsSinceFirstSentByName check-ins received since the last publish to this car,
     *                                    per template name; absent entries default to 0
     * @param now                         current epoch-ms (injected; never read from the system clock)
     * @return unmodifiable map from template name to {@link Result}, covering
     *         every entry in {@code plan.kept} and every entry in {@code plan.notSent}
     */
    public static Map<String, Result> derive(
            StateTemplateSync.Plan plan,
            Set<String> checkinDocs,
            String manifestSyncId,
            Set<Integer> decodableSignalIds,
            Map<String, CheckinReconciler.CarState> previousByName,
            Map<String, Integer> checkinsSinceFirstSentByName,
            long now) {

        Map<String, Result> results = new LinkedHashMap<>();

        // ── Kept templates ───────────────────────────────────────────────────
        for (StateTemplateSync.Desired d : plan.kept) {
            String name   = d.name;
            String syncId = plan.syncIdByName.get(name);

            // The manifest to test for HEALTHY is the one that was recorded when
            // this sync ID was sent to the car.  Fall back to the current manifest
            // when the sent-map entry is absent (not yet sent, or evicted by TTL).
            StateTemplateSync.SentEntry sentEntry = plan.next.sent.get(syncId);
            String sentManifest = (sentEntry != null) ? sentEntry.manifest : manifestSyncId;

            CheckinReconciler.CarState  previous     = previousByName.get(name);
            int checkinsSince = checkinsSinceFirstSentByName.getOrDefault(name, 0);

            CheckinReconciler.ReconcileResult rr = CheckinReconciler.reconcile(
                    checkinDocs,
                    sentManifest,
                    "lks:" + name,
                    syncId,
                    null,
                    previous,
                    checkinsSince,
                    now);

            List<Integer> undecodable = computeUndecodable(d.signalIds, decodableSignalIds);
            results.put(name, new Result(rr.state, rr.changed, undecodable));
        }

        // ── Not-sent templates ───────────────────────────────────────────────
        for (Map.Entry<String, String> e : plan.notSent.entrySet()) {
            String name   = e.getKey();
            String reason = e.getValue();

            CheckinReconciler.CarState previous = previousByName.get(name);

            // currentSchemeSyncId = null: the template was never sent (capped), so the
            // reconciler can still record an OUTDATED held ID when the car holds a stale
            // version, but the NOT_SENT branch fires first (notSentReason != null).
            CheckinReconciler.ReconcileResult rr = CheckinReconciler.reconcile(
                    checkinDocs,
                    manifestSyncId,
                    "lks:" + name,
                    null,
                    reason,
                    previous,
                    0,
                    now);

            // Signal list is unavailable after capping; undecodable list is empty.
            results.put(name, new Result(rr.state, rr.changed, Collections.emptyList()));
        }

        return Collections.unmodifiableMap(results);
    }

    // ── Internal helpers ──────────────────────────────────────────────────────

    /**
     * Returns a sorted, de-duplicated list of signal IDs from {@code signalIds}
     * that are absent from {@code decodableSignalIds}.
     *
     * <p>Uses {@link Integer#compareUnsigned} for ordering, matching the
     * normalisation order in {@link StateTemplateSyncIds#normalizeSignalIds}.
     */
    private static List<Integer> computeUndecodable(List<Integer> signalIds,
                                                      Set<Integer> decodableSignalIds) {
        // TreeSet with unsigned comparator: sorts and de-dups in one pass.
        TreeSet<Integer> undecodableSet = new TreeSet<>(Integer::compareUnsigned);
        for (int sigId : signalIds) {
            if (!decodableSignalIds.contains(sigId)) {
                undecodableSet.add(sigId);
            }
        }
        return new ArrayList<>(undecodableSet);
    }
}
