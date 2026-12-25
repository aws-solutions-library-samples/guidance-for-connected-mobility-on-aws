package com.cms.fwelakewriter;

/**
 * Plausibility check on a sample's {@code sample_time}.
 *
 * <p>A sample is plausible when its {@code sample_time} falls within the window
 * relative to the upload's IoT Core receive timestamp ({@code received_time}):
 * <pre>
 *   received_time - maxAgeMs ≤ sample_time ≤ received_time + maxAheadMs
 * </pre>
 *
 * <p>The "older than" bound is:
 * <pre>
 *   store_and_forward.max_time_to_live_seconds  (from deployment/config/fwe_agent.yaml, stage 2a)
 *   + max_age_slack_seconds                      (from deployment/config/fwe_lake.yaml)
 * </pre>
 *
 * <p>The "ahead" bound is {@code max_ahead_seconds} from {@code fwe_lake.yaml}.
 *
 * <p>Constructor bounds (fail at startup):
 * <ul>
 *   <li>{@code 0 < maxAgeSec ≤ 63,072,000} (730 days) — prevents integer overflow on
 *       {@code maxAgeSec * 1000} and rejects nonsensical multi-year TTLs.</li>
 *   <li>{@code 0 < maxAheadSec ≤ 3,600} (1 hour) — a vehicle clock that far ahead is
 *       itself a configuration error; spec D4 / fwe_lake.yaml sets 300 s.</li>
 * </ul>
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T6.1 / spec D4
 *
 * <p>Mutation log (testing.md § "Mutation testing at the green boundary"):
 * <pre>
 * M-P1 (check removed — PLAUSIBLE returned unconditionally):
 *   Change: return PlausibilityResult.PLAUSIBLE always (remove the bounds check)
 *   → test_too_old_sample FAIL ✓ caught
 *   → test_future_sample_beyond_ahead_bound FAIL ✓ caught
 * </pre>
 */
public final class Plausibility {

    /** Upper bound for the "older than" limit: 730 days in seconds. */
    public static final long MAX_AGE_SECONDS_LIMIT = 63_072_000L;

    /** Upper bound for the "ahead" limit: 1 hour in seconds. */
    public static final long MAX_AHEAD_SECONDS_LIMIT = 3_600L;

    private final long maxAgeMs;
    private final long maxAheadMs;

    /**
     * @param maxAgeSec   total "older than" bound in seconds: TTL + slack.
     *                    Computed by T6.2 CDK as
     *                    {@code store_and_forward.max_time_to_live_seconds
     *                    + plausibility.max_age_slack_seconds}.
     *                    Must satisfy {@code 0 < maxAgeSec ≤ 63,072,000}.
     * @param maxAheadSec "too far ahead" bound in seconds (from
     *                    {@code fwe_lake.yaml} {@code plausibility.max_ahead_seconds}).
     *                    Must satisfy {@code 0 < maxAheadSec ≤ 3,600}.
     * @throws IllegalArgumentException if either bound is out of range
     */
    public Plausibility(long maxAgeSec, long maxAheadSec) {
        if (maxAgeSec <= 0 || maxAgeSec > MAX_AGE_SECONDS_LIMIT) {
            throw new IllegalArgumentException(
                    "maxAgeSec must be in (0, " + MAX_AGE_SECONDS_LIMIT + "], got " + maxAgeSec);
        }
        if (maxAheadSec <= 0 || maxAheadSec > MAX_AHEAD_SECONDS_LIMIT) {
            throw new IllegalArgumentException(
                    "maxAheadSec must be in (0, " + MAX_AHEAD_SECONDS_LIMIT + "], got " + maxAheadSec);
        }
        this.maxAgeMs   = maxAgeSec   * 1_000L;
        this.maxAheadMs = maxAheadSec * 1_000L;
    }

    /**
     * @param sampleTimeMs  absolute sample timestamp in ms since Unix epoch when the signal
     *                      was captured on the bus.
     * @param receivedTimeMs IoT Core receive timestamp in ms (the {@code "ts"} field
     *                       in the IoT-rule JSON envelope).
     * @return plausibility result
     */
    public PlausibilityResult check(long sampleTimeMs, long receivedTimeMs) {
        // Mutation M-P1: removing this check returns PLAUSIBLE unconditionally;
        // test_too_old_sample and test_future_sample_beyond_ahead_bound catch that.
        if (sampleTimeMs < receivedTimeMs - maxAgeMs) {
            return PlausibilityResult.TOO_OLD;
        }
        if (sampleTimeMs > receivedTimeMs + maxAheadMs) {
            return PlausibilityResult.TOO_AHEAD;
        }
        return PlausibilityResult.PLAUSIBLE;
    }

    public long maxAgeMs()   { return maxAgeMs; }
    public long maxAheadMs() { return maxAheadMs; }
}
