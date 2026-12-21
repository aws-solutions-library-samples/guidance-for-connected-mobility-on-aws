// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import com.cms.telemetry.criticalevents.CriticalEventEvaluator.Truth;
import com.cms.telemetry.criticalevents.HoldTracker;

import java.io.Serializable;
import java.time.ZoneId;
import java.time.ZoneOffset;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeSet;

/**
 * Fence enter/exit evaluation (spec D4). Plain class, no Flink wiring: the engine calls {@link #evaluate} per record
 * with the car's {@code fence-state} entries and its applicable fences. Dwell and speed per D3 (T3.3).
 *
 * <p>Active hours gate OPENs only, on the completing reading's car time in the fence's zone (UTC when the row has
 * none). Clears are never gated.
 */
public final class FenceEvaluator implements Serializable {
    private static final long serialVersionUID = 1L;

    static final String ENTER = "critical_event.geofence_enter";
    static final String EXIT = "critical_event.geofence_exit";
    static final String MISSED_ARRIVAL = "critical_event.geofence_missed_arrival";
    static final String DWELL = "critical_event.geofence_dwell";
    static final String SPEED = "critical_event.geofence_speed";
    /** Speed open: over the limit for 10 s of car time (D3). */
    public static final long SPEED_HOLD_MS = 10_000L;
    /** Speed clear: at or below the limit for 30 s of car time (D3). */
    static final long SPEED_CLEAR_MS = 30_000L;
    /** Largest gap between speed readings inside one hold: 2x the 15 s default feed (spec F17). */
    static final long SPEED_MAX_GAP_MS = 30_000L;
    private static final String BLOCKED = "outside active hours";  // never an ActiveHours.label() ("HH:MM-HH:MM")
    static final String CLEARED = "CLEARED";
    static final String FENCE_CHANGED = "CLOSED_FENCE_CHANGED";

    public FenceEvaluator() {}

    /** |lat| <= 90, |lng| <= 180, both non-null and finite. */
    public static boolean validLocation(Double lat, Double lng) {
        return lat != null && lng != null && Double.isFinite(lat) && Double.isFinite(lng)
                && Math.abs(lat) <= 90.0 && Math.abs(lng) <= 180.0;
    }

    /**
     * states is keyed by geofenceId and mutated in place. Deleted fences' closes come first (by geofenceId), then
     * actions in fence order; within a fence, CLOSEs before OPENs.
     */
    public List<FenceAction> evaluate(FenceReading reading, Map<String, FenceState> states, List<FenceRow> fences) {
        List<FenceAction> actions = new ArrayList<>();
        if (!validLocation(reading.lat, reading.lng)) return actions;
        long t = reading.carTimeMs;

        Set<String> live = new HashSet<>();
        for (FenceRow f : fences) live.add(f.geofenceId);
        for (String gf : new TreeSet<>(states.keySet())) {
            if (live.contains(gf)) continue;
            closeAll(states.remove(gf), gf, null, t, actions);
        }

        for (FenceRow fence : fences) {
            FenceState st = states.get(fence.geofenceId);
            if (st != null && st.getFenceVersion() != fence.version) {
                closeAll(st, fence.geofenceId, fence.name, t, actions);
                st = null;
            }
            if (st == null) {
                st = FenceState.unknown(fence.version);
                states.put(fence.geofenceId, st);
            }
            boolean inside = fence.geometry.contains(reading.lat, reading.lng);
            long last = st.getLastReadingCarMs();
            boolean counted = last == Long.MIN_VALUE || t >= last + FenceState.MIN_READING_SPACING_MS;
            FenceState.Transition tr = st.observe(t, inside ? FenceState.Side.INSIDE : FenceState.Side.OUTSIDE);
            if (tr == FenceState.Transition.ENTERED) {
                clear(st, EXIT, fence, t, actions);
                clear(st, MISSED_ARRIVAL, fence, t, actions);
                maybeOpen(st, "enter", ENTER, fence, t, actions);
            } else if (tr == FenceState.Transition.EXITED) {
                clear(st, ENTER, fence, t, actions);
                clear(st, DWELL, fence, t, actions);
                clear(st, SPEED, fence, t, actions);
                maybeOpen(st, "exit", EXIT, fence, t, actions);
            } else if (tr == FenceState.Transition.LEARNED && st.getSide() == FenceState.Side.INSIDE) {
                // cold start (side UNKNOWN from a marker that names no side): clear what "inside" clears
                clear(st, EXIT, fence, t, actions);
                clear(st, MISSED_ARRIVAL, fence, t, actions);
            } else if (tr == FenceState.Transition.LEARNED && st.getSide() == FenceState.Side.OUTSIDE) {
                // review cycle 1 W2: an open speed marker leaves the side UNKNOWN; learning OUTSIDE clears it (D3)
                clear(st, ENTER, fence, t, actions);
                clear(st, DWELL, fence, t, actions);
                clear(st, SPEED, fence, t, actions);
            }
            if (counted) {
                speed(st, reading, fence, t, actions);
                dwell(st, fence, t, actions);
            }
        }
        return actions;
    }

    /**
     * Dwell (D3): opens once per stay on a reading with side INSIDE and car time - {@code sideSinceCarMs} >=
     * {@code minutes}. The hold's "inside since" is FenceState's side clock (hysteresis already gives >= 2 readings),
     * so no separate HoldTracker: a second tracker would be a parallel copy of the side state. Clears with the side
     * (EXITED, above).
     */
    private static void dwell(FenceState st, FenceRow fence, long t, List<FenceAction> out) {
        FenceRule rule = rule(fence, "dwell");
        if (rule == null || st.getSide() != FenceState.Side.INSIDE) return;
        Double minutes = rule.params.get("minutes");
        if (minutes == null) return;
        if (st.getSideSinceCarMs() <= 0L) {
            // Side set from an open enter marker at cold start (D4): the stay's start is unknown, so the dwell
            // clock starts at this reading rather than at car time 0 (which would open on the first reading).
            st.setSideSinceCarMs(t);
            return;
        }
        if (t - st.getSideSinceCarMs() < Math.round(minutes * 60_000.0)) return;
        maybeOpen(st, "dwell", DWELL, fence, t, out);
    }

    /**
     * Speed (D3), two 2a HoldTrackers: over-limit (km/h strictly above {@code limit_kph}) held {@link #SPEED_HOLD_MS}
     * opens; at-or-below held {@link #SPEED_CLEAR_MS} clears (an over-limit reading resets it). Readings without a
     * usable speed don't count; an unsupported unit yields NOT_APPLICABLE. Side not INSIDE resets both holds.
     */
    private static void speed(FenceState st, FenceReading r, FenceRow fence, long t, List<FenceAction> out) {
        FenceRule rule = rule(fence, "speed");
        if (rule == null) return;
        if (st.getSide() != FenceState.Side.INSIDE) {
            resetSpeed(st);
            return;
        }
        if (r.speedUnitUnsupported()) {
            out.add(FenceAction.notApplicable(SPEED, fence, t,
                    "speed unit '" + r.speedUnit + "' not supported"));
            return;
        }
        Double kph = r.speedKph();
        Double limit = rule.params.get("limit_kph");
        if (kph == null || limit == null) return;
        boolean over = kph > limit;
        if (st.getOpenEventIds().contains(SPEED)) {
            Truth below = over ? Truth.FALSE : Truth.TRUE;
            if (st.getSpeedClearHold().update(below, t, SPEED_CLEAR_MS, SPEED_MAX_GAP_MS)) {
                resetSpeed(st);
                clear(st, SPEED, fence, t, out);
            }
            return;
        }
        HoldTracker hold = st.getSpeedOpenHold();
        if (!over) {
            hold.reset();
            st.setSpeedPeakKph(0.0);
            return;
        }
        boolean complete = hold.update(Truth.TRUE, t, SPEED_HOLD_MS, SPEED_MAX_GAP_MS);
        // trueCount == 1 after update means a new hold started (first TRUE, or restarted after a gap).
        double peak = hold.trueCount == 1 ? kph : Math.max(st.getSpeedPeakKph(), kph);
        st.setSpeedPeakKph(peak);
        if (!complete) return;
        String label = gate(rule, fence, t);
        if (BLOCKED.equals(label)) return;
        st.markOpen(SPEED);
        resetSpeed(st);
        out.add(FenceAction.openSpeed(SPEED, fence, t, label, peak));
    }

    private static void resetSpeed(FenceState st) {
        st.getSpeedOpenHold().reset();
        st.getSpeedClearHold().reset();
        st.setSpeedPeakKph(0.0);
    }

    /** Active-hours gate for an OPEN: null (ungated), the window label, or {@link #BLOCKED}. */
    private static String gate(FenceRule rule, FenceRow fence, long t) {
        if (rule.activeHours == null) return null;
        ZoneId zone = fence.timezone != null ? fence.timezone : ZoneOffset.UTC;
        return rule.activeHours.contains(t, zone) ? rule.activeHours.label() : BLOCKED;
    }

    private static void closeAll(FenceState st, String geofenceId, String name, long t, List<FenceAction> out) {
        for (String eventId : new TreeSet<>(st.getOpenEventIds())) {
            out.add(FenceAction.close(eventId, geofenceId, name, t, FENCE_CHANGED));
        }
    }

    private static void clear(FenceState st, String eventId, FenceRow fence, long t, List<FenceAction> out) {
        if (!st.getOpenEventIds().contains(eventId)) return;
        st.markClosed(eventId);
        out.add(FenceAction.close(eventId, fence.geofenceId, fence.name, t, CLEARED));
    }

    private static void maybeOpen(FenceState st, String type, String eventId, FenceRow fence, long t,
                                  List<FenceAction> out) {
        FenceRule rule = rule(fence, type);
        if (rule == null || st.getOpenEventIds().contains(eventId)) return;
        String label = gate(rule, fence, t);
        if (BLOCKED.equals(label)) return;
        st.markOpen(eventId);
        out.add(FenceAction.open(eventId, fence, t, label));
    }

    private static FenceRule rule(FenceRow fence, String type) {
        for (FenceRule r : fence.rules) {
            if (type.equals(r.type)) return r;
        }
        return null;
    }
}
