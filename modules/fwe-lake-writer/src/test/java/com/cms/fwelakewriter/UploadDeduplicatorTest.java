package com.cms.fwelakewriter;

import com.cms.fwedecode.DecodedUpload;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.streaming.api.operators.KeyedProcessOperator;
import org.apache.flink.streaming.runtime.streamrecord.StreamRecord;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

import java.util.Collections;
import java.util.List;

import static org.junit.jupiter.api.Assertions.*;

/**
 * Tests for UploadDeduplicator (Flink KeyedProcessFunction).
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T6.1 / spec D4 / decisions.md
 * "Dedup key amended (spec D4)"
 *
 * <p>Mutation log:
 * <pre>
 * M-HASH (hash dropped from key — key becomes receivedTimeMs):
 *   Change: seen.contains(upload.contentSha256) →
 *           seen.contains(String.valueOf(upload.receivedTimeMs))
 *   → test_P1_redelivery_different_iot_timestamp_is_duplicate FAIL ✓ caught
 *     (second upload at T+37ms gets a new key; not suppressed → 2 outputs, not 1)
 *   → test_P2_two_parts_same_ms_different_content_both_kept FAIL ✓ caught
 *     (both parts arrive at same ms; second gets keyed out → 1 output, not 2)
 *
 * M-TTL (TTL ignored — StateTtlConfig removed):
 *   Change: removed descriptor.enableTimeToLive(ttlConfig)
 *   → test_same_content_after_ttl_is_kept FAIL ✓ caught
 *     (after TTL the entry never expires; re-submitted upload is still suppressed)
 *
 * M-CLEANUP (background cleanup disabled — expired entries accumulate forever):
 *   Change: remove cleanupInRocksdbCompactFilter+cleanupIncrementally and
 *           re-add .disableCleanupInBackground()
 *   → test_expired_state_is_cleaned_up_incrementally FAIL ✓ caught
 *     (numKeyedStateEntries() stays at 2 instead of dropping to 1)
 * </pre>
 */
class UploadDeduplicatorTest {

    /** Short TTL so TTL tests don't wait 2 h. */
    private static final long TTL_MS = 100L;

    private KeyedOneInputStreamOperatorTestHarness<String, DecodedUpload, DecodedUpload> harness;

    @BeforeEach
    void setUp() throws Exception {
        UploadDeduplicator dedup = new UploadDeduplicator(TTL_MS);
        KeyedProcessOperator<String, DecodedUpload, DecodedUpload> operator =
                new KeyedProcessOperator<>(dedup);
        harness = new KeyedOneInputStreamOperatorTestHarness<>(
                operator,
                u -> u.vin,       // key selector: keyed by VIN
                Types.STRING);
        harness.open();
        // Start processing time at 0; each test that needs a specific start time
        // calls setProcessingTime itself.
    }

    @AfterEach
    void tearDown() throws Exception {
        if (harness != null) {
            harness.close();
            harness = null;
        }
    }

    // ── Helper: create a DecodedUpload for testing ────────────────────────────

    private static DecodedUpload upload(String vin, String contentSha256, long receivedTimeMs) {
        return new DecodedUpload(
                "vehicle-" + vin,  // vehicleId
                vin,               // vin (the Flink key)
                receivedTimeMs,    // receivedTimeMs
                receivedTimeMs,    // collectionEventTimeMs
                0L,                // collectionEventId
                "decoder1",        // decoderSyncId
                null,              // campaignSyncId
                contentSha256,     // contentSha256 — the dedup key within the VIN partition
                null,              // failureReason (success)
                Collections.emptyList());
    }

    /**
     * Extract output records from the harness with the correct element type.
     * The harness's raw return type is wildcard-bounded; this helper does a single
     * unchecked cast in one place.
     */
    @SuppressWarnings("unchecked")
    private List<StreamRecord<DecodedUpload>> output() {
        return (List<StreamRecord<DecodedUpload>>) (List<?>) harness.extractOutputStreamRecords();
    }

    // ── Basic dedup behaviour ─────────────────────────────────────────────────

    @Test
    void test_first_occurrence_is_not_duplicate() throws Exception {
        harness.processElement(upload("VIN001", "hash-a", 1_000L), 0L);
        assertEquals(1, output().size(), "first occurrence must be emitted");
    }

    @Test
    void test_second_occurrence_within_ttl_is_duplicate() throws Exception {
        harness.processElement(upload("VIN001", "hash-a", 1_000L), 0L);
        // advance time but stay within TTL
        harness.setProcessingTime(1_000L + TTL_MS - 1);
        harness.processElement(upload("VIN001", "hash-a", 1_001L), 1L);
        // Only 1 total output: the original. Second is suppressed as a duplicate.
        assertEquals(1, output().size(), "second occurrence within TTL must be suppressed");
    }

    /**
     * Mutation M-TTL: without {@code descriptor.enableTimeToLive(ttlConfig)} in
     * {@link UploadDeduplicator#open}, the state never expires, so a resend after the window
     * is dropped and the state grows without bound.
     *
     * <p>State TTL runs on the harness's TTL clock ({@code setStateTtlProcessingTime}), not on
     * its timer-service clock ({@code setProcessingTime}).
     */
    @Test
    void test_same_content_after_ttl_is_kept() throws Exception {
        harness.setStateTtlProcessingTime(0L);
        harness.processElement(upload("VIN001", "hash-a", 1_000L), 0L);
        harness.setStateTtlProcessingTime(TTL_MS - 1);
        harness.processElement(upload("VIN001", "hash-a", 1_001L), 1L);
        assertEquals(1, output().size(), "inside the window the resend is a duplicate");

        harness.setStateTtlProcessingTime(TTL_MS + 1);
        harness.processElement(upload("VIN001", "hash-a", 1_002L), 2L);
        assertEquals(2, output().size(), "after the window the same content is kept");
    }

    @Test
    void test_different_vins_are_independent() throws Exception {
        harness.processElement(upload("VIN001", "hash-a", 1_000L), 0L);
        harness.processElement(upload("VIN002", "hash-a", 1_000L), 0L);
        // Same hash for two different VINs — both emitted (keyed state is per-VIN).
        assertEquals(2, output().size(),
                "same hash from different VINs must both be emitted");
    }

    @Test
    void test_null_sha256_is_always_forwarded() throws Exception {
        // A failed decode has contentSha256 = null; can't dedup without a hash.
        harness.processElement(upload("VIN001", null, 1_000L), 0L);
        harness.processElement(upload("VIN001", null, 1_000L), 1L);
        assertEquals(2, output().size(), "null-sha256 uploads must always be forwarded");
    }

    @Test
    void test_zero_ttl_throws() {
        assertThrows(IllegalArgumentException.class,
                () -> new UploadDeduplicator(0L));
    }

    // ── DEFAULT_TTL_MS pinning ────────────────────────────────────────────────

    /**
     * Pins {@link UploadDeduplicator#DEFAULT_TTL_MS} to exactly 7,200,000 ms (2 hours).
     *
     * <p>Mutation M-TTL-DEFAULT: changing the constant to 120,000 ms (2 minutes) would
     * make this test fail.
     *
     * <p>spec: 2026-12-01-fwe-every-sample-stored decisions.md "Groups 4-6, cycle 2" W2.
     */
    @Test
    void test_DEFAULT_TTL_MS_is_7200000() {
        assertEquals(7_200_000L, UploadDeduplicator.DEFAULT_TTL_MS,
                "DEFAULT_TTL_MS must be 7,200,000 ms (2 hours). "
                + "M-TTL-DEFAULT (2 min = 120,000 ms) → this test fails.");
    }

    // ── Incremental state cleanup ─────────────────────────────────────────────

    /**
     * Verifies that expired state entries for a VIN that goes quiet are cleaned up by
     * the heap backend's incremental cleanup strategy.
     *
     * <p>Probe design (reviewer's scratch probe committed as a test):
     * <ol>
     *   <li>50 uploads for VIN {@code SILENT} all carrying the same hash → 1 entry in
     *       the MapState for the SILENT key (the other 49 are suppressed as duplicates
     *       within the TTL window).</li>
     *   <li>TTL clock advances past the TTL → SILENT's 1 entry is expired but still
     *       physically in state ({@code disableCleanupInBackground()} would leave it
     *       there forever).</li>
     *   <li>200 uploads for VIN {@code ACTIVE} carrying the same hash → the first write
     *       to ACTIVE's state triggers an incremental cleanup pass that finds and removes
     *       SILENT's expired entry; the remaining 199 are read-only (duplicate) and cause
     *       no further writes.</li>
     *   <li>{@code numKeyedStateEntries()} must be 1 — only ACTIVE's hash remains.</li>
     * </ol>
     *
     * <p>Mutation M-CLEANUP: removing the explicit cleanup calls and re-adding
     * {@code .disableCleanupInBackground()} in {@link UploadDeduplicator#open}
     * disables background cleanup; SILENT's expired entry is never removed and
     * {@code numKeyedStateEntries()} stays at 2 → this test fails.
     */
    @Test
    void test_expired_state_is_cleaned_up_incrementally() throws Exception {
        // Step 1: 50 uploads for VIN SILENT, all with the same hash.
        // Only the first is accepted; the other 49 are suppressed as duplicates.
        harness.setStateTtlProcessingTime(0L);
        for (int i = 0; i < 50; i++) {
            harness.processElement(upload("SILENT", "hash-silent-payload", 1_000L + i), i);
        }

        // Step 2: advance the TTL clock past the TTL so SILENT's entry is expired.
        harness.setStateTtlProcessingTime(TTL_MS + 1);

        // Step 3: 200 uploads for another VIN, all with the same hash.
        // The first write to ACTIVE's state triggers the incremental cleanup that
        // removes SILENT's expired entry.
        for (int i = 0; i < 200; i++) {
            harness.processElement(upload("ACTIVE", "hash-active-payload", 2_000L + i), i);
        }

        // Step 4: SILENT's expired entry must be gone; only ACTIVE's 1 entry remains.
        // Mutation M-CLEANUP: remove explicit cleanup and re-add .disableCleanupInBackground()
        // → incremental strategy disabled → numKeyedStateEntries() stays at 2 → assertion fails.
        assertEquals(1, harness.numKeyedStateEntries(),
                "SILENT's expired entry must be cleaned up by the incremental strategy. "
                + "M-CLEANUP (re-add .disableCleanupInBackground()) → stays at 2 → caught.");
    }

    // ── P1: redelivery property ────────────────────────────────────────────────

    /**
     * <b>P1</b>: a redelivery with an IoT timestamp 37 ms later is a duplicate.
     *
     * <p>FWE's IoT Core QoS-1 redelivery is byte-identical (same proto bytes → same SHA-256)
     * but arrives with a new {@code timestamp()} evaluation.
     * The dedup key is {@code (vin, contentSha256)}, so the new receivedTimeMs is irrelevant.
     *
     * <p>Mutation M-HASH: keying on receivedTimeMs instead of sha256 gives the second
     * upload a fresh key (T+37 ≠ T) → both are emitted → this test fails.
     */
    @Test
    void test_P1_redelivery_different_iot_timestamp_is_duplicate() throws Exception {
        DecodedUpload original    = upload("VIN001", "sha256-payload-abc", 1_000L);
        DecodedUpload redelivered = upload("VIN001", "sha256-payload-abc", 1_037L);  // +37 ms

        harness.processElement(original,    0L);
        harness.processElement(redelivered, 37L);

        List<StreamRecord<DecodedUpload>> out = output();
        assertEquals(1, out.size(),
                "P1: a redelivery with a different IoT timestamp but the same content "
                + "must be suppressed. M-HASH (key on receivedTimeMs) emits both → caught.");
        // The first (original) upload must be the one emitted, not the redelivery.
        assertEquals(original.receivedTimeMs, out.get(0).getValue().receivedTimeMs,
                "the original (receivedTimeMs=1000, not the redelivery at 1037) must be emitted");
    }

    // ── P2: multi-part upload property ────────────────────────────────────────

    /**
     * <b>P2</b>: two parts of one collection event at the same millisecond but with
     * different content are both kept.
     *
     * <p>FWE chunks an oversized upload into multiple parts and re-stamps the same
     * campaign sync ID, event ID and trigger time on every chunk
     * ({@code TelemetryDataSender.h:110-131}).  Each chunk has different payload bytes
     * → different SHA-256 → different dedup key → both emitted.
     *
     * <p>Mutation M-HASH: keying on receivedTimeMs instead of sha256 makes both
     * parts share the same key (same ms) → second is suppressed → 1 output, not 2
     * → this test fails.
     */
    @Test
    void test_P2_two_parts_same_ms_different_content_both_kept() throws Exception {
        long collectionEventMs = 5_000L;
        DecodedUpload part1 = upload("VIN001", "sha256-chunk-1", collectionEventMs);
        DecodedUpload part2 = upload("VIN001", "sha256-chunk-2", collectionEventMs);  // same ms

        harness.processElement(part1, 0L);
        harness.processElement(part2, 0L);

        assertEquals(2, output().size(),
                "P2: two upload parts with the same IoT timestamp but different content "
                + "must both be emitted. M-HASH (key on receivedTimeMs) suppresses "
                + "the second → 1 output → caught.");
    }
}
