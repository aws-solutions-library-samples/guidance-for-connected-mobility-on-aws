package com.cms.fwelakewriter;

import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.*;

/**
 * Tests for Plausibility — plausibility window on sample_time, and
 * PlausibilityResult — reason strings as a data contract.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T6.1 / spec D4
 *
 * <p>Mutation log:
 * <pre>
 * M-P1 (check removed — PLAUSIBLE returned unconditionally):
 *   Change: return PlausibilityResult.PLAUSIBLE always
 *   → test_too_old_sample FAIL ✓ caught
 *   → test_future_sample_beyond_ahead_bound FAIL ✓ caught
 * </pre>
 */
class PlausibilityTest {

    // Plausibility settings from fwe_lake.yaml + a placeholder TTL from fwe_agent.yaml.
    // T6.2 CDK will pass the real TTL; tests use 7 days (604800 s) as a representative value.
    private static final long TTL_SEC           = 604_800L;    // 7 days (placeholder; real from fwe_agent.yaml)
    private static final long SLACK_SEC         = 86_400L;     // max_age_slack_seconds from fwe_lake.yaml
    private static final long MAX_AGE_SEC       = TTL_SEC + SLACK_SEC;  // 8 days total
    private static final long MAX_AHEAD_SEC     = 300L;        // max_ahead_seconds from fwe_lake.yaml

    private static final long RECEIVED_MS = 1_796_200_000_000L;  // arbitrary recent epoch ms

    private final Plausibility p = new Plausibility(MAX_AGE_SEC, MAX_AHEAD_SEC);

    // ── Plausible cases ───────────────────────────────────────────────────────

    @Test
    void test_sample_at_received_time_is_plausible() {
        assertEquals(PlausibilityResult.PLAUSIBLE, p.check(RECEIVED_MS, RECEIVED_MS));
    }

    @Test
    void test_sample_1_second_old_is_plausible() {
        assertEquals(PlausibilityResult.PLAUSIBLE, p.check(RECEIVED_MS - 1_000, RECEIVED_MS));
    }

    @Test
    void test_sample_just_within_max_age_is_plausible() {
        // sample_time exactly at the boundary (not strictly less)
        long boundary = RECEIVED_MS - (MAX_AGE_SEC * 1_000L);
        assertEquals(PlausibilityResult.PLAUSIBLE, p.check(boundary, RECEIVED_MS));
    }

    @Test
    void test_sample_just_within_ahead_bound_is_plausible() {
        long boundary = RECEIVED_MS + (MAX_AHEAD_SEC * 1_000L);
        assertEquals(PlausibilityResult.PLAUSIBLE, p.check(boundary, RECEIVED_MS));
    }

    // ── Too-old cases ─────────────────────────────────────────────────────────

    /**
     * Mutation M-P1: returning PLAUSIBLE unconditionally fails this test.
     */
    @Test
    void test_too_old_sample() {
        long tooOld = RECEIVED_MS - (MAX_AGE_SEC * 1_000L) - 1;
        assertEquals(PlausibilityResult.TOO_OLD, p.check(tooOld, RECEIVED_MS),
                "A sample older than maxAge must return TOO_OLD. "
                + "Mutation M-P1 (remove check) returns PLAUSIBLE → caught.");
    }

    @Test
    void test_sample_30_days_old_is_too_old() {
        // 30 days (2,592,000 s) > 8-day maxAge → TOO_OLD
        long thirtyDaysOld = RECEIVED_MS - 30L * 86_400_000L;
        assertEquals(PlausibilityResult.TOO_OLD, p.check(thirtyDaysOld, RECEIVED_MS));
    }

    // ── Too-far-ahead cases ───────────────────────────────────────────────────

    /**
     * Mutation M-P1: returning PLAUSIBLE unconditionally fails this test.
     */
    @Test
    void test_future_sample_beyond_ahead_bound() {
        long tooAhead = RECEIVED_MS + (MAX_AHEAD_SEC * 1_000L) + 1;
        assertEquals(PlausibilityResult.TOO_AHEAD, p.check(tooAhead, RECEIVED_MS),
                "A sample more than maxAhead seconds in the future must return TOO_AHEAD. "
                + "Mutation M-P1 (remove check) returns PLAUSIBLE → caught.");
    }

    @Test
    void test_sample_1_hour_ahead_is_too_ahead() {
        long oneHourAhead = RECEIVED_MS + 3_600_000L;
        assertEquals(PlausibilityResult.TOO_AHEAD, p.check(oneHourAhead, RECEIVED_MS));
    }

    // ── Constructor bounds ────────────────────────────────────────────────────

    @Test
    void test_negative_max_age_throws() {
        assertThrows(IllegalArgumentException.class, () -> new Plausibility(-1, MAX_AHEAD_SEC));
    }

    @Test
    void test_zero_max_age_throws() {
        assertThrows(IllegalArgumentException.class, () -> new Plausibility(0, MAX_AHEAD_SEC));
    }

    @Test
    void test_zero_max_ahead_throws() {
        assertThrows(IllegalArgumentException.class, () -> new Plausibility(MAX_AGE_SEC, 0));
    }

    @Test
    void test_negative_max_ahead_throws() {
        assertThrows(IllegalArgumentException.class, () -> new Plausibility(MAX_AGE_SEC, -1));
    }

    @Test
    void test_max_age_at_upper_limit_accepted() {
        // 730 days exactly must be accepted
        assertDoesNotThrow(() -> new Plausibility(Plausibility.MAX_AGE_SECONDS_LIMIT, MAX_AHEAD_SEC));
    }

    @Test
    void test_max_age_above_upper_limit_throws() {
        // 730 days + 1 second must be rejected
        assertThrows(IllegalArgumentException.class,
                () -> new Plausibility(Plausibility.MAX_AGE_SECONDS_LIMIT + 1, MAX_AHEAD_SEC));
    }

    @Test
    void test_max_ahead_at_upper_limit_accepted() {
        // 3600 s exactly must be accepted
        assertDoesNotThrow(() -> new Plausibility(MAX_AGE_SEC, Plausibility.MAX_AHEAD_SECONDS_LIMIT));
    }

    @Test
    void test_max_ahead_above_upper_limit_throws() {
        // 3601 s must be rejected
        assertThrows(IllegalArgumentException.class,
                () -> new Plausibility(MAX_AGE_SEC, Plausibility.MAX_AHEAD_SECONDS_LIMIT + 1));
    }

    // ── PlausibilityResult reason strings ────────────────────────────────────
    // These are a data contract (written to sample_errors.error_reason); testing
    // them here ensures mutations that rename the strings are caught.

    @Test
    void test_plausible_has_null_reason() {
        assertNull(PlausibilityResult.PLAUSIBLE.reason(),
                "PLAUSIBLE must have a null reason (it is not an error)");
    }

    @Test
    void test_too_old_reason_is_older_than_max_ttl() {
        assertEquals("older_than_max_ttl", PlausibilityResult.TOO_OLD.reason(),
                "TOO_OLD reason must be 'older_than_max_ttl' (spec D4 / data contract)");
    }

    @Test
    void test_too_ahead_reason_is_ahead_of_arrival() {
        assertEquals("ahead_of_arrival", PlausibilityResult.TOO_AHEAD.reason(),
                "TOO_AHEAD reason must be 'ahead_of_arrival' (spec D4 / data contract)");
    }

    @Test
    void test_check_result_carries_reason() {
        // End-to-end: a check that returns TOO_OLD should carry the right reason.
        long tooOld = RECEIVED_MS - (MAX_AGE_SEC * 1_000L) - 1;
        PlausibilityResult result = p.check(tooOld, RECEIVED_MS);
        assertEquals("older_than_max_ttl", result.reason());

        long tooAhead = RECEIVED_MS + (MAX_AHEAD_SEC * 1_000L) + 1;
        PlausibilityResult result2 = p.check(tooAhead, RECEIVED_MS);
        assertEquals("ahead_of_arrival", result2.reason());
    }
}
