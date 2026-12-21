// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import java.util.HashMap;
import java.util.Map;

import org.apache.flink.metrics.Counter;
import org.apache.flink.metrics.Gauge;
import org.apache.flink.metrics.MetricGroup;

/**
 * Metrics plumbing for the OTA sync app's Flink functions.
 *
 * <p>{@link WaveAdmission} keeps an {@link OtaMetrics} field and lives in Flink keyed state, so the metrics object it
 * holds is serialized with it. {@link #BOUND} carries no state: it forwards to whatever {@link Flink} instance the
 * calling function bound to the task thread around the call ({@link #bind}), so a restored or deserialized
 * {@code WaveAdmission} still counts into the live metric group.
 */
public final class OtaSyncMetrics implements OtaMetrics {

    private static final long serialVersionUID = 1L;

    private static final ThreadLocal<OtaMetrics> CURRENT = new ThreadLocal<>();

    /** The stateless forwarder stored inside keyed state. */
    public static final OtaSyncMetrics BOUND = new OtaSyncMetrics();

    /**
     * A {@code holdVins} or S3 assignment VIN that is not a printable-ASCII single MQTT topic level, dropped at parse
     * time ({@link OtaSyncRecords#validVin}) so it can never reach an offer id or topic.
     */
    public static final String CONTROL_VIN_DROPPED = "ControlVinDropped";
    /** A {@code Publish} (HOLD/CANCEL) that could not be built for one car; the others are still sent. */
    public static final String PUBLISH_BUILD_FAILED = "PublishBuildFailed";
    /** An offer the builder refused (it does not verify, e.g. a proof root mismatch); nothing is published. */
    public static final String OFFER_REFUSED = "OfferRefused";
    /** The LKS {@code SIGNAL#} query failed; the checkin is evaluated with unknown signals (fails closed, D8). */
    public static final String LKS_READ_FAILED = "LksReadFailed";
    /**
     * A registry ({@code timeZone}) or {@code ota-vehicle-status} (terminal campaigns) read failed; the last value is
     * kept and the read retries on the next checkin. Before this counter the failure was a WARN with no log sink
     * (issue 2026-12-14-ota-sync-timezone-reserved-word).
     */
    public static final String CAR_READ_FAILED = "CarReadFailed";
    /**
     * A checkin of a car in a RUNNING, not cancelled campaign that has no {@code WaveOpened} and no halt for any wave
     * (prompt 421): the campaign cannot offer anything. Growing for 15 minutes means a stalled campaign (alarm
     * {@code <app>-no-wave-open}).
     */
    public static final String CHECKIN_NO_WAVE_OPEN = "CheckinNoWaveOpen";
    /** A {@code ota-campaigns} control field the refresh could not turn into a backstop record (prompt 421). */
    public static final String BACKSTOP_FIELD_REFUSED = "BackstopFieldRefused";

    private OtaSyncMetrics() {
    }

    /** Binds {@code target} to this thread; returns the previous binding, to restore with {@link #restore}. */
    public static OtaMetrics bind(OtaMetrics target) {
        OtaMetrics prev = CURRENT.get();
        CURRENT.set(target);
        return prev;
    }

    public static void restore(OtaMetrics prev) {
        if (prev == null) {
            CURRENT.remove();
        } else {
            CURRENT.set(prev);
        }
    }

    private static OtaMetrics current() {
        OtaMetrics m = CURRENT.get();
        if (m == null) {
            throw new IllegalStateException("no OtaMetrics bound to this thread");
        }
        return m;
    }

    @Override
    public void inc(String name) {
        current().inc(name);
    }

    @Override
    public void record(String name, long value) {
        current().record(name, value);
    }

    private Object readResolve() {
        return BOUND;
    }

    /**
     * Managed Service for Apache Flink publishes to CloudWatch only the metrics registered under a group named
     * {@value}; anything else is visible in the Flink Web UI only (same rule as
     * {@code OEMTelemetryProcessor}'s {@code UnmatchedTopicRecordsTotal}).
     */
    public static final String CLOUDWATCH_GROUP = "kinesisanalytics";

    /**
     * The "max-since-read" gauge of batch 8 reading 3, which became a per-bucket max in review cycle 2: it keeps the
     * largest sample per wall-clock bucket of {@link #BUCKET_MS} (the CloudWatch export period) and reports the max
     * of the current and the previous bucket, 0 when neither holds a sample. A read never clears anything, so every
     * reader (each reporter, the Flink dashboard's {@code MetricQueryService}) sees the same slow sample and none can
     * take it from the CloudWatch export. Two samples in one bucket report the slower, and one slow sample stops
     * holding the gauge (and an alarm on it) two buckets later.
     */
    static final class MaxSinceReadGauge implements Gauge<Long> {
        /** The bucket width: the Managed Flink CloudWatch export period. */
        static final long BUCKET_MS = 60_000L;
        private static final long NONE = Long.MIN_VALUE;
        private final java.util.function.LongSupplier clockMs;
        private long bucket = Long.MIN_VALUE;
        private long current = NONE;
        private long previous = NONE;

        MaxSinceReadGauge() {
            this(System::currentTimeMillis);
        }

        MaxSinceReadGauge(java.util.function.LongSupplier clockMs) {
            this.clockMs = java.util.Objects.requireNonNull(clockMs, "clockMs");
        }

        synchronized void record(long value) {
            roll();
            current = Math.max(current, value);
        }

        @Override
        public synchronized Long getValue() {
            roll();
            long v = Math.max(current, previous);
            return v == NONE ? 0L : v;
        }

        /** Moves to the clock's bucket; a clock that steps back keeps the current bucket (no sample is lost). */
        private void roll() {
            long b = Math.floorDiv(clockMs.getAsLong(), BUCKET_MS);
            if (b <= bucket) {
                return;
            }
            previous = b == bucket + 1 ? current : NONE;
            current = NONE;
            bucket = b;
        }
    }

    /**
     * Flink metric-group backed metrics: a counter per name for {@code inc}, a {@link MaxSinceReadGauge} for
     * {@code record}. Every metric is registered under {@link #CLOUDWATCH_GROUP}, added here so no call site can
     * forget it.
     */
    public static final class Flink implements OtaMetrics {
        private static final long serialVersionUID = 1L;
        private final transient MetricGroup group;
        private final transient Map<String, Counter> counters = new HashMap<>();
        private final transient Map<String, MaxSinceReadGauge> gauges = new HashMap<>();

        /** {@code root} is the operator's own metric group ({@code getRuntimeContext().getMetricGroup()}). */
        public Flink(MetricGroup root) {
            this.group = java.util.Objects.requireNonNull(root, "root").addGroup(CLOUDWATCH_GROUP);
        }

        @Override
        public void inc(String name) {
            counters.computeIfAbsent(name, group::counter).inc();
        }

        @Override
        public void record(String name, long value) {
            gauges.computeIfAbsent(name, n -> group.gauge(n, new MaxSinceReadGauge())).record(value);
        }
    }
}
