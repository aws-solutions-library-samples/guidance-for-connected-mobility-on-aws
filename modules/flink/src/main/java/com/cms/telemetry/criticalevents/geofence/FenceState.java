// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import com.cms.telemetry.criticalevents.CriticalEventEngine;
import com.cms.telemetry.criticalevents.HoldTracker;
import org.apache.flink.api.common.state.MapStateDescriptor;
import org.apache.flink.api.common.state.StateTtlConfig;
import org.apache.flink.api.common.time.Time;
import org.apache.flink.api.common.typeinfo.Types;

import java.io.Serializable;
import java.util.HashSet;
import java.util.Set;

/**
 * Per-fence keyed state (spec D4), held in {@code MapState<geofenceId, FenceState>} {@code fence-state}. A Flink POJO
 * (decision 30): public no-arg constructor and a getter/setter per field, so the state schema can evolve.
 *
 * <p>The side changes only after {@link #HYSTERESIS_READINGS} consecutive readings on the other side; a reading back
 * on the current side resets the pending count. Readings older than, or under {@link #MIN_READING_SPACING_MS} after,
 * the last counted reading (store-and-forward replays, duplicates) are ignored.
 */
public final class FenceState implements Serializable {
    private static final long serialVersionUID = 1L;

    public enum Side { INSIDE, OUTSIDE, UNKNOWN }
    public enum Transition { NONE, LEARNED, ENTERED, EXITED }

    public static final int HYSTERESIS_READINGS = 2;
    public static final long MIN_READING_SPACING_MS = 1_000L;

    private static final String ENTER = "critical_event.geofence_enter";
    private static final String DWELL = "critical_event.geofence_dwell";
    private static final String EXIT = "critical_event.geofence_exit";

    private Side side = Side.UNKNOWN;
    private long sideSinceCarMs;
    private Side pendingSide;
    private int pendingCount;
    private long fenceVersion;
    private long lastReadingCarMs = Long.MIN_VALUE;
    private Set<String> openEventIds = new HashSet<>();
    /** Speed rule (T3.3): over-limit hold while not open; at-or-below-limit hold (the clear) while open. */
    private HoldTracker speedOpenHold = new HoldTracker();
    private HoldTracker speedClearHold = new HoldTracker();
    /** Max km/h over the current over-limit hold's readings; 0 when no hold. */
    private double speedPeakKph;
    /**
     * Missed arrival (T7.1, spec D6). Added after engine v11: Flink's POJO serializer restores v11 bytes with these at
     * their initial values (FenceStateEvolutionTest). {@code arrivalCreditDeadlineMs}: the latest arrival deadline
     * whose window held a counted reading with the side INSIDE (set by the engine, which knows the windows; a reading
     * after a deadline credits the next window, never the judged one); {@code trackedSinceCarMs}: car time of the
     * first reading this state saw (a deadline whose window started before it is not judged: the car may have been
     * inside unseen); {@code arrivalDoneDeadlineMs}: the last deadline judged (so a deadline is judged once);
     * {@code arrivalClearAtMs}: when an open missed arrival clears (the next window's start), 0 = none.
     */
    private long arrivalCreditDeadlineMs = Long.MIN_VALUE;
    private long trackedSinceCarMs = Long.MIN_VALUE;
    private long arrivalDoneDeadlineMs = Long.MIN_VALUE;
    private long arrivalClearAtMs;

    public FenceState() {}

    public static FenceState unknown(long fenceVersion) {
        FenceState st = new FenceState();
        st.fenceVersion = fenceVersion;
        return st;
    }

    /** Cold start from an open episode marker: enter/dwell → INSIDE, exit → OUTSIDE; the eventId is marked open. */
    public static FenceState fromOpenMarker(String eventId, long fenceVersion) {
        FenceState st = unknown(fenceVersion);
        if (ENTER.equals(eventId) || DWELL.equals(eventId)) {
            st.side = Side.INSIDE;
        } else if (EXIT.equals(eventId)) {
            st.side = Side.OUTSIDE;
        }
        st.openEventIds.add(eventId);
        return st;
    }

    /** "fence-state", String → POJO, 7-day TTL refreshed on read and write, expired values never returned. */
    public static MapStateDescriptor<String, FenceState> descriptor() {
        StateTtlConfig ttl = StateTtlConfig.newBuilder(Time.milliseconds(CriticalEventEngine.STATE_TTL_MS))
                .setUpdateType(StateTtlConfig.UpdateType.OnReadAndWrite)
                .setStateVisibility(StateTtlConfig.StateVisibility.NeverReturnExpired)
                .cleanupInRocksdbCompactFilter(1000)
                .cleanupFullSnapshot()
                .build();
        MapStateDescriptor<String, FenceState> d =
                new MapStateDescriptor<>("fence-state", Types.STRING, Types.POJO(FenceState.class));
        d.enableTimeToLive(ttl);
        return d;
    }

    /** observed is INSIDE or OUTSIDE. See the class comment for spacing and hysteresis. */
    public Transition observe(long carTimeMs, Side observed) {
        if (observed != Side.INSIDE && observed != Side.OUTSIDE) {
            throw new IllegalArgumentException("observed side must be INSIDE or OUTSIDE, got " + observed);
        }
        if (lastReadingCarMs != Long.MIN_VALUE && carTimeMs < lastReadingCarMs + MIN_READING_SPACING_MS) {
            return Transition.NONE;
        }
        lastReadingCarMs = carTimeMs;
        if (trackedSinceCarMs == Long.MIN_VALUE) trackedSinceCarMs = carTimeMs;
        if (observed == side) {
            pendingSide = null;
            pendingCount = 0;
            return Transition.NONE;
        }
        if (observed == pendingSide) {
            pendingCount++;
        } else {
            pendingSide = observed;
            pendingCount = 1;
        }
        if (pendingCount < HYSTERESIS_READINGS) return Transition.NONE;

        Side previous = side;
        side = observed;
        sideSinceCarMs = carTimeMs;
        pendingSide = null;
        pendingCount = 0;
        if (previous == Side.UNKNOWN) return Transition.LEARNED;
        return observed == Side.INSIDE ? Transition.ENTERED : Transition.EXITED;
    }

    public void markOpen(String eventId) { openEventIds.add(eventId); }
    public void markClosed(String eventId) { openEventIds.remove(eventId); }

    // ── POJO accessors ────────────────────────────────────────────────────────

    public Side getSide() { return side; }
    public void setSide(Side side) { this.side = side; }
    public long getSideSinceCarMs() { return sideSinceCarMs; }
    public void setSideSinceCarMs(long sideSinceCarMs) { this.sideSinceCarMs = sideSinceCarMs; }
    public Side getPendingSide() { return pendingSide; }
    public void setPendingSide(Side pendingSide) { this.pendingSide = pendingSide; }
    public int getPendingCount() { return pendingCount; }
    public void setPendingCount(int pendingCount) { this.pendingCount = pendingCount; }
    public long getFenceVersion() { return fenceVersion; }
    public void setFenceVersion(long fenceVersion) { this.fenceVersion = fenceVersion; }
    public long getLastReadingCarMs() { return lastReadingCarMs; }
    public void setLastReadingCarMs(long lastReadingCarMs) { this.lastReadingCarMs = lastReadingCarMs; }
    public Set<String> getOpenEventIds() { return openEventIds; }
    public void setOpenEventIds(Set<String> openEventIds) {
        this.openEventIds = openEventIds == null ? new HashSet<>() : new HashSet<>(openEventIds);
    }
    public HoldTracker getSpeedOpenHold() { return speedOpenHold; }
    public void setSpeedOpenHold(HoldTracker h) { this.speedOpenHold = h == null ? new HoldTracker() : h; }
    public HoldTracker getSpeedClearHold() { return speedClearHold; }
    public void setSpeedClearHold(HoldTracker h) { this.speedClearHold = h == null ? new HoldTracker() : h; }
    public double getSpeedPeakKph() { return speedPeakKph; }
    public void setSpeedPeakKph(double speedPeakKph) { this.speedPeakKph = speedPeakKph; }
    public long getArrivalCreditDeadlineMs() { return arrivalCreditDeadlineMs; }
    public void setArrivalCreditDeadlineMs(long v) { this.arrivalCreditDeadlineMs = v; }
    public long getTrackedSinceCarMs() { return trackedSinceCarMs; }
    public void setTrackedSinceCarMs(long v) { this.trackedSinceCarMs = v; }
    public long getArrivalDoneDeadlineMs() { return arrivalDoneDeadlineMs; }
    public void setArrivalDoneDeadlineMs(long v) { this.arrivalDoneDeadlineMs = v; }
    public long getArrivalClearAtMs() { return arrivalClearAtMs; }
    public void setArrivalClearAtMs(long v) { this.arrivalClearAtMs = v; }
}
