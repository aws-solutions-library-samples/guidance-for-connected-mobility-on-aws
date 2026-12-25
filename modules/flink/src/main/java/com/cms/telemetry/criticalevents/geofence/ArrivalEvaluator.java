// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import java.io.Serializable;
import java.time.LocalDate;
import java.time.LocalDateTime;
import java.time.ZoneId;
import java.time.ZoneOffset;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * Missed arrival (spec D6): a deadline on a vehicle-scoped fence. The rule's window is its {@link FenceRule#activeHours}
 * ({@code days}, {@code start}, {@code end}, local to the fence's zone; a window that crosses midnight belongs to the
 * day it starts, as {@link ActiveHours#contains}). The deadline is the window's end. At the deadline the car either
 * was inside at some point in {@code [start, end]} (nothing) or opens {@code geofence_missed_arrival@<gf>}.
 *
 * <p>Pure: the engine owns the timer, the fence state and the episode store.
 */
public final class ArrivalEvaluator implements Serializable {
    private static final long serialVersionUID = 1L;

    public static final String EVENT_ID = "critical_event.geofence_missed_arrival";
    /** A timer that fires more than this after its deadline opens with {@code notified: false} (D6 freshness). */
    public static final long NOTIFY_WITHIN_MS = 60_000L;
    /** A last location older than this at the deadline is {@code locationStale} (D6, D8). */
    public static final long LOCATION_STALE_MS = 1_800_000L;
    /** Days searched for the next window (a week plus slack for DST and midnight-crossing windows). */
    private static final int SEARCH_DAYS = 9;

    public ArrivalEvaluator() {}

    /** The fence's arrival rule, or null. */
    public static FenceRule arrivalRule(FenceRow fence) {
        if (fence == null || fence.rules == null) return null;
        for (FenceRule r : fence.rules) {
            if ("arrival".equals(r.type) && r.activeHours != null) return r;
        }
        return null;
    }

    private static ZoneId zone(FenceRow fence) {
        return fence.timezone != null ? fence.timezone : ZoneOffset.UTC;
    }

    private static long startOf(ActiveHours h, LocalDate day, ZoneId z) {
        return LocalDateTime.of(day, h.start()).atZone(z).toInstant().toEpochMilli();
    }

    private static long endOf(ActiveHours h, LocalDate day, ZoneId z) {
        LocalDate endDay = h.crossesMidnight() ? day.plusDays(1) : day;
        return LocalDateTime.of(endDay, h.end()).atZone(z).toInstant().toEpochMilli();
    }

    /** The next window end strictly after {@code nowMs}; null when the fence has no arrival rule. */
    public static Long nextDeadlineMs(FenceRow fence, long nowMs) {
        FenceRule r = arrivalRule(fence);
        if (r == null) return null;
        ZoneId z = zone(fence);
        LocalDate d = LocalDateTime.ofInstant(java.time.Instant.ofEpochMilli(nowMs), z).toLocalDate().minusDays(1);
        for (int i = 0; i < SEARCH_DAYS; i++, d = d.plusDays(1)) {
            if (!r.activeHours.startsOn(d.getDayOfWeek())) continue;
            long end = endOf(r.activeHours, d, z);
            if (end > nowMs) return end;
        }
        return null;
    }

    /** The latest window end at or before {@code nowMs} (within the last week); null when none or no arrival rule. */
    public static Long previousDeadlineMs(FenceRow fence, long nowMs) {
        FenceRule r = arrivalRule(fence);
        if (r == null) return null;
        ZoneId z = zone(fence);
        LocalDate d = LocalDateTime.ofInstant(java.time.Instant.ofEpochMilli(nowMs), z).toLocalDate();
        for (int i = 0; i < SEARCH_DAYS; i++, d = d.minusDays(1)) {
            if (!r.activeHours.startsOn(d.getDayOfWeek())) continue;
            long end = endOf(r.activeHours, d, z);
            if (end <= nowMs) return end;
        }
        return null;
    }

    /** The deadline of the window {@code [start, end]} (both inclusive) holding {@code carTimeMs}; null when none. */
    public static Long deadlineOfWindowAt(FenceRow fence, long carTimeMs) {
        Long d = nextDeadlineMs(fence, carTimeMs - 1L);
        if (d == null) return null;
        return carTimeMs >= windowStartMs(fence, d) ? d : null;
    }

    /**
     * Arrival credit (D6): after {@code st} observed a reading at {@code carMs}, a counted reading with the side
     * INSIDE credits the window holding {@code carMs} ({@link FenceState#getArrivalCreditDeadlineMs}). A reading after
     * a deadline and outside any window credits nothing; one in a later window credits that window, never the earlier.
     */
    public static void credit(FenceRow fence, FenceState st, long carMs) {
        if (arrivalRule(fence) == null || st == null) return;
        if (st.getSide() != FenceState.Side.INSIDE || st.getLastReadingCarMs() != carMs) return;
        Long d = deadlineOfWindowAt(fence, carMs);
        if (d != null && d > st.getArrivalCreditDeadlineMs()) st.setArrivalCreditDeadlineMs(d);
    }

    /**
     * Whether the car counts as inside during the window that ends at {@code deadlineMs}: that window holds the
     * state's credit, or the side has been INSIDE since at or before the deadline (parked inside and silent). A
     * later window's credit does not count for an earlier deadline (a late timer after the car arrived late).
     */
    public static boolean insideFor(FenceState st, long deadlineMs) {
        return st.getArrivalCreditDeadlineMs() == deadlineMs
                || (st.getSide() == FenceState.Side.INSIDE && st.getSideSinceCarMs() <= deadlineMs);
    }

    /** The earliest {@link #nextDeadlineMs} over the fences; null when none has an arrival rule. */
    public static Long earliestDeadlineMs(List<FenceRow> fences, long nowMs) {
        Long best = null;
        if (fences == null) return null;
        for (FenceRow f : fences) {
            Long d = nextDeadlineMs(f, nowMs);
            if (d != null && (best == null || d < best)) best = d;
        }
        return best;
    }

    /** The start of the window that ends at {@code deadlineMs}. */
    public static long windowStartMs(FenceRow fence, long deadlineMs) {
        FenceRule r = arrivalRule(fence);
        if (r == null) throw new IllegalArgumentException("fence has no arrival rule");
        ZoneId z = zone(fence);
        LocalDate endDay = LocalDateTime.ofInstant(java.time.Instant.ofEpochMilli(deadlineMs), z).toLocalDate();
        LocalDate startDay = r.activeHours.crossesMidnight() ? endDay.minusDays(1) : endDay;
        return startOf(r.activeHours, startDay, z);
    }

    /** The next window's start after {@code deadlineMs}: an open missed arrival clears there (D6). */
    public static long clearsAtMs(FenceRow fence, long deadlineMs) {
        FenceRule r = arrivalRule(fence);
        if (r == null) throw new IllegalArgumentException("fence has no arrival rule");
        ZoneId z = zone(fence);
        LocalDate d = LocalDateTime.ofInstant(java.time.Instant.ofEpochMilli(deadlineMs), z).toLocalDate()
                .minusDays(1);
        for (int i = 0; i < SEARCH_DAYS; i++, d = d.plusDays(1)) {
            if (!r.activeHours.startsOn(d.getDayOfWeek())) continue;
            long start = startOf(r.activeHours, d, z);
            if (start > deadlineMs) return start;
        }
        return Long.MAX_VALUE;
    }

    /**
     * At a deadline. {@code lastInsideCarMs}: car time of the car's last reading on the fence's INSIDE side (after
     * hysteresis), null if none; {@code lastLocationCarMs}: car time of its last location, null if none;
     * {@code distanceToFenceM}: from that location, null if none. Inside at any time in {@code [start, end]} → no
     * episode. Otherwise open; {@code notified} only when the timer fired within {@link #NOTIFY_WITHIN_MS} of the
     * deadline. Evidence: {@code deadlineMs}, {@code windowStartMs}, {@code distanceToFenceM} (nearest 100 m),
     * {@code lastLocationAgeMs} (at the deadline) and {@code locationStale} (older than 30 min, or no location). No
     * coordinates (S18).
     */
    public Outcome onDeadline(FenceRow fence, long deadlineMs, long firedAtMs, Long lastInsideCarMs,
                              Long lastLocationCarMs, Double distanceToFenceM) {
        long start = windowStartMs(fence, deadlineMs);
        if (lastInsideCarMs != null && lastInsideCarMs >= start && lastInsideCarMs <= deadlineMs) {
            return new Outcome(false, false, EVENT_ID, fence.geofenceId, Collections.emptyMap());
        }
        boolean notified = firedAtMs - deadlineMs <= NOTIFY_WITHIN_MS;
        Map<String, Object> ev = new LinkedHashMap<>();
        ev.put("deadlineMs", deadlineMs);
        ev.put("windowStartMs", start);
        if (distanceToFenceM != null && Double.isFinite(distanceToFenceM)) {
            ev.put("distanceToFenceM", Math.round(Math.max(0.0, distanceToFenceM) / 100.0) * 100L);
        }
        boolean stale;
        if (lastLocationCarMs == null) {
            stale = true;
        } else {
            long age = Math.max(0L, deadlineMs - lastLocationCarMs);
            ev.put("lastLocationAgeMs", age);
            stale = age > LOCATION_STALE_MS;
        }
        ev.put("locationStale", stale);
        return new Outcome(true, notified, EVENT_ID, fence.geofenceId, Collections.unmodifiableMap(ev));
    }

    public static final class Outcome implements Serializable {
        private static final long serialVersionUID = 1L;
        public final boolean open;
        public final boolean notified;
        public final String eventId;
        public final String geofenceId;
        public final Map<String, Object> evidence;

        Outcome(boolean open, boolean notified, String eventId, String geofenceId, Map<String, Object> evidence) {
            this.open = open;
            this.notified = notified;
            this.eventId = eventId;
            this.geofenceId = geofenceId;
            this.evidence = evidence;
        }

        public String subject() { return FenceKeys.subject(eventId, geofenceId); }
    }
}
