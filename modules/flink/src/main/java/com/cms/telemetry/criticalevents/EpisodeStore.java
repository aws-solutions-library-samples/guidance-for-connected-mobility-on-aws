// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import java.io.Serializable;
import java.util.List;
import java.util.Map;

/**
 * Durable episode truth in {@code cms-{stage}-critical-events} (spec D5, D6). Keyed state is a cache; this is the
 * truth. {@code DynamoEpisodeStore} (T3.2) implements it with retries and backoff inside each call; after retries
 * are exhausted a call throws {@link EpisodeStoreException} and the engine counts {@code CriticalEventWriteFailures}
 * and retries on the car's next matching reading (the marker makes the retry safe). Tests use an in-memory fake
 * with the same conditions.
 */
public interface EpisodeStore {

    /** Creates stores inside the task manager (DynamoDB clients aren't serializable). */
    interface Factory extends Serializable {
        EpisodeStore create();
    }

    /** One {@code OPEN#<eventId>} marker item (spec D5). */
    final class Marker implements Serializable {
        private static final long serialVersionUID = 1L;
        public final String vehicleId;
        public final String eventId;
        public final String episodeKey;
        public final Episode.Status status;
        public final boolean notified;
        public final long expiresAtMs;
        public final String form;
        public final long openedAtCarMs;
        public final int ruleVersion;
        /**
         * Geofencing (T4.1b): the marker's {@link Episode#attributes} read back ({@code eventId}, {@code geofenceId},
         * {@code family}, {@code delivery}, {@code addressee}, {@code severity}, {@code fenceVersion}, ...). Never
         * null; empty for stage 1/2 markers.
         */
        public final java.util.Map<String, Object> attributes;

        public Marker(String vehicleId, String eventId, String episodeKey, Episode.Status status, boolean notified,
                      long expiresAtMs, String form, long openedAtCarMs, int ruleVersion) {
            this(vehicleId, eventId, episodeKey, status, notified, expiresAtMs, form, openedAtCarMs, ruleVersion,
                    null);
        }

        /** Geofencing constructor (T4.1b): adds {@link #attributes} (null → empty). */
        public Marker(String vehicleId, String eventId, String episodeKey, Episode.Status status, boolean notified,
                      long expiresAtMs, String form, long openedAtCarMs, int ruleVersion,
                      java.util.Map<String, Object> attributes) {
            this.attributes = attributes == null ? new java.util.LinkedHashMap<>()
                    : new java.util.LinkedHashMap<>(attributes);
            this.vehicleId = vehicleId;
            this.eventId = eventId;
            this.episodeKey = episodeKey;
            this.status = status;
            this.notified = notified;
            this.expiresAtMs = expiresAtMs;
            this.form = form;
            this.openedAtCarMs = openedAtCarMs;
            this.ruleVersion = ruleVersion;
        }
    }

    enum OpenOutcome { OPENED, ALREADY_OPEN, EPISODE_EXISTS }

    /** Result of {@link #open}; {@code existing} is the stored OPEN marker when the outcome is ALREADY_OPEN. */
    final class OpenResult {
        public final OpenOutcome outcome;
        public final Marker existing;

        public OpenResult(OpenOutcome outcome, Marker existing) {
            this.outcome = outcome;
            this.existing = existing;
        }
    }

    /**
     * Writes the episode and its marker in one transaction. The marker Put is conditioned on
     * {@code attribute_not_exists(vehicleId) OR #status <> :open}; the episode Put on
     * {@code attribute_not_exists(episodeKey)}. A stored OPEN marker with {@code expiresAtMs < nowMs} is first
     * closed as EXPIRED (marker and episode) via the cancel-path takeover, then the new episode opens.
     * Returns {@code EPISODE_EXISTS} (existing = null) when the same episode key already exists (replay after
     * restore); nothing is reopened or notified.
     */
    OpenResult open(Episode episode, long nowMs) throws EpisodeStoreException;

    /**
     * Sets {@code notified = true} and {@code notifiedAt} on the episode and the marker, conditioned on
     * {@code notified = false}, marker status OPEN and marker {@code episodeKey} equal to {@code episodeKey}.
     * @return true only when this call did the promotion
     */
    boolean promote(String vehicleId, String eventId, String episodeKey, long notifiedAtMs) throws EpisodeStoreException;

    /**
     * Closes the episode and the marker with {@code status} (CLEARED, EXPIRED or CLOSED_BY_OPERATOR), conditioned
     * on the marker being OPEN and naming {@code episodeKey}.
     * @return true only when this call closed it
     */
    boolean close(String vehicleId, String eventId, String episodeKey, Episode.Status status, long closedAtCarMs,
                  long closedAtMs) throws EpisodeStoreException;

    /** OPEN markers of one car, for rehydration (spec D5). */
    List<Marker> openMarkers(String vehicleId) throws EpisodeStoreException;

    /** Writes the car's {@code COV#<eventId>} item (spec D9, D12). */
    void putCoverage(CoverageItem item) throws EpisodeStoreException;

    /**
     * Records car triggers the cloud rule didn't confirm (spec D6: "recorded as a history item, never notified") on
     * the one item per {@code (vehicleId, eventId)} {@link #unconfirmedCarTriggerKey} (security review t71 c1 W1):
     * the latest trigger's fields overwrite the item, {@code count} is incremented by {@link
     * UnconfirmedCarTrigger#countIncrement} and {@code firstSeenAtMs} is set on the first write only. Never an
     * {@code OPEN#} marker, never {@code EP#} (nothing promotes or closes it, and the episode readers and the AVX
     * consumer skip it), {@code notified = false}. No TTL attribute: a car has at most one such item per car-form
     * event.
     */
    void putUnconfirmedCarTrigger(UnconfirmedCarTrigger item) throws EpisodeStoreException;

    /** Sort key of a car's unconfirmed car triggers of one event: {@code CARTRIG#<eventId>}. */
    static String unconfirmedCarTriggerKey(String eventId) {
        return "CARTRIG#" + eventId;
    }

    /** An unconfirmed car trigger (D6). No coordinates, no samples (S18): counts and identifiers only. */
    final class UnconfirmedCarTrigger implements Serializable {
        private static final long serialVersionUID = 1L;
        public final String vehicleId;
        public final String eventId;
        /** Car time of the trigger record. */
        public final long triggerCarMs;
        /** The campaign's base name ({@code cms-critical-<event>}), as on a car-triggered episode. */
        public final String campaignSyncId;
        /** Samples the re-check applied (overlap with an earlier upload not counted). */
        public final int sampleCount;
        public final String reason;
        /** Processing time of this write; also the item's {@code firstSeenAtMs} on its first write. */
        public final long writtenAtMs;
        /** Unconfirmed triggers this write accounts for: this one plus those throttled since the last write. */
        public final long countIncrement;

        public UnconfirmedCarTrigger(String vehicleId, String eventId, long triggerCarMs, String campaignSyncId,
                                     int sampleCount, String reason, long writtenAtMs, long countIncrement) {
            this.vehicleId = vehicleId;
            this.eventId = eventId;
            this.triggerCarMs = triggerCarMs;
            this.campaignSyncId = campaignSyncId;
            this.sampleCount = sampleCount;
            this.reason = reason;
            this.writtenAtMs = writtenAtMs;
            this.countIncrement = countIncrement;
        }
    }

    /** Coverage per form: the form in use, and each form's observed state (spec D9, D12). */
    final class CoverageItem implements Serializable {
        private static final long serialVersionUID = 1L;

        /** {@code NOT_APPLICABLE}: the rule does not apply to this car (stage 2 powertrain gate, D5). */
        public enum FormState { RUNNABLE, TOO_SLOW, NOT_RECEIVED, NOT_APPLICABLE }

        /** One form's observed coverage. {@code reason} is observed text, never a manifest claim (spec D10). */
        public static final class FormCoverage implements Serializable {
            private static final long serialVersionUID = 1L;
            public final FormState state;
            public final String reason;
            /** signalId → car time last seen (absent when never seen). */
            public final Map<Integer, Long> lastSeenAtCarMs;
            /** signalId → median interval of the last 20 readings (absent with fewer than 2). */
            public final Map<Integer, Long> medianIntervalMs;

            public FormCoverage(FormState state, String reason, Map<Integer, Long> lastSeenAtCarMs,
                                Map<Integer, Long> medianIntervalMs) {
                this.state = state;
                this.reason = reason;
                // Kryo-safe: use LinkedHashMap; Map.copyOf produces an immutable JDK map Kryo cannot deserialize.
                this.lastSeenAtCarMs = new java.util.LinkedHashMap<>(lastSeenAtCarMs);
                this.medianIntervalMs = new java.util.LinkedHashMap<>(medianIntervalMs);
            }
        }

        public final String vehicleId;
        public final String eventId;
        public final int ruleVersion;
        /** Selected form, or null when no form is runnable. */
        public final String formInUse;
        /** formName → coverage, for every form of the rule. */
        public final Map<String, FormCoverage> forms;
        public final long writtenAtMs;

        public CoverageItem(String vehicleId, String eventId, int ruleVersion, String formInUse,
                            Map<String, FormCoverage> forms, long writtenAtMs) {
            this.vehicleId = vehicleId;
            this.eventId = eventId;
            this.ruleVersion = ruleVersion;
            this.formInUse = formInUse;
            // Kryo-safe: LinkedHashMap; Map.copyOf is an immutable JDK map Kryo cannot deserialize.
            this.forms = new java.util.LinkedHashMap<>(forms);
            this.writtenAtMs = writtenAtMs;
        }
    }
}
