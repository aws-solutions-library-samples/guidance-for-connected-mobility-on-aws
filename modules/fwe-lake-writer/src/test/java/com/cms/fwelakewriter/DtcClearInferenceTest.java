package com.cms.fwelakewriter;

import com.cms.fwedecode.ActiveDtcs;
import com.cms.fwedecode.DecodedUpload;
import com.cms.fwedecode.Sample;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.runtime.checkpoint.OperatorSubtaskState;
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
 * Tests for {@link DtcClearInference} (Flink KeyedProcessFunction).
 *
 * <p>spec: 2026-12-02-fwe-edge-interfaces D-L2C amended / Fix Group 11-L2C T11F.1
 *
 * <p>Mutation log (testing.md § "Mutation testing at the green boundary"):
 * <pre>
 * M1 (drop campaign-name check):
 *   Change: replace `heldCampaign != null &amp;&amp; heldCampaign.equals(uploadCampaign)` with `true`
 *   → test_non_dtc_campaign_does_not_clear FAIL ✓ caught
 *     (non-matching campaign B triggers inference; output size 5 not 4)
 *
 * M2 (drop rule-2 newer-than guard):
 *   Change: replace `held == null || dtcs.snapshotTimeMs > held.f1` with `true`
 *   → test_rule2_late_nonempty_does_not_regress_held FAIL ✓ caught
 *     (late B uploads regress held; subsequent inferences misfired or absent)
 *
 * M3 (infer on first null event):
 *   Change: in case (a), emit synthetic immediately
 *   → test_rule4_needs_two_distinct_events FAIL ✓ caught
 *     (one null-DTC event emits synthetic; size is 3 not 2; activeDtcs non-null)
 *
 * M4 (emit when pending and current collectionEventId are equal):
 *   Change: replace `upload.collectionEventId != pendingId` with
 *           `upload.collectionEventId == pendingId` in case (b)
 *   → test_rule4_same_event_id_does_not_trigger_inference FAIL ✓ caught
 *     (same-eventId null event at later cet triggers inference; size is 4 not 3)
 *
 * M5 (`>` → `>=` in rule 4 pending event-time comparison):
 *   Change: replace `upload.collectionEventTimeMs > pendingMs` with
 *           `upload.collectionEventTimeMs >= pendingMs` in case (b)
 *   → test_rule4_equal_time_no_pending FAIL ✓ caught
 *     (equal-cet event sets pending with M5; next event triggers inference; size 4 not 3)
 *
 * M6 (null campaign matches):
 *   Change: replace `uploadCampaign != null &amp;&amp; uploadCampaign.equals(held.f0)` with
 *           `uploadCampaign == null || uploadCampaign.equals(held.f0)`
 *   → test_null_campaign_never_matches FAIL ✓ caught
 *     (null-campaign upload matches held; two null events trigger inference; size 4 not 3)
 *
 * M7 (remove operator from pipeline):
 *   → test_dtc_clear_inference_is_wired_downstream_of_deduplicator (FweSampleLakeWriterTest) FAIL ✓ caught
 *
 * M8 (rename uid to "dtc-clear-inference-v2"):
 *   → test_dtc_clear_inference_is_wired_downstream_of_deduplicator (FweSampleLakeWriterTest) FAIL ✓ caught
 *
 * M9 (counter not incremented):
 *   Change: remove dtcClearInferred.inc() and dtcClearInferredTestCount++
 *   → test_counter_increments_once_per_inference FAIL ✓ caught
 *     (dtcClearInferredTestCount is 0 instead of 2)
 * </pre>
 */
class DtcClearInferenceTest {

    private KeyedOneInputStreamOperatorTestHarness<String, DecodedUpload, DecodedUpload> harness;

    @BeforeEach
    void setUp() throws Exception {
        harness = makeHarness();
        harness.open();
    }

    @AfterEach
    void tearDown() throws Exception {
        if (harness != null) {
            harness.close();
            harness = null;
        }
    }

    // ── Harness factory ───────────────────────────────────────────────────────

    private static KeyedOneInputStreamOperatorTestHarness<String, DecodedUpload, DecodedUpload>
            makeHarness() throws Exception {
        DtcClearInference fn = new DtcClearInference();
        KeyedProcessOperator<String, DecodedUpload, DecodedUpload> op =
                new KeyedProcessOperator<>(fn);
        KeyedOneInputStreamOperatorTestHarness<String, DecodedUpload, DecodedUpload> h =
                new KeyedOneInputStreamOperatorTestHarness<>(op, u -> u.vin, Types.STRING);
        h.getExecutionConfig().registerTypeWithKryoSerializer(
                DecodedUpload.class, DecodedUploadKryoSerializer.class);
        h.getExecutionConfig().registerTypeWithKryoSerializer(
                Sample.class, SampleKryoSerializer.class);
        return h;
    }

    // ── Helpers ───────────────────────────────────────────────────────────────

    /**
     * Creates a successful DecodedUpload.
     * Uses {@code collectionEventTimeMs} as the {@code collectionEventId} so that
     * events at different times automatically get different IDs (as FWE's real events do).
     * {@code receivedTimeMs = cet + 100} so that M5 (using receivedTimeMs) differs.
     */
    private static DecodedUpload upload(
            String vin,
            String campaignSyncId,
            long cet,
            ActiveDtcs activeDtcs) {
        return new DecodedUpload(
                "vehicle-" + vin,
                vin,
                cet + 100L,
                cet,
                cet,          // collectionEventId = cet so different times ⇒ different IDs
                "decoder1",
                campaignSyncId,
                "sha256-" + vin + "-" + cet,
                null,
                Collections.emptyList(),
                activeDtcs);
    }

    /**
     * Creates an upload with an explicit {@code collectionEventId} (independent of cet).
     * Used for split-event and same-ID tests where cet and eventId must be decoupled.
     */
    private static DecodedUpload uploadWithId(
            String vin,
            String campaignSyncId,
            long cet,
            long collectionEventId,
            ActiveDtcs activeDtcs) {
        return new DecodedUpload(
                "vehicle-" + vin,
                vin,
                cet + 100L,
                cet,
                collectionEventId,
                "decoder1",
                campaignSyncId,
                "sha256-" + vin + "-" + cet + "-" + collectionEventId,
                null,
                Collections.emptyList(),
                activeDtcs);
    }

    /**
     * Creates a successful upload with one double-valued signal sample.
     * Used to verify originals carry their samples through unchanged (W2).
     */
    private static DecodedUpload uploadWithSample(
            String vin,
            String campaignSyncId,
            long cet,
            ActiveDtcs activeDtcs) {
        Sample s = new Sample("vehicle-" + vin, "Engine.Speed", 1, cet, 1500.0,
                "decoder1", campaignSyncId, false);
        return new DecodedUpload(
                "vehicle-" + vin,
                vin,
                cet + 100L,
                cet,
                cet,
                "decoder1",
                campaignSyncId,
                "sha256-" + vin + "-sample-" + cet,
                null,
                List.of(s),
                activeDtcs);
    }

    /** Active DTC upload with one code. */
    private static DecodedUpload withDtcs(String vin, String campaignSyncId, long cet) {
        return upload(vin, campaignSyncId, cet,
                new ActiveDtcs(cet, List.of("P0562")));
    }

    /** FWE-sent empty-codes upload (activeDtcs non-null, codes empty). */
    private static DecodedUpload withEmptyDtcs(String vin, String campaignSyncId, long cet) {
        return upload(vin, campaignSyncId, cet,
                new ActiveDtcs(cet, Collections.emptyList()));
    }

    /** No-DTC upload (activeDtcs == null). */
    private static DecodedUpload noDtc(String vin, String campaignSyncId, long cet) {
        return upload(vin, campaignSyncId, cet, null);
    }

    /** Decode failure (failureReason non-null, activeDtcs null). */
    private static DecodedUpload failed(String vin) {
        return new DecodedUpload(
                vin, vin, 1_000L, 1_000L, 0L, null, null, null,
                "decode-error", Collections.emptyList());
    }

    /** Returns true if the upload is an inferred synthetic empty-DTC row. */
    private static boolean isSynthetic(DecodedUpload u) {
        return u.failureReason == null
                && u.activeDtcs != null
                && u.activeDtcs.codes.isEmpty()
                && u.samples.isEmpty();
    }

    @SuppressWarnings("unchecked")
    private List<StreamRecord<DecodedUpload>> output() {
        return (List<StreamRecord<DecodedUpload>>) (List<?>) harness.extractOutputStreamRecords();
    }

    /** Accesses the DtcClearInference function through the operator for test assertions. */
    @SuppressWarnings("unchecked")
    private DtcClearInference function() {
        return (DtcClearInference)
                ((KeyedProcessOperator<String, DecodedUpload, DecodedUpload>) harness.getOperator())
                        .getUserFunction();
    }

    // ══════════════════════════════════════════════════════════════════════════
    // ── Rule 1: decode failure passes through; state unchanged ────────────────

    /**
     * Rule 1: a decode failure is forwarded unchanged, and state is not modified.
     * Confirmed by showing that two null-DTC events after the failure still trigger
     * the inferred clear (state survived).
     */
    @Test
    void test_rule1_decode_failure_passes_through_state_unchanged() throws Exception {
        harness.processElement(withDtcs("VIN001", "camp@aaa", 1_000L), 0L);
        harness.processElement(failed("VIN001"), 1L);

        List<StreamRecord<DecodedUpload>> mid = output();
        assertEquals(2, mid.size(), "failure must be forwarded");
        assertEquals("decode-error", mid.get(1).getValue().failureReason,
                "forwarded failure must keep its failureReason");

        // State must have survived: two null events trigger inference.
        harness.processElement(noDtc("VIN001", "camp@aaa", 2_000L), 2L);  // pending set
        harness.processElement(noDtc("VIN001", "camp@aaa", 3_000L), 3L);  // case (b)
        List<StreamRecord<DecodedUpload>> all = output();
        // Expected: dtc, failure, noDtc_2000, synthetic_2000, noDtc_3000
        assertEquals(5, all.size(),
                "inferred empty must be emitted after the decode failure (state unchanged)");
        assertTrue(isSynthetic(all.get(3).getValue()),
                "4th output must be the synthetic empty row");
        assertEquals(2_000L, all.get(3).getValue().activeDtcs.snapshotTimeMs,
                "synthetic snapshot time must be the pending event time (2000)");
    }

    // ── Rule 2: non-empty DTC → state updated (if newer), pass through ───────

    @Test
    void test_rule2_non_empty_dtc_updates_state_and_passes_through() throws Exception {
        harness.processElement(withDtcs("VIN001", "camp@aaa", 1_000L), 0L);
        List<StreamRecord<DecodedUpload>> out = output();
        assertEquals(1, out.size(), "non-empty DTC upload must be passed through");
        ActiveDtcs dtcs = out.get(0).getValue().activeDtcs;
        assertNotNull(dtcs, "activeDtcs must be preserved");
        assertFalse(dtcs.codes.isEmpty(), "codes must not be empty");
    }

    /**
     * C1-a: rule-2 newer-than guard.
     * Held at (campA, 2000); late non-empty (campA, 500) must NOT regress held;
     * late null (campA, 600) must NOT set pending (cet 600 &lt; held 2000);
     * live two-event clear at 2100 → 2200 must still fire at 2100.
     *
     * <p>Mutation M2 (drop newer guard): late non-empty at 500 regresses held to 500;
     * late null at 600 sets pending (600 &gt; 500 with M2); next null at 2100 triggers
     * premature inference at 600 — the counts and times differ → test fails.
     */
    @Test
    void test_rule2_late_nonempty_does_not_regress_held() throws Exception {
        harness.processElement(withDtcs("VIN001", "campA@aaa", 2_000L), 0L); // held=(campA, 2000)
        harness.processElement(withDtcs("VIN001", "campA@aaa", 500L),   1L); // late: 500 < 2000 → no update
        harness.processElement(noDtc("VIN001", "campA@aaa", 600L),      2L); // late null: 600 < 2000 → no pending
        harness.processElement(noDtc("VIN001", "campA@aaa", 2_100L),    3L); // live: sets pending
        harness.processElement(noDtc("VIN001", "campA@aaa", 2_200L),    4L); // live: case (b)

        List<StreamRecord<DecodedUpload>> out = output();
        // Expected: dtc_2000, dtc_500(pass-through), noDtc_600, noDtc_2100, synthetic_2100, noDtc_2200
        assertEquals(6, out.size(),
                "M2: late non-empty must not regress held (held stays 2000, not 500)");
        // Synthetic must be at pending time 2100, not 600
        StreamRecord<DecodedUpload> synth = out.get(4);
        assertTrue(isSynthetic(synth.getValue()),
                "5th output must be the synthetic empty row (inference fired at 2100)");
        assertEquals(2_100L, synth.getValue().activeDtcs.snapshotTimeMs,
                "M2: synthetic snapshot time must be 2100 (pending at 2100), not 600");
        // Original noDtc_2200 passes through last
        assertNull(out.get(5).getValue().activeDtcs,
                "last output is the original noDtc_2200 (activeDtcs == null)");
    }

    /**
     * C1-b: late non-empty from a different campaign must not affect held A.
     */
    @Test
    void test_rule2_late_nonempty_different_campaign_does_not_affect_held() throws Exception {
        harness.processElement(withDtcs("VIN001", "campA@aaa", 2_000L), 0L); // held=(campA, 2000)
        harness.processElement(withDtcs("VIN001", "campB@aaa", 500L),   1L); // different campaign, old → no effect

        // campA inference still works: two null events fire at 2100
        harness.processElement(noDtc("VIN001", "campA@aaa", 2_100L), 2L);
        harness.processElement(noDtc("VIN001", "campA@aaa", 2_200L), 3L);

        List<StreamRecord<DecodedUpload>> out = output();
        // Expected: dtc_A_2000, dtc_B_500, noDtc_2100, synthetic_2100, noDtc_2200
        assertEquals(5, out.size(),
                "C1-b: late non-empty from B must not affect held A; inference still fires");
        assertTrue(isSynthetic(out.get(3).getValue()),
                "inference must still fire for campA after a late campB upload");
    }

    /**
     * Rule 2: a DTC upload from the held campaign cancels a pending clear when
     * its snapshot time is strictly newer than the pending event time.
     */
    @Test
    void test_rule2_dtc_cancels_pending_when_newer() throws Exception {
        harness.processElement(withDtcs("VIN001", "camp@aaa", 1_000L), 0L); // held=(camp, 1000)
        harness.processElement(noDtc("VIN001", "camp@aaa", 2_000L), 1L);    // pending=(2000, 2000)
        // DTC upload at snapshot 3000 > pendingMs=2000 → cancels pending
        harness.processElement(withDtcs("VIN001", "camp@aaa", 3_000L), 2L);

        // Pending was cancelled: a single null event now only sets pending (no inference yet)
        harness.processElement(noDtc("VIN001", "camp@aaa", 4_000L), 3L);
        List<StreamRecord<DecodedUpload>> out = output();
        // Expected: dtc_1000, noDtc_2000, dtc_3000, noDtc_4000 (no synthetic yet)
        assertEquals(4, out.size(),
                "pending cancelled by DTC at 3000; no inference after one null at 4000");
        for (StreamRecord<DecodedUpload> r : out) {
            assertFalse(isSynthetic(r.getValue()),
                    "no synthetic must be emitted: pending was cancelled");
        }
    }

    // ── Rule 3: FWE-sent empty → state cleared (if newer), pass through ──────

    @Test
    void test_rule3_fwe_sent_empty_clears_state_and_passes_through() throws Exception {
        harness.processElement(withDtcs("VIN001", "camp@aaa", 1_000L), 0L); // held=(camp, 1000)
        harness.processElement(withEmptyDtcs("VIN001", "camp@aaa", 2_000L), 1L); // 2000>1000 → clear

        List<StreamRecord<DecodedUpload>> mid = output();
        assertEquals(2, mid.size(), "FWE-sent empty must be forwarded");
        ActiveDtcs empty = mid.get(1).getValue().activeDtcs;
        assertNotNull(empty, "FWE-sent empty must keep its activeDtcs object");
        assertTrue(empty.codes.isEmpty(), "FWE-sent empty codes must be empty list (not null)");

        // State was cleared: two null events no longer produce inference
        harness.processElement(noDtc("VIN001", "camp@aaa", 3_000L), 2L);
        harness.processElement(noDtc("VIN001", "camp@aaa", 4_000L), 3L);
        List<StreamRecord<DecodedUpload>> all = output();
        assertEquals(4, all.size(), "no inference after FWE-sent empty cleared state");
        assertNull(all.get(2).getValue().activeDtcs,
                "noDtc_3000 passes through with activeDtcs == null");
        assertNull(all.get(3).getValue().activeDtcs,
                "noDtc_4000 passes through with activeDtcs == null");
    }

    /**
     * Rule 3: a late FWE-sent empty (cet &lt;= held time) must NOT clear state.
     * Held at (camp, 2000); FWE empty at 1000 (older) → state unchanged.
     * Subsequent two-event clear fires normally.
     */
    @Test
    void test_rule3_late_empty_does_not_clear_newer_held() throws Exception {
        harness.processElement(withDtcs("VIN001", "camp@aaa", 2_000L), 0L);     // held=(camp, 2000)
        harness.processElement(withEmptyDtcs("VIN001", "camp@aaa", 1_000L), 1L); // 1000 not > 2000 → no clear
        harness.processElement(noDtc("VIN001", "camp@aaa", 2_100L), 2L);         // pending
        harness.processElement(noDtc("VIN001", "camp@aaa", 2_200L), 3L);         // case (b)

        List<StreamRecord<DecodedUpload>> out = output();
        // Expected: dtc_2000, fweEmpty_1000, noDtc_2100, synthetic_2100, noDtc_2200
        assertEquals(5, out.size(),
                "rule3: late FWE-empty (1000 < 2000) must not clear held; inference fires");
        assertTrue(isSynthetic(out.get(3).getValue()),
                "inference must still fire after a late FWE-empty");
        assertEquals(2_100L, out.get(3).getValue().activeDtcs.snapshotTimeMs,
                "synthetic snapshot time must be 2100 (the pending event time)");
    }

    // ── Rule 4: null activeDtcs + two-event confirmation ─────────────────────

    /**
     * M3 (two-event requirement): one null-DTC event must only set pending, NOT emit.
     *
     * <p>Mutation M3: in case (a), emit synthetic immediately → out.size() == 3,
     * and out[1].activeDtcs is non-null → caught.
     */
    @Test
    void test_rule4_needs_two_distinct_events() throws Exception {
        harness.processElement(withDtcs("VIN001", "camp@aaa", 1_000L), 0L);
        harness.processElement(noDtc("VIN001", "camp@aaa", 2_000L), 1L);

        List<StreamRecord<DecodedUpload>> out = output();
        assertEquals(2, out.size(),
                "M3: one null-DTC event must set pending only, not emit a synthetic");
        assertNull(out.get(1).getValue().activeDtcs,
                "M3 (infer on first event): activeDtcs non-null on first null → caught");
    }

    /**
     * Full rule 4 inference: held, two distinct null events → synthetic emitted at
     * pending event time; both originals pass through unchanged.
     */
    @Test
    void test_rule4_infers_empty_dtc_row() throws Exception {
        harness.processElement(withDtcs("VIN001", "camp@aaa", 1_000L), 0L);
        harness.processElement(noDtc("VIN001", "camp@aaa", 2_000L), 1L);  // pending
        harness.processElement(noDtc("VIN001", "camp@aaa", 3_000L), 2L);  // case (b)

        List<StreamRecord<DecodedUpload>> out = output();
        // Expected: dtc_1000, noDtc_2000, synthetic_at_2000, noDtc_3000
        assertEquals(4, out.size(),
                "rule 4: two-event clear emits 1 synthetic + 2 original null pass-throughs");

        // out[1]: first null, activeDtcs == null (unchanged)
        assertNull(out.get(1).getValue().activeDtcs,
                "first null upload passes through with activeDtcs == null");

        // out[2]: synthetic emitted before the triggering original
        assertTrue(isSynthetic(out.get(2).getValue()),
                "third output must be the synthetic empty row");
        assertEquals(2_000L, out.get(2).getValue().activeDtcs.snapshotTimeMs,
                "synthetic snapshot time must equal the pending event time (2000)");

        // out[3]: second null, activeDtcs == null (unchanged)
        assertNull(out.get(3).getValue().activeDtcs,
                "second null upload passes through with activeDtcs == null");
    }

    /**
     * W3: split event — no false inference.
     * FWE splits one collection event into a null-DTC chunk (signals first) and a
     * DTC chunk (DTCs trailing, same collectionEventId).  The DTC chunk cancels the
     * pending set by the null chunk via rule 2 (same collectionEventId), so no
     * inference fires.
     *
     * <p>Mutation M4 (emit when pendingId == collectionEventId in rule 4):
     * M4 flips case (b)'s condition; but W3's pending is cancelled by rule 2 (not rule 4),
     * so the split-event path does not reach case (b) with M4 either.
     * M4 is specifically caught by test_rule4_same_event_id_does_not_trigger_inference.
     */
    @Test
    void test_rule4_split_event_no_inference() throws Exception {
        final long CET_K1 = 2_000L;
        final long CET_K2 = 3_000L;

        harness.processElement(withDtcs("VIN001", "camp@aaa", 1_000L), 0L); // held
        // null chunk of event k+1 (cet=CET_K1, eventId=CET_K1) → pending
        harness.processElement(noDtc("VIN001", "camp@aaa", CET_K1), 1L);
        // DTC chunk of event k+1 (same eventId=CET_K1) → rule 2 cancels pending
        harness.processElement(withDtcs("VIN001", "camp@aaa", CET_K1), 2L);
        // null chunk of event k+2 → new pending
        harness.processElement(noDtc("VIN001", "camp@aaa", CET_K2), 3L);
        // DTC chunk of event k+2 (same eventId=CET_K2) → rule 2 cancels pending
        harness.processElement(withDtcs("VIN001", "camp@aaa", CET_K2), 4L);

        List<StreamRecord<DecodedUpload>> out = output();
        assertEquals(5, out.size(),
                "W3: split event — all 5 uploads pass through, no synthetic emitted");
        for (StreamRecord<DecodedUpload> r : out) {
            assertFalse(isSynthetic(r.getValue()),
                    "W3: no synthetic empty-DTC row must be emitted for split events");
        }
    }

    /**
     * M4 (emit when pending and current collectionEventId are equal).
     * A null event with the SAME collectionEventId as the pending state (but a later cet)
     * must NOT trigger inference — it is a chunk of the same event.
     *
     * <p>Mutation M4: replace {@code collectionEventId != pendingId} with
     * {@code collectionEventId == pendingId} in case (b).  Then same-ID event at later
     * cet triggers inference → out.size() == 4 not 3 → caught.
     */
    @Test
    void test_rule4_same_event_id_does_not_trigger_inference() throws Exception {
        harness.processElement(withDtcs("VIN001", "camp@aaa", 1_000L), 0L); // held
        // Event k1 sets pending: cet=2000, eventId=2000
        harness.processElement(noDtc("VIN001", "camp@aaa", 2_000L), 1L);
        // Another null with same eventId=2000 (explicitly) but later cet=2001
        // (models a second null chunk of the same collection event)
        harness.processElement(uploadWithId("VIN001", "camp@aaa", 2_001L, 2_000L, null), 2L);

        List<StreamRecord<DecodedUpload>> out = output();
        assertEquals(3, out.size(),
                "M4: same-eventId null must not trigger inference (chunk of pending event)");
        assertNull(out.get(2).getValue().activeDtcs,
                "M4 (flip eventId check): same-ID event activeDtcs would be non-null → caught");
    }

    /**
     * M5 (`&gt;` → `&gt;=` in rule 4 event-time comparison).
     * A null event whose cet equals the held snapshot time must NOT set pending
     * (the rule requires strictly greater).
     *
     * <p>Mutation M5: `&gt;=` allows cet == held → pending set at step 2;
     * next event at 3000 triggers premature inference → out.size() == 4 → caught.
     */
    @Test
    void test_rule4_equal_time_no_pending() throws Exception {
        harness.processElement(withDtcs("VIN001", "camp@aaa", 2_000L), 0L); // held=(camp, 2000)
        harness.processElement(noDtc("VIN001", "camp@aaa", 2_000L), 1L);    // cet == held → no pending
        harness.processElement(noDtc("VIN001", "camp@aaa", 3_000L), 2L);    // sets pending only

        List<StreamRecord<DecodedUpload>> out = output();
        assertEquals(3, out.size(),
                "M5: equal-cet null must not set pending; no inference before a third event");
        for (StreamRecord<DecodedUpload> r : out) {
            assertFalse(isSynthetic(r.getValue()),
                    "M5 (`>=`): equal-time event sets pending; next triggers inference → caught");
        }
    }

    /**
     * M6 (null campaign matches held): null campaignSyncId must never trigger inference.
     * Two null-campaign null-DTC events pass through without setting pending or firing.
     */
    @Test
    void test_null_campaign_never_matches() throws Exception {
        harness.processElement(withDtcs("VIN001", "camp@aaa", 1_000L), 0L); // held=(camp, 1000)

        // Two null-campaign uploads (campaignSyncId=null → campaignName=null → never matches)
        DecodedUpload nc1 = new DecodedUpload(
                "vehicle-VIN001", "VIN001", 2_100L, 2_000L, 2_000L, "decoder1", null,
                "sha256-nc1", null, Collections.emptyList(), null);
        DecodedUpload nc2 = new DecodedUpload(
                "vehicle-VIN001", "VIN001", 3_100L, 3_000L, 3_000L, "decoder1", null,
                "sha256-nc2", null, Collections.emptyList(), null);
        harness.processElement(nc1, 1L);
        harness.processElement(nc2, 2L);

        List<StreamRecord<DecodedUpload>> out = output();
        assertEquals(3, out.size(),
                "M6: two null-campaign uploads must pass through without inference");
        for (StreamRecord<DecodedUpload> r : out) {
            assertFalse(isSynthetic(r.getValue()),
                    "M6 (null matches): null-campaign event would trigger inference → caught");
        }
    }

    // ── Rule 5: null activeDtcs, no held state → pass through ─────────────────

    @Test
    void test_no_state_no_clear() throws Exception {
        harness.processElement(noDtc("VIN001", "camp@aaa", 1_000L), 0L);
        List<StreamRecord<DecodedUpload>> out = output();
        assertEquals(1, out.size(), "no-state upload must be forwarded");
        assertNull(out.get(0).getValue().activeDtcs,
                "M3 (emit with no state): activeDtcs non-null → caught");
    }

    // ── Additional tests ───────────────────────────────────────────────────────

    /**
     * M1: a no-DTC upload from a different campaign passes through unchanged
     * even when state is held from campaign A.
     * Two null events from campB are used so M1 (which would trigger inference for any
     * upload) is properly caught.
     */
    @Test
    void test_non_dtc_campaign_does_not_clear() throws Exception {
        harness.processElement(withDtcs("VIN001", "campA@aaa", 1_000L), 0L);
        harness.processElement(noDtc("VIN001", "campB@aaa", 2_000L), 1L);
        harness.processElement(noDtc("VIN001", "campB@aaa", 3_000L), 2L);

        List<StreamRecord<DecodedUpload>> out = output();
        // Expected: dtc_A, noDtc_B_2000, noDtc_B_3000 — no synthetic
        assertEquals(3, out.size(),
                "M1 (drop campaign check): campB uploads would trigger inference → size 4 → caught");
        assertNull(out.get(1).getValue().activeDtcs,
                "campB upload must pass through with activeDtcs == null");
        assertNull(out.get(2).getValue().activeDtcs,
                "campB upload must pass through with activeDtcs == null");
    }

    /**
     * A no-DTC upload older than the held snapshot does not set pending.
     */
    @Test
    void test_older_upload_does_not_clear() throws Exception {
        harness.processElement(withDtcs("VIN001", "camp@aaa", 2_000L), 0L);
        harness.processElement(noDtc("VIN001", "camp@aaa", 1_000L), 1L); // 1000 < 2000: no pending

        List<StreamRecord<DecodedUpload>> out = output();
        assertEquals(2, out.size(), "older upload must be forwarded, no pending set");
        assertNull(out.get(1).getValue().activeDtcs,
                "older upload must pass through with activeDtcs == null");
    }

    /**
     * After one inference, state is cleared so a third null event does not trigger
     * another inference (M3 / state-clear guard).
     */
    @Test
    void test_second_no_dtc_does_not_clear() throws Exception {
        harness.processElement(withDtcs("VIN001", "camp@aaa", 1_000L), 0L);
        harness.processElement(noDtc("VIN001", "camp@aaa", 2_000L), 1L);  // pending
        harness.processElement(noDtc("VIN001", "camp@aaa", 3_000L), 2L);  // case (b): inference, state cleared
        harness.processElement(noDtc("VIN001", "camp@aaa", 4_000L), 3L);  // no held state → pass through

        List<StreamRecord<DecodedUpload>> out = output();
        // dtc_1000, noDtc_2000, synthetic_2000, noDtc_3000, noDtc_4000
        assertEquals(5, out.size(),
                "after inference state is cleared; noDtc_4000 must pass through without inference");
        assertNull(out.get(4).getValue().activeDtcs,
                "noDtc_4000 must pass through with activeDtcs == null (state was cleared)");
    }

    /**
     * W2: originals always pass through with their own samples; synthetic has empty samples.
     *
     * <p>Mutation M4 (replace original with synthetic): the triggering original upload
     * is suppressed and the synthetic carries the original's samples → isSynthetic() fails
     * on out[2] (non-empty samples) or size() is 3 not 4 → caught.
     */
    @Test
    void test_originals_pass_through_with_samples_synthetic_has_none() throws Exception {
        // All uploads have 1 sample to verify originals are unchanged.
        harness.processElement(uploadWithSample("VIN001", "camp@aaa", 1_000L,
                new ActiveDtcs(1_000L, List.of("P0562"))), 0L);
        harness.processElement(uploadWithSample("VIN001", "camp@aaa", 2_000L, null), 1L); // pending
        harness.processElement(uploadWithSample("VIN001", "camp@aaa", 3_000L, null), 2L); // case (b)

        List<StreamRecord<DecodedUpload>> out = output();
        // dtc_1000(1 sample), noDtc_2000(1 sample), synthetic_at_2000(0 samples), noDtc_3000(1 sample)
        assertEquals(4, out.size(),
                "W2: 4 total outputs (dtc + pending null + synthetic + triggering null)");

        assertEquals(1, out.get(0).getValue().samples.size(), "DTC upload must keep its sample");
        assertEquals(1, out.get(1).getValue().samples.size(), "first null must keep its sample");
        assertNull(out.get(1).getValue().activeDtcs, "first null passes through with activeDtcs=null");

        // Synthetic: empty samples; activeDtcs with empty codes; no failure
        assertTrue(isSynthetic(out.get(2).getValue()), "out[2] must be the synthetic empty row");
        assertEquals(0, out.get(2).getValue().samples.size(),
                "M4 (replace original): synthetic must have empty samples; original samples → caught");

        assertEquals(1, out.get(3).getValue().samples.size(), "second null must keep its sample");
        assertNull(out.get(3).getValue().activeDtcs, "second null passes through with activeDtcs=null");
    }

    @Test
    void test_two_vins_isolated() throws Exception {
        harness.processElement(withDtcs("VIN001", "camp@aaa", 1_000L), 0L); // held for VIN001

        // VIN002 sends two null events — it has no held state → both pass through
        harness.processElement(noDtc("VIN002", "camp@aaa", 2_000L), 1L);
        harness.processElement(noDtc("VIN002", "camp@aaa", 3_000L), 2L);
        List<StreamRecord<DecodedUpload>> mid = output();
        assertEquals(3, mid.size(), "VIN002 null events must be forwarded (no state for VIN002)");
        assertNull(mid.get(1).getValue().activeDtcs, "VIN002 null must pass through");
        assertNull(mid.get(2).getValue().activeDtcs, "VIN002 null must pass through");

        // VIN001 sends two null events → inference fires
        harness.processElement(noDtc("VIN001", "camp@aaa", 2_000L), 3L); // pending
        harness.processElement(noDtc("VIN001", "camp@aaa", 3_000L), 4L); // case (b)
        List<StreamRecord<DecodedUpload>> all = output();
        // dtc_VIN001, noDtc_VIN002_2000, noDtc_VIN002_3000, noDtc_VIN001_2000, synthetic_at_2000, noDtc_VIN001_3000
        assertEquals(6, all.size(), "VIN001 two null events trigger inference");
        assertTrue(isSynthetic(all.get(4).getValue()),
                "VIN001 inferred empty row must have activeDtcs with empty codes");
    }

    @Test
    void test_state_survives_snapshot_restore() throws Exception {
        harness.processElement(withDtcs("VIN001", "camp@aaa", 1_000L), 0L);
        OperatorSubtaskState savedState = harness.snapshot(1L, 0L);
        harness.close();
        harness = null;

        KeyedOneInputStreamOperatorTestHarness<String, DecodedUpload, DecodedUpload> h2 =
                makeHarness();
        h2.initializeState(savedState);
        h2.open();
        try {
            // Two null events after restore → inference fires (state survived)
            h2.processElement(noDtc("VIN001", "camp@bbb", 2_000L), 1L); // pending
            h2.processElement(noDtc("VIN001", "camp@bbb", 3_000L), 2L); // case (b)
            @SuppressWarnings("unchecked")
            List<StreamRecord<DecodedUpload>> out =
                    (List<StreamRecord<DecodedUpload>>) (List<?>) h2.extractOutputStreamRecords();
            // Expected: noDtc_2000 (pending), synthetic_at_2000, noDtc_3000
            assertEquals(3, out.size(), "two null events after restore must trigger inference");
            assertTrue(isSynthetic(out.get(1).getValue()),
                    "second output after restore must be synthetic (emitted before triggering null)");
        } finally {
            h2.close();
        }
    }

    /**
     * Same campaign base name across a re-sync ({@code camp@aaa} → {@code camp@bbb})
     * still triggers the inferred clear (two null events needed).
     */
    @Test
    void test_same_campaign_name_across_resync_still_clears() throws Exception {
        harness.processElement(withDtcs("VIN001", "camp@aaa", 1_000L), 0L); // campaignName="camp"
        harness.processElement(noDtc("VIN001", "camp@bbb", 2_000L), 1L);    // campaignName="camp" → pending
        harness.processElement(noDtc("VIN001", "camp@bbb", 3_000L), 2L);    // case (b)

        List<StreamRecord<DecodedUpload>> out = output();
        assertEquals(3 + 1, out.size(),
                "re-sync keeps same campaign name; two null events trigger inference");
        assertTrue(isSynthetic(out.get(2).getValue()),
                "inferred empty must be emitted for the re-synced campaign");
        assertEquals(2_000L, out.get(2).getValue().activeDtcs.snapshotTimeMs,
                "synthetic snapshot time must be the pending event time (2000)");
    }

    /**
     * The inferred row's {@code activeDtcs.snapshotTimeMs} equals the PENDING event's
     * {@code collectionEventTimeMs} — the first time the absence of DTCs was observed.
     * It must NOT be the triggering upload's cet or receivedTimeMs.
     *
     * <p>Mutation M5 / recevedTimeMs: using triggering.receivedTimeMs (= 3000+100=3100)
     * or triggering.cet (3000) instead of pending.f3 (2000) → assertEquals fails.
     */
    @Test
    void test_inferred_snapshot_time_is_pending_event_time() throws Exception {
        final long pendingCet    = 2_000L;
        final long triggeringCet = 3_000L;

        harness.processElement(withDtcs("VIN001", "camp@aaa", 1_000L), 0L);
        harness.processElement(noDtc("VIN001", "camp@aaa", pendingCet), 1L);    // sets pending at 2000
        harness.processElement(noDtc("VIN001", "camp@aaa", triggeringCet), 2L); // triggers at 3000

        List<StreamRecord<DecodedUpload>> out = output();
        assertEquals(4, out.size());
        // Synthetic is out[2]
        ActiveDtcs inferred = out.get(2).getValue().activeDtcs;
        assertNotNull(inferred, "inferred row must have activeDtcs");
        assertEquals(pendingCet, inferred.snapshotTimeMs,
                "inferred snapshotTimeMs must equal PENDING event time (2000), not "
                + "triggering.cet (" + triggeringCet + ") or receivedTimeMs ("
                + (triggeringCet + 100) + ")");
    }

    /**
     * M9 (counter not incremented): {@code dtcClearInferredTestCount} must equal the
     * number of synthetic rows emitted.
     */
    @Test
    void test_counter_increments_once_per_inference() throws Exception {
        // First inference: held, noDtc_2000, noDtc_3000
        harness.processElement(withDtcs("VIN001", "camp@aaa", 1_000L), 0L);
        harness.processElement(noDtc("VIN001", "camp@aaa", 2_000L), 1L);
        harness.processElement(noDtc("VIN001", "camp@aaa", 3_000L), 2L);
        // Second inference: re-arm held, noDtc_5000, noDtc_6000
        harness.processElement(withDtcs("VIN001", "camp@aaa", 4_000L), 3L);
        harness.processElement(noDtc("VIN001", "camp@aaa", 5_000L), 4L);
        harness.processElement(noDtc("VIN001", "camp@aaa", 6_000L), 5L);

        List<StreamRecord<DecodedUpload>> out = output();
        long synthCount = out.stream().filter(r -> isSynthetic(r.getValue())).count();
        assertEquals(2L, synthCount, "exactly 2 inferences must have been emitted");

        DtcClearInference fn = function();
        assertEquals(2L, fn.dtcClearInferredTestCount,
                "M9 (remove counter.inc()): dtcClearInferredTestCount must be 2 → caught");
    }
}
