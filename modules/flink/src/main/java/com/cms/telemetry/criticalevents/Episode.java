// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import java.io.Serializable;
import java.util.List;

/**
 * One episode of one event on one car (spec D5, D6, D12, S6, § Tier classification 3). Plain data written by the
 * engine through {@link EpisodeStore}. {@code inputsHash} is not here: {@code DynamoEpisodeStore} (T3.2) computes it
 * (SHA-256 of the canonical evidence JSON) when it writes the item.
 */
public final class Episode implements Serializable {
    private static final long serialVersionUID = 1L;

    /** {@code CLOSED_FENCE_CHANGED}: geofencing D4, a fence's version changed or it was deleted. Append only. */
    public enum Status { OPEN, CLEARED, EXPIRED, CLOSED_BY_OPERATOR, CLOSED_FENCE_CHANGED }

    /** Spec § Tier classification 3: a deterministic match, so readers don't infer a probability. */
    public static final String CONFIDENCE_RULE = "rule";

    /** Stage 2 {@link #trigger}: detected by the cloud engine. */
    public static final String TRIGGER_CLOUD = "cloud";

    /** Spec S6. */
    public static final int EVIDENCE_MAX_READINGS = 100;
    public static final int EVIDENCE_MAX_BYTES = 64 * 1024;

    /** One reading in a matched window. {@code window} is "last" or "prev". No location fields, ever. */
    public static final class EvidenceReading implements Serializable {
        private static final long serialVersionUID = 1L;
        public final int signalId;
        public final String field;
        public final long carTimeMs;
        public final double value;
        public final String window;
        public final long windowStartMs;

        public EvidenceReading(int signalId, String field, long carTimeMs, double value, String window, long windowStartMs) {
            this.signalId = signalId;
            this.field = field;
            this.carTimeMs = carTimeMs;
            this.value = value;
            this.window = window;
            this.windowStartMs = windowStartMs;
        }
    }

    /** The two windows of one windowed signal of the matched term (spec § Tier classification 3, computed deltas). */
    public static final class WindowSummary implements Serializable {
        private static final long serialVersionUID = 1L;
        public final int signalId;
        public final long periodMs;
        public final long prevStartMs;
        public final double prevAvg;
        public final long lastStartMs;
        public final double lastAvg;
        /** {@code lastAvg - prevAvg} (a pressure drop is negative). */
        public final double delta;

        public WindowSummary(int signalId, long periodMs, long prevStartMs, double prevAvg, long lastStartMs,
                             double lastAvg, double delta) {
            this.signalId = signalId;
            this.periodMs = periodMs;
            this.prevStartMs = prevStartMs;
            this.prevAvg = prevAvg;
            this.lastStartMs = lastStartMs;
            this.lastAvg = lastAvg;
            this.delta = delta;
        }
    }

    public final String vehicleId;
    public final String eventId;
    /** {@code EP#<eventId>#<openedAtCarMs>}. */
    public final String episodeKey;
    public final String alertCode;
    public final int ruleVersion;
    public final String engineVersion;
    /** Form that opened the episode (spec D12). */
    public final String form;
    /** Matched term label, e.g. "FL"; null for an unlabelled condition. */
    public final String matchedLabel;
    public final boolean notified;
    /** Processing time of notification, or null while not notified. */
    public final Long notifiedAtMs;
    /** Car time of the completing reading that opened the episode. */
    public final long openedAtCarMs;
    /** Processing time at open ({@code computed_at}). */
    public final long detectedAtMs;
    /** {@code detectedAtMs + clear.maxOpenMs} (processing time). */
    public final long expiresAtMs;
    /** Processing time the completing reading arrived, and its Kafka record timestamp (null if none). */
    public final long completingArrivalMs;
    public final Long completingKafkaTimestampMs;
    public final List<EvidenceReading> evidence;
    /** One per windowed signal of the matched term, in signal ID order. Never truncated. */
    public final List<WindowSummary> windows;
    public final boolean evidenceTruncated;
    /** Readings available before truncation. */
    public final int evidenceCount;
    /** Stage 2: what detected the episode, {@link #TRIGGER_CLOUD} in 2a ({@code car} in 2b). */
    public final String trigger;
    /** Stage 2 (D4): resolved group key, e.g. {@code tire:FL}; null when the row has no {@code alert_group}. */
    public final String alertGroup;
    /**
     * Stage 2 ({@code outside_known_places} rows only): inside, nearest kind and rounded distance. Never coordinates
     * (S13); null for every other row.
     */
    public final KnownPlaceLookup.Verdict knownPlace;
    /**
     * Geofencing (T4.1a): fence and vehicle-moved fields ({@code geofenceId}, {@code fenceName}, {@code fenceVersion},
     * {@code activeHours}, {@code limitKph}, {@code speedUnit}, {@code peakSpeedKph}, moved evidence). Never null;
     * empty for every other episode. Never coordinates (S13). {@code DynamoEpisodeStore} writes them as top-level
     * attributes on the episode and marker items (T4.1b); an empty map leaves the items as stage 2 wrote them.
     */
    public final java.util.Map<String, Object> attributes;
    /**
     * Geofencing (issue 2026-12-16-geofence-episode-empty-evidence): the non-reading evidence of a fence or
     * vehicle_moved episode, one map per entry with a {@code kind} ({@code geofence.fence}, {@code geofence.rule},
     * {@code geofence.reading}, {@code vehicle_moved.rule}, {@code vehicle_moved.reading}). Written after the
     * readings in the item's {@code evidence} list and hashed into {@code inputsHash}. Never coordinates (S18).
     * Never null; empty for every stage 1/2 episode, which then keeps its stage 1 hash and evidence byte for byte.
     */
    public final List<java.util.Map<String, Object>> evidenceFacts;

    public Episode(String vehicleId, String eventId, String episodeKey, String alertCode, int ruleVersion,
                   String engineVersion, String form, String matchedLabel, boolean notified, Long notifiedAtMs,
                   long openedAtCarMs, long detectedAtMs, long expiresAtMs, long completingArrivalMs,
                   Long completingKafkaTimestampMs, List<EvidenceReading> evidence, List<WindowSummary> windows,
                   boolean evidenceTruncated, int evidenceCount) {
        this(vehicleId, eventId, episodeKey, alertCode, ruleVersion, engineVersion, form, matchedLabel, notified,
                notifiedAtMs, openedAtCarMs, detectedAtMs, expiresAtMs, completingArrivalMs,
                completingKafkaTimestampMs, evidence, windows, evidenceTruncated, evidenceCount,
                TRIGGER_CLOUD, null, null);
    }

    /** Stage 2 constructor: adds {@link #trigger}, {@link #alertGroup} and {@link #knownPlace}. */
    public Episode(String vehicleId, String eventId, String episodeKey, String alertCode, int ruleVersion,
                   String engineVersion, String form, String matchedLabel, boolean notified, Long notifiedAtMs,
                   long openedAtCarMs, long detectedAtMs, long expiresAtMs, long completingArrivalMs,
                   Long completingKafkaTimestampMs, List<EvidenceReading> evidence, List<WindowSummary> windows,
                   boolean evidenceTruncated, int evidenceCount, String trigger, String alertGroup,
                   KnownPlaceLookup.Verdict knownPlace) {
        this(vehicleId, eventId, episodeKey, alertCode, ruleVersion, engineVersion, form, matchedLabel, notified,
                notifiedAtMs, openedAtCarMs, detectedAtMs, expiresAtMs, completingArrivalMs,
                completingKafkaTimestampMs, evidence, windows, evidenceTruncated, evidenceCount, trigger, alertGroup,
                knownPlace, null);
    }

    /** Geofencing constructor (T4.1a): adds {@link #attributes} (null → empty); no {@link #evidenceFacts}. */
    public Episode(String vehicleId, String eventId, String episodeKey, String alertCode, int ruleVersion,
                   String engineVersion, String form, String matchedLabel, boolean notified, Long notifiedAtMs,
                   long openedAtCarMs, long detectedAtMs, long expiresAtMs, long completingArrivalMs,
                   Long completingKafkaTimestampMs, List<EvidenceReading> evidence, List<WindowSummary> windows,
                   boolean evidenceTruncated, int evidenceCount, String trigger, String alertGroup,
                   KnownPlaceLookup.Verdict knownPlace, java.util.Map<String, Object> attributes) {
        this(vehicleId, eventId, episodeKey, alertCode, ruleVersion, engineVersion, form, matchedLabel, notified,
                notifiedAtMs, openedAtCarMs, detectedAtMs, expiresAtMs, completingArrivalMs,
                completingKafkaTimestampMs, evidence, windows, evidenceTruncated, evidenceCount, trigger, alertGroup,
                knownPlace, attributes, null);
    }

    /** Geofencing evidence constructor: adds {@link #evidenceFacts} (null → empty; each map copied). */
    public Episode(String vehicleId, String eventId, String episodeKey, String alertCode, int ruleVersion,
                   String engineVersion, String form, String matchedLabel, boolean notified, Long notifiedAtMs,
                   long openedAtCarMs, long detectedAtMs, long expiresAtMs, long completingArrivalMs,
                   Long completingKafkaTimestampMs, List<EvidenceReading> evidence, List<WindowSummary> windows,
                   boolean evidenceTruncated, int evidenceCount, String trigger, String alertGroup,
                   KnownPlaceLookup.Verdict knownPlace, java.util.Map<String, Object> attributes,
                   List<java.util.Map<String, Object>> evidenceFacts) {
        List<java.util.Map<String, Object>> facts = new java.util.ArrayList<>();
        if (evidenceFacts != null) {
            for (java.util.Map<String, Object> f : evidenceFacts) {
                if (f != null) facts.add(java.util.Collections.unmodifiableMap(new java.util.LinkedHashMap<>(f)));
            }
        }
        this.evidenceFacts = java.util.Collections.unmodifiableList(facts);
        this.attributes = attributes == null ? new java.util.LinkedHashMap<>()
                : new java.util.LinkedHashMap<>(attributes);
        this.vehicleId = vehicleId;
        this.eventId = eventId;
        this.episodeKey = episodeKey;
        this.alertCode = alertCode;
        this.ruleVersion = ruleVersion;
        this.engineVersion = engineVersion;
        this.form = form;
        this.matchedLabel = matchedLabel;
        this.notified = notified;
        this.notifiedAtMs = notifiedAtMs;
        this.openedAtCarMs = openedAtCarMs;
        this.detectedAtMs = detectedAtMs;
        this.expiresAtMs = expiresAtMs;
        this.completingArrivalMs = completingArrivalMs;
        this.completingKafkaTimestampMs = completingKafkaTimestampMs;
        this.evidence = List.copyOf(evidence);
        this.windows = List.copyOf(windows);
        this.evidenceTruncated = evidenceTruncated;
        this.evidenceCount = evidenceCount;
        this.trigger = trigger;
        this.alertGroup = alertGroup;
        this.knownPlace = knownPlace;
    }

    public static String episodeKey(String eventId, long openedAtCarMs) {
        return "EP#" + eventId + "#" + openedAtCarMs;
    }

    public static String markerKey(String eventId) {
        return "OPEN#" + eventId;
    }

    public static String coverageKey(String eventId) {
        return "COV#" + eventId;
    }
}
