// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import com.cms.telemetry.criticalevents.CriticalEventEvaluator.Truth;
import com.cms.telemetry.criticalevents.HoldTracker;

import java.io.Serializable;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * {@code critical_event.vehicle_moved}, form {@code moving_ignition_off} (spec D7). Opens once per episode when, for
 * {@link #HOLD_MS} of car time with at least 2 readings (stage 2a {@link HoldTracker}), ignition is off AND (speed is
 * above 5 mph OR the car is more than 200 m from its parked anchor). The anchor is the location of the last
 * ignition-on reading, set on the first ignition-off reading after it and cleared on the next ignition-on reading;
 * with no ignition-on reading seen (cold start) there is no anchor and speed alone can open. Clears on ignition on for
 * {@link #CLEAR_IGNITION_ON_MS}, or speed 0 at an unchanged location for {@link #CLEAR_STILL_MS}; closes EXPIRED once
 * open for {@link #MAX_OPEN_MS}. On the stationary clear and on EXPIRED the anchor moves to where the car stands, so a
 * closed episode re-opens only after a new move of more than 200 m (or more than 5 mph). Evidence carries a peak speed or a rounded distance, never coordinates (S13).
 * The Should Have form {@code left_home} is not built here.
 */
public final class VehicleMovedEvaluator implements Serializable {
    private static final long serialVersionUID = 1L;

    public static final String EVENT_ID = "critical_event.vehicle_moved";
    public static final String FORM = "moving_ignition_off";
    public static final long HOLD_MS = 60_000L;
    public static final long CLEAR_IGNITION_ON_MS = 30_000L;
    public static final long CLEAR_STILL_MS = 600_000L;
    public static final long MAX_OPEN_MS = 86_400_000L;

    public static final double SPEED_THRESHOLD_MPH = 5.0;
    static final double KM_PER_MILE = 1.609344;
    public static final double ANCHOR_DISTANCE_M = 200.0;
    /** Largest gap between readings inside the open hold: a parked car uploads slowly, so one full hold length. */
    static final long MAX_GAP_MS = HOLD_MS;
    /** "Unchanged location" for the still clear: within this distance of where the car stopped (GPS jitter). */
    static final double STILL_RADIUS_M = 50.0;

    /**
     * Geofencing T7.2: the {@code cms-critical-vehicle_moved} car trigger's {@code postTriggerCollectionDuration}
     * range ({@code compile_critical_campaigns.MOVED_MIN_POST_TRIGGER_MS} / {@code MOVED_MAX_POST_TRIGGER_MS}, pinned by
     * test). The row carries no cloud window, so FWE uploads only what it samples in the P after the trigger: at least
     * the hold plus a 2 s margin, so one upload can open the hold; at most 90 s, which bounds the samples kept per
     * input ({@link #carTriggerSampleBound}). A catalog row outside the range is refused by the engine.
     */
    public static final long CAR_TRIGGER_MIN_POST_MS = HOLD_MS + 2_000L;
    public static final long CAR_TRIGGER_MAX_POST_MS = 90_000L;
    /** The sample rate the per-input bound is sized with (the engine's {@code CAR_TRIGGER_FLOOR_INTERVAL_MS}). It and
     *  the compiled {@code maxSampleCount} (621 for 62 s) assume one sample per 100 ms frame 0x100 (ignition and speed
     *  share it; DBC cycle 100 ms): on a bus delivering 0x100 faster than its cycle, FWE (minimum sampling interval
     *  50 ms) keeps up to twice that many and the newest 621 cover only ~31 s, so no upload could hold 60 s
     *  (review g7b c1 S4). The simulator's cyclic hold and the Meridian DBC keep the 100 ms cycle. */
    static final long CAR_TRIGGER_FLOOR_INTERVAL_MS = 100L;
    /** Largest speed a car-trigger sample may carry (mph; 400 km/h); a larger one is invalid and dropped. */
    static final double CAR_TRIGGER_SPEED_MAX_MPH = 400.0 / KM_PER_MILE;

    public VehicleMovedEvaluator() {}

    /**
     * The most samples per input a car-trigger upload may carry for post-trigger collection {@code postMs}:
     * {@code ceil(postMs / 100) + 1} (the compiler's {@code maxSampleCount} at the 100 ms catalog rate). -1 when
     * {@code postMs} is outside [{@link #CAR_TRIGGER_MIN_POST_MS}, {@link #CAR_TRIGGER_MAX_POST_MS}] (refused).
     */
    public static int carTriggerSampleBound(long postMs) {
        if (postMs < CAR_TRIGGER_MIN_POST_MS || postMs > CAR_TRIGGER_MAX_POST_MS) return -1;
        return (int) ((postMs + CAR_TRIGGER_FLOOR_INTERVAL_MS - 1) / CAR_TRIGGER_FLOOR_INTERVAL_MS + 1);
    }

    /** What {@link #confirmUpload} found: the OPEN (null when the upload's own hold didn't complete) and the
     *  samples it took up to that open (the episode's {@code carTriggerSampleCount}). */
    public static final class UploadResult {
        public final MovedAction open;
        public final int samples;

        UploadResult(MovedAction open, int samples) {
            this.open = open;
            this.samples = samples;
        }
    }

    /**
     * Geofencing T7.2 (review g7b c1 C1): a car-trigger upload's readings judged on their own, in car-time order, on a
     * scratch hold (the shared one is untouched): the speed half of the rule (ignition off and above 5 mph; the
     * upload has no location) held {@link #HOLD_MS} with at least 2 readings and no gap above {@link #MAX_GAP_MS};
     * an ignition-on reading resets it. The upload decides its own window, so a feed reading that already started
     * (and moved past) the shared hold can't keep a complete upload from opening.
     *
     * <p>Readings at or before the last close ({@link VehicleMovedState#getLastCloseCarMs}) are skipped (review g7b
     * c2 W1): a late upload of a tow whose episode the feed already opened and closed can't open it again.
     *
     * <p>With an episode already open, nothing (null open, 0 samples). On completion {@code st} opens at the
     * completing reading (as {@link #evaluate} opens), the shared hold resets, and
     * {@link VehicleMovedState#getLastReadingCarMs} moves up to that reading (later feed readings are taken in
     * order; the upload's later samples are not fed). Otherwise {@code st} is unchanged.
     */
    public UploadResult confirmUpload(List<MovedReading> readings, VehicleMovedState st) {
        if (st.isOpen()) return new UploadResult(null, 0);
        HoldTracker hold = new HoldTracker();
        double peak = 0.0;
        int taken = 0;
        long prev = st.getLastCloseCarMs();
        for (MovedReading r : readings) {
            if (r.ignitionOn == null || r.carTimeMs <= prev) continue;
            prev = r.carTimeMs;
            taken++;
            if (r.ignitionOn) {
                hold.reset();
                continue;
            }
            Double mph = toMph(r.speed, r.speedUnit);
            boolean over = mph != null && mph > SPEED_THRESHOLD_MPH;
            boolean complete = hold.update(over ? Truth.TRUE : Truth.FALSE, r.carTimeMs, HOLD_MS, MAX_GAP_MS);
            if (hold.trueCount <= 1) peak = 0.0;
            if (over) peak = Math.max(peak, mph);
            if (!complete) continue;
            Map<String, Object> ev = new LinkedHashMap<>();
            ev.put("peakSpeedMph", Math.round(peak * 10.0) / 10.0);
            st.getOpenHold().reset();
            st.setHoldPeakMph(0.0);
            st.setOpen(true);
            st.setOpenedAtCarMs(r.carTimeMs);
            st.setStillSinceMs(-1L);
            st.setIgnitionOnSinceMs(-1L);
            st.setLastReadingCarMs(Math.max(st.getLastReadingCarMs(), r.carTimeMs));
            return new UploadResult(new MovedAction(MovedAction.Kind.OPEN, EVENT_ID, FORM, r.carTimeMs, null, ev),
                    taken);
        }
        return new UploadResult(null, taken);
    }

    /**
     * Review g7b c3 W1: an open the shared state still holds but that is over (open for {@link #MAX_OPEN_MS} by car
     * time {@code t}, or {@code closedElsewhere}: the engine's expiry sweep or a ghost reset closed the episode in the
     * store without the evaluator) is closed EXPIRED here, recorded at the expiry instant, so a car-trigger upload
     * after it is judged. Returns the CLOSE, or null when there was nothing to expire.
     */
    public MovedAction expireStale(VehicleMovedState st, long t, boolean closedElsewhere) {
        if (!st.isOpen()) return null;
        long openedAt = st.getOpenedAtCarMs();
        boolean aged = t - openedAt >= MAX_OPEN_MS;
        if (!aged && !closedElsewhere) return null;
        long prevClose = st.getLastCloseCarMs();
        MovedAction a = close(st, aged ? openedAt + MAX_OPEN_MS : t, "EXPIRED", new LinkedHashMap<>());
        // closed in the store at a time the evaluator doesn't know: samples after the open count
        if (!aged) st.setLastCloseCarMs(Math.max(prevClose, openedAt));
        return a;
    }

    /** A car-trigger speed sample's validity: a known unit and 0 to 400 km/h. */
    public static boolean validTriggerSpeed(double speed, String unit) {
        Double mph = toMph(speed, unit);
        return mph != null && mph >= 0.0 && mph <= CAR_TRIGGER_SPEED_MAX_MPH;
    }

    /**
     * Mutates {@code st}. Returns the OPEN / CLOSE actions this reading produces (usually none). A reading at or
     * before the newest one already taken ({@link VehicleMovedState#getLastReadingCarMs}) is skipped (T7.2: the
     * hold takes the upload's samples and the feed in car-time order, each once).
     */
    public List<MovedAction> evaluate(MovedReading r, VehicleMovedState st) {
        List<MovedAction> out = new ArrayList<>(1);
        long t = r.carTimeMs;
        if (r.ignitionOn != null) {
            if (t <= st.getLastReadingCarMs()) return out;
            st.setLastReadingCarMs(t);
        }
        if (st.isOpen() && t - st.getOpenedAtCarMs() >= MAX_OPEN_MS) {
            out.add(close(st, t, "EXPIRED", new LinkedHashMap<>()));
            // Review cycle 1 Critical: the closed episode stays closed where the car now stands; it must move > 200 m
            // from here (or exceed 5 mph) to open again, not re-open 60 s later against the old anchor.
            if (r.lat != null && r.lng != null) reAnchor(st, r.lat, r.lng);
        }
        if (r.ignitionOn == null) {
            return out;
        }
        boolean hasLoc = r.lat != null && r.lng != null;
        if (r.ignitionOn) {
            st.setAnchorSet(false);
            if (hasLoc) {
                st.setLastOnKnown(true);
                st.setLastOnLat(r.lat);
                st.setLastOnLng(r.lng);
            }
            st.getOpenHold().reset();
            if (st.isOpen()) {
                st.setStillSinceMs(-1L);
                if (st.getIgnitionOnSinceMs() < 0) st.setIgnitionOnSinceMs(t);
                if (t - st.getIgnitionOnSinceMs() >= CLEAR_IGNITION_ON_MS) {
                    Map<String, Object> ev = new LinkedHashMap<>();
                    ev.put("clearedBy", "ignition_on");
                    out.add(close(st, t, "CLEARED", ev));
                }
            }
            return out;
        }

        // ignition off
        st.setIgnitionOnSinceMs(-1L);
        if (!st.isAnchorSet() && st.isLastOnKnown()) {
            st.setAnchorSet(true);
            st.setAnchorLat(st.getLastOnLat());
            st.setAnchorLng(st.getLastOnLng());
            st.setLastOnKnown(false);
        }
        Double mph = toMph(r.speed, r.speedUnit);
        if (st.isOpen()) {
            stillClear(r, st, mph, hasLoc, out);
            return out;
        }
        boolean overSpeed = mph != null && mph > SPEED_THRESHOLD_MPH;
        double distM = st.isAnchorSet() && hasLoc
                ? FenceGeometry.haversineKm(st.getAnchorLat(), st.getAnchorLng(), r.lat, r.lng) * 1000.0
                : Double.NaN;
        boolean far = distM > ANCHOR_DISTANCE_M;
        HoldTracker hold = st.getOpenHold();
        boolean complete = hold.update(overSpeed || far ? Truth.TRUE : Truth.FALSE, t, HOLD_MS, MAX_GAP_MS);
        if (hold.trueCount <= 1) st.setHoldPeakMph(0.0);
        if (mph != null && hold.trueCount > 0) st.setHoldPeakMph(Math.max(st.getHoldPeakMph(), mph));
        if (!complete) {
            return out;
        }
        Map<String, Object> ev = new LinkedHashMap<>();
        if (overSpeed) ev.put("peakSpeedMph", Math.round(st.getHoldPeakMph() * 10.0) / 10.0);
        if (far) ev.put("distanceMovedM", (int) (Math.round(distM / 100.0) * 100L));
        hold.reset();
        st.setHoldPeakMph(0.0);
        st.setOpen(true);
        st.setOpenedAtCarMs(t);
        st.setStillSinceMs(-1L);
        out.add(new MovedAction(MovedAction.Kind.OPEN, EVENT_ID, FORM, t, null, ev));
        return out;
    }

    /** While open with ignition off: speed 0 at an unchanged location for {@link #CLEAR_STILL_MS} clears. */
    private static void stillClear(MovedReading r, VehicleMovedState st, Double mph, boolean hasLoc,
                                   List<MovedAction> out) {
        long t = r.carTimeMs;
        if (mph == null || mph > 0.0 || !hasLoc) {
            st.setStillSinceMs(-1L);
            return;
        }
        boolean samePlace = st.getStillSinceMs() >= 0
                && FenceGeometry.haversineKm(st.getStillLat(), st.getStillLng(), r.lat, r.lng) * 1000.0
                <= STILL_RADIUS_M;
        if (!samePlace) {
            st.setStillSinceMs(t);
            st.setStillLat(r.lat);
            st.setStillLng(r.lng);
            return;
        }
        if (t - st.getStillSinceMs() >= CLEAR_STILL_MS) {
            Map<String, Object> ev = new LinkedHashMap<>();
            ev.put("clearedBy", "stationary");
            out.add(close(st, t, "CLEARED", ev));
            // D7 "no anchor movement": the stop location becomes the anchor (review cycle 1 Critical, towed car).
            reAnchor(st, st.getStillLat(), st.getStillLng());
        }
    }

    private static void reAnchor(VehicleMovedState st, double lat, double lng) {
        st.setAnchorSet(true);
        st.setAnchorLat(lat);
        st.setAnchorLng(lng);
    }

    private static MovedAction close(VehicleMovedState st, long t, String status, Map<String, Object> ev) {
        // review g7b c3 W1: an EXPIRED close noticed late is recorded at the expiry instant, not the reading that saw it
        long at = "EXPIRED".equals(status) && st.isOpen() ? Math.min(t, st.getOpenedAtCarMs() + MAX_OPEN_MS) : t;
        st.setLastCloseCarMs(Math.max(st.getLastCloseCarMs(), at));
        st.setOpen(false);
        st.setIgnitionOnSinceMs(-1L);
        st.setStillSinceMs(-1L);
        st.getOpenHold().reset();
        st.setHoldPeakMph(0.0);
        return new MovedAction(MovedAction.Kind.CLOSE, EVENT_ID, FORM, t, status, ev);
    }

    /** Speed in mph, or null when the speed or its unit is unknown. */
    static Double toMph(Double speed, String unit) {
        if (speed == null || speed.isNaN() || unit == null) return null;
        if ("mph".equals(unit)) return speed;
        if ("km/h".equals(unit)) return speed / KM_PER_MILE;
        return null;
    }
}
