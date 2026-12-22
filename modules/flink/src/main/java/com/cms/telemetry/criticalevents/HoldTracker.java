// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import java.io.Serializable;

/**
 * Per car, rule, form and term state of a {@code hold} rule (stage 2, arch doc § "{@code hold} semantics"). Pure Java,
 * no Flink types, so it can sit in Flink state as a POJO or be Java-serialized.
 *
 * <p>The hold is complete when the condition has been TRUE on every evaluation for at least {@code holdMs} of car
 * time from the first TRUE evaluation, with at least 2 TRUE evaluations and no gap above {@code maxGapMs} between
 * consecutive evaluations. FALSE or UNDEFINED resets. A gap above {@code maxGapMs} restarts the hold at the reading
 * after the gap (that reading counts as the new first TRUE).
 */
public final class HoldTracker implements Serializable {
    private static final long serialVersionUID = 1L;

    /** Car time of the first TRUE evaluation of the current hold; meaningful only when {@link #trueCount} > 0. */
    public long holdStartCarMs;
    /** Car time of the latest TRUE evaluation of the current hold. */
    public long lastTrueCarMs;
    /** TRUE evaluations in the current hold; 0 = no hold in progress. */
    public int trueCount;

    public HoldTracker() {}

    /**
     * Feeds one evaluation. Returns true when the hold is complete on this reading.
     *
     * @param truth     the evaluation result; anything but TRUE resets
     * @param carTimeMs car time of the reading
     * @param holdMs    required held car time (the row's {@code hold_ms})
     * @param maxGapMs  largest allowed gap between consecutive evaluations (largest {@code max_interval_ms} of the
     *                  term's inputs)
     */
    public boolean update(CriticalEventEvaluator.Truth truth, long carTimeMs, long holdMs, long maxGapMs) {
        if (truth != CriticalEventEvaluator.Truth.TRUE) {
            reset();
            return false;
        }
        if (trueCount == 0 || carTimeMs - lastTrueCarMs > maxGapMs) {
            holdStartCarMs = carTimeMs;
            trueCount = 1;
        } else {
            trueCount++;
        }
        lastTrueCarMs = carTimeMs;
        return trueCount >= 2 && carTimeMs - holdStartCarMs >= holdMs;
    }

    public void reset() {
        holdStartCarMs = 0L;
        lastTrueCarMs = 0L;
        trueCount = 0;
    }
}
