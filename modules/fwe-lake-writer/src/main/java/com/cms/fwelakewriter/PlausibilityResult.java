package com.cms.fwelakewriter;

/**
 * Result of a plausibility check on a sample's {@code sample_time}.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T6.1 / spec D4
 *
 * <p>The {@link #reason()} string is written to the {@code error_reason} column in
 * {@code sample_errors} and is a data contract — do not change without a schema migration.
 */
public enum PlausibilityResult {

    /** Sample time is within the configured window; write to the target table. */
    PLAUSIBLE(null),

    /**
     * Sample time is too far in the past (older than
     * {@code store_and_forward.max_time_to_live_seconds + max_age_slack_seconds}).
     * Route to {@code sample_errors} with reason {@code "older_than_max_ttl"}.
     */
    TOO_OLD("older_than_max_ttl"),

    /**
     * Sample time is too far in the future (more than {@code max_ahead_seconds}
     * ahead of received time).
     * Route to {@code sample_errors} with reason {@code "ahead_of_arrival"}.
     */
    TOO_AHEAD("ahead_of_arrival");

    private final String reason;

    PlausibilityResult(String reason) {
        this.reason = reason;
    }

    /**
     * The reason string to write to {@code sample_errors.error_reason}.
     *
     * @return the reason string, or {@code null} for {@link #PLAUSIBLE}
     */
    public String reason() {
        return reason;
    }
}
