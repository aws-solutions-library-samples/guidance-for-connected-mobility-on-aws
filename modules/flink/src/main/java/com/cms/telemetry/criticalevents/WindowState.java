// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import java.io.Serializable;
import java.util.ArrayList;
import java.util.List;

/**
 * Tumbling window state for one (car, signal, period), on car time (spec § Window semantics). Implemented by T2.1.
 *
 * <p>The last/prev promotion follows FWE v1.3.5 {@code FixedTimeWindowFunctionData::updateWindow}
 * ({@code CollectionInspectionEngine.h:768-816}, docs/tech.md § Critical events engine (e)). Deliberate differences,
 * all because the engine works on car time per reading while FWE works on the car's monotonic clock at receive time
 * with a timer: (1) windows are aligned to {@code floor(carTimeMs / periodMs) * periodMs}, not anchored on the first
 * sample; (2) a reading goes into the window that contains its car time (FWE's {@code addValue}, h:261-266, adds the
 * sample before {@code updateWindow}, so a boundary-crossing sample is counted in the window it closes); (3) the first
 * reading is kept (FWE's first {@code updateWindow} call re-initialises the collecting window and drops it); (4)
 * windows close only on a later reading of the same signal (FWE also closes them from its evaluation timer,
 * {@code CollectionInspectionEngine.cpp:622-627}); a car that stops sending leaves its last window open. On
 * {@link #add} with car time {@code t}:
 * <ul>
 *   <li>first reading: the collecting window starts at {@code floor(t/P)*P};</li>
 *   <li>{@code t} in the next window (exactly one boundary crossed): prev ← last (with its availability),
 *       last ← collecting (available iff it holds a reading);</li>
 *   <li>{@code t} two or more windows later (at least one whole window skipped): last ← unavailable,
 *       prev ← collecting (available iff it holds a reading);</li>
 *   <li>then the reading goes into the (new) collecting window;</li>
 *   <li>{@code t} before the collecting window's start: ignored, returns {@link AddResult#LATE_IGNORED}.</li>
 * </ul>
 * A closed window is reported by {@link #last}/{@link #prevLast} only when it is available AND holds at least
 * {@link #MIN_READINGS_PER_WINDOW} readings (spec S5); otherwise they return null (undefined, FWE F4).
 *
 * <p>Each window keeps its readings (car time, value) so the engine can build evidence (spec S6).
 */
public final class WindowState implements Serializable {
    private static final long serialVersionUID = 1L;

    /** Spec S5: a window counts only with at least this many readings. */
    public static final int MIN_READINGS_PER_WINDOW = 2;

    public enum AddResult { ADDED, ADDED_AND_CLOSED, LATE_IGNORED }

    /** Statistics of one closed window. */
    public static final class Stats implements Serializable {
        private static final long serialVersionUID = 1L;
        public final long startMs;
        public final long endMs;
        public final double min;
        public final double max;
        public final double avg;
        public final int count;
        /** Readings as {@code {carTimeMs, value}} pairs, in arrival order. */
        public final List<double[]> readings;

        public Stats(long startMs, long endMs, double min, double max, double avg, int count, List<double[]> readings) {
            this.startMs = startMs;
            this.endMs = endMs;
            this.min = min;
            this.max = max;
            this.avg = avg;
            this.count = count;
            // Kryo-safe: ArrayList is mutable; List.copyOf produces an immutable JDK collection that Kryo
            // cannot deserialize on RocksDB (tries to call add() on the concrete class).
            this.readings = new ArrayList<>(readings);
        }
    }

    private final long periodMs;

    // Collecting window state
    private boolean hasCollecting = false;
    private long collectingStart = 0L;
    private final List<double[]> collectingReadings = new ArrayList<>();
    private double collectingMin = Double.MAX_VALUE;
    private double collectingMax = -Double.MAX_VALUE;
    private double collectingSum = 0.0;

    // last and prevLast (null = undefined / insufficient readings)
    private Stats last = null;
    private Stats prevLast = null;

    public WindowState(long periodMs) {
        this.periodMs = periodMs;
    }

    public long periodMs() {
        return periodMs;
    }

    private Stats snapCollecting() {
        if (collectingReadings.size() < MIN_READINGS_PER_WINDOW) return null;
        double avg = collectingSum / collectingReadings.size();
        return new Stats(collectingStart, collectingStart + periodMs,
                collectingMin, collectingMax, avg, collectingReadings.size(),
                new ArrayList<>(collectingReadings));
    }

    private void resetCollecting(long windowStart) {
        collectingStart = windowStart;
        collectingReadings.clear();
        collectingMin = Double.MAX_VALUE;
        collectingMax = -Double.MAX_VALUE;
        collectingSum = 0.0;
    }

    public AddResult add(long carTimeMs, double value) {
        long windowStart = Math.floorDiv(carTimeMs, periodMs) * periodMs;

        if (!hasCollecting) {
            hasCollecting = true;
            resetCollecting(windowStart);
            addToCollecting(carTimeMs, value);
            return AddResult.ADDED;
        }

        if (carTimeMs < collectingStart) {
            return AddResult.LATE_IGNORED;
        }

        if (windowStart == collectingStart) {
            addToCollecting(carTimeMs, value);
            return AddResult.ADDED;
        }

        // Window boundary crossed
        Stats promotedCollecting = snapCollecting();

        if (windowStart == collectingStart + periodMs) {
            // Exactly one boundary: prev ← last, last ← collecting
            prevLast = last;
            last = promotedCollecting;
        } else {
            // Skip: last ← unavailable, prev ← collecting
            last = null;
            prevLast = promotedCollecting;
        }

        resetCollecting(windowStart);
        addToCollecting(carTimeMs, value);
        return AddResult.ADDED_AND_CLOSED;
    }

    private void addToCollecting(long carTimeMs, double value) {
        collectingReadings.add(new double[]{carTimeMs, value});
        if (value < collectingMin) collectingMin = value;
        if (value > collectingMax) collectingMax = value;
        collectingSum += value;
    }

    /** {@code last_window_*}: the most recent closed window, or null when undefined. */
    public Stats last() {
        return last;
    }

    /** {@code prev_last_window_*}: the window before it, or null when undefined. */
    public Stats prevLast() {
        return prevLast;
    }
}
