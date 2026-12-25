// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import java.io.Serializable;

/**
 * Per car and rule state of an {@code absence} rule (stage 2b, spec D3). Pure Java, no Flink types, so it can sit in
 * Flink state as a POJO (public no-arg constructor, public fields) or be Java-serialized, like {@link HoldTracker}.
 *
 * <p>The rule matches when the car's last reading had the condition TRUE and then no input-carrying record arrived
 * from the car for {@code absenceMs}. "Input-carrying" means the record has a reading of some loaded rule's input
 * signal; stub records (door events, state messages) don't count as the car talking, because a crashed car's
 * telematics may keep sending them and the alert still matters (review W1). Every input-carrying record goes to
 * {@link #onReading}, including out-of-order and rate-limited ones (they re-arm on the car's current state without
 * changing window state): a TRUE evaluation arms a processing-time timer at {@code procTimeMs + absenceMs}; anything
 * else disarms. A later reading always replaces the timer, so only the latest armed timer can fire.
 *
 * <p>Timer contract for the caller (the engine): after each {@link #onReading}, if {@link #previousTimer()} is not
 * -1, delete that processing-time timer; then, if {@code onReading} returned a time other than -1, register a timer at
 * that time. {@link #onTimer} returns {@link Decision#IGNORE} for any timer that is not the current one, so a missed
 * delete can't fire a match.
 */
public final class AbsenceTracker implements Serializable {
    private static final long serialVersionUID = 1L;

    /** What a fired timer means. */
    public enum Decision {
        /** Not armed, or the timer was replaced or cancelled: do nothing. */
        IGNORE,
        /** The absence completed, but too long ago to notify (freshness cutoff). Disarmed. */
        STALE,
        /** The absence completed in time: match. Disarmed. */
        FIRE
    }

    /** True while a timer is armed after a TRUE reading. */
    public boolean armed;
    /** Car time of the TRUE reading that armed the timer; meaningful only when {@link #armed}. */
    public long lastTrueCarMs;
    /** Processing time of the armed timer; meaningful only when {@link #armed}. */
    public long timerProcMs;

    /** Timer armed before the latest {@link #onReading} call, or -1. Not state: valid only right after the call. */
    private transient long previousTimerProcMs = -1L;

    public AbsenceTracker() {}

    /**
     * Feeds one input-carrying record from the car.
     *
     * @param truth      the form's condition evaluated on this record; TRUE arms, anything else disarms
     * @param carTimeMs  car time of the record
     * @param procTimeMs processing time the record was handled at
     * @param absenceMs  the row's {@code absence_ms}
     * @return the new timer's processing time, or -1 when disarmed. See {@link #previousTimer()} for the timer to
     *         delete.
     */
    public long onReading(CriticalEventEvaluator.Truth truth, long carTimeMs, long procTimeMs, long absenceMs) {
        previousTimerProcMs = armed ? timerProcMs : -1L;
        if (truth != CriticalEventEvaluator.Truth.TRUE) {
            disarm();
            return -1L;
        }
        armed = true;
        lastTrueCarMs = carTimeMs;
        timerProcMs = procTimeMs + absenceMs;
        return timerProcMs;
    }

    /** The timer that was armed before the latest {@link #onReading} call (the caller deletes it), or -1. */
    public long previousTimer() {
        return previousTimerProcMs;
    }

    /**
     * Handles a fired processing-time timer.
     *
     * @param firedProcMs       the fired timer's time
     * @param nowWallMs         wall-clock now
     * @param absenceMs         the row's {@code absence_ms}
     * @param freshnessCutoffMs stage 1's freshness cutoff; STALE when
     *                          {@code nowWallMs - (lastTrueCarMs + absenceMs) > freshnessCutoffMs}
     */
    public Decision onTimer(long firedProcMs, long nowWallMs, long absenceMs, long freshnessCutoffMs) {
        if (!armed || firedProcMs != timerProcMs) return Decision.IGNORE;
        long completedCarMs = lastTrueCarMs + absenceMs;
        disarm();
        if (nowWallMs - completedCarMs > freshnessCutoffMs) return Decision.STALE;
        return Decision.FIRE;
    }

    /**
     * Re-arms after a FIRE whose episode could not be written (store failure): same {@code lastTrueCarMs}, a retry
     * timer at {@code retryProcMs}. {@link #onTimer} then applies freshness again.
     */
    public void retryAt(long lastTrueCarMs, long retryProcMs) {
        armed = true;
        this.lastTrueCarMs = lastTrueCarMs;
        timerProcMs = retryProcMs;
    }

    public void disarm() {
        armed = false;
        lastTrueCarMs = 0L;
        timerProcMs = 0L;
    }
}
