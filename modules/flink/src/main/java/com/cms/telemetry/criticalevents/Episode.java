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

    public enum Status { OPEN, CLEARED, EXPIRED, CLOSED_BY_OPERATOR }

    /** Spec § Tier classification 3: a deterministic match, so readers don't infer a probability. */
    public static final String CONFIDENCE_RULE = "rule";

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

    public Episode(String vehicleId, String eventId, String episodeKey, String alertCode, int ruleVersion,
                   String engineVersion, String form, String matchedLabel, boolean notified, Long notifiedAtMs,
                   long openedAtCarMs, long detectedAtMs, long expiresAtMs, long completingArrivalMs,
                   Long completingKafkaTimestampMs, List<EvidenceReading> evidence, List<WindowSummary> windows,
                   boolean evidenceTruncated, int evidenceCount) {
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
