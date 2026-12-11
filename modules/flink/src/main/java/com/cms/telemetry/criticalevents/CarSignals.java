// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import java.io.Serializable;
import java.util.*;

/**
 * One car's signal state for ONE rule (the engine keeps one per {@code (vehicleId, eventId)}, so a rule-version reset
 * clears only that rule's state). Latest values, windows per (signal, period), and per-signal arrival history for
 * coverage (spec D9) and form selection (D12). Implemented by T2.1.
 *
 * <p>Callers apply only valid readings ({@link EventRule.Input#isValid}); invalid ones are counted by the engine and
 * never reach this class.
 */
public final class CarSignals implements Serializable {
    private static final long serialVersionUID = 1L;

    /** Median interval is taken over the car times of the last this-many readings of a signal (spec D9, D12). */
    public static final int INTERVAL_HISTORY = 20;

    /** What one {@link #apply} changed. */
    public static final class Applied implements Serializable {
        private static final long serialVersionUID = 1L;
        /** The latest value was replaced (reading not older than the current latest). */
        public final boolean latestUpdated;
        /** At least one tracked window of this signal closed. */
        public final boolean windowClosed;
        /** Older than the signal's newest reading: windows may have ignored it and latest was kept. */
        public final boolean late;

        public Applied(boolean latestUpdated, boolean windowClosed, boolean late) {
            this.latestUpdated = latestUpdated;
            this.windowClosed = windowClosed;
            this.late = late;
        }
    }

    // Per-signal state
    private static final class SignalState implements Serializable {
        private static final long serialVersionUID = 1L;
        Double latest = null;
        long lastSeenCarMs = -1L;
        int readingCount = 0;
        // Circular buffer: last INTERVAL_HISTORY+1 car times (to compute INTERVAL_HISTORY intervals)
        final ArrayDeque<Long> carTimeHistory = new ArrayDeque<>();
        // Windows keyed by periodMs
        final Map<Long, WindowState> windows = new LinkedHashMap<>();
    }

    private final Map<Integer, SignalState> signals = new HashMap<>();

    public CarSignals() {}

    private SignalState stateFor(int signalId) {
        return signals.computeIfAbsent(signalId, k -> new SignalState());
    }

    /** Ensures a window exists for (signalId, periodMs). Idempotent. */
    public void track(int signalId, long periodMs) {
        SignalState s = stateFor(signalId);
        s.windows.putIfAbsent(periodMs, new WindowState(periodMs));
    }

    /** Applies one valid reading to the latest value, every tracked window of that signal, and the history.
     * Deduplication: a reading whose car time equals the last one applied for that signal is ignored (Kafka
     * redelivery guard: same car time means same sample, applying it again would double-count window averages). */
    public Applied apply(int signalId, long carTimeMs, double value) {
        SignalState s = stateFor(signalId);
        // Dedupe: exact same car time as the last applied reading → ignore (Kafka redelivery).
        if (s.lastSeenCarMs >= 0 && carTimeMs == s.lastSeenCarMs) {
            return new Applied(false, false, true);
        }
        boolean late = s.lastSeenCarMs >= 0 && carTimeMs < s.lastSeenCarMs;
        boolean latestUpdated = false;
        boolean windowClosed = false;

        if (!late) {
            s.latest = value;
            s.lastSeenCarMs = carTimeMs;
            s.readingCount++;
            // Update car time history (keep last INTERVAL_HISTORY+1 entries)
            s.carTimeHistory.addLast(carTimeMs);
            while (s.carTimeHistory.size() > INTERVAL_HISTORY + 1) {
                s.carTimeHistory.removeFirst();
            }
            latestUpdated = true;
        }

        // Apply to all tracked windows
        for (WindowState w : s.windows.values()) {
            WindowState.AddResult r = w.add(carTimeMs, value);
            if (r == WindowState.AddResult.ADDED_AND_CLOSED) windowClosed = true;
        }

        return new Applied(latestUpdated, windowClosed, late);
    }

    /** Latest value, or null when none since this state was created (undefined, FWE F4). */
    public Double latest(int signalId) {
        SignalState s = signals.get(signalId);
        return s == null ? null : s.latest;
    }

    /** The tracked window, or null when (signalId, periodMs) isn't tracked. */
    public WindowState window(int signalId, long periodMs) {
        SignalState s = signals.get(signalId);
        return s == null ? null : s.windows.get(periodMs);
    }

    /** Readings applied for this signal since this state was created. */
    public int readingCount(int signalId) {
        SignalState s = signals.get(signalId);
        return s == null ? 0 : s.readingCount;
    }

    /** Car time of the newest reading of this signal, or -1. */
    public long lastSeenCarMs(int signalId) {
        SignalState s = signals.get(signalId);
        return s == null ? -1L : s.lastSeenCarMs;
    }

    /** Median gap between consecutive car times over the last {@link #INTERVAL_HISTORY} readings; -1 with fewer than 2. */
    public long medianIntervalMs(int signalId) {
        SignalState s = signals.get(signalId);
        if (s == null || s.carTimeHistory.size() < 2) return -1L;
        Long[] times = s.carTimeHistory.toArray(new Long[0]);
        int n = times.length;
        // Compute intervals between consecutive times
        List<Long> intervals = new ArrayList<>(n - 1);
        for (int i = 1; i < n; i++) {
            intervals.add(times[i] - times[i - 1]);
        }
        Collections.sort(intervals);
        int size = intervals.size();
        if (size % 2 == 1) {
            return intervals.get(size / 2);
        } else {
            return (intervals.get(size / 2 - 1) + intervals.get(size / 2)) / 2;
        }
    }
}
