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

        public Marker(String vehicleId, String eventId, String episodeKey, Episode.Status status, boolean notified,
                      long expiresAtMs, String form, long openedAtCarMs, int ruleVersion) {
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

    /** Coverage per form: the form in use, and each form's observed state (spec D9, D12). */
    final class CoverageItem implements Serializable {
        private static final long serialVersionUID = 1L;

        public enum FormState { RUNNABLE, TOO_SLOW, NOT_RECEIVED }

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
