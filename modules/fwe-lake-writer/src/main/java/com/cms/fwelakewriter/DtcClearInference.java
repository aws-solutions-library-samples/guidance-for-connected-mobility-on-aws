package com.cms.fwelakewriter;

import com.cms.fwedecode.ActiveDtcs;
import com.cms.fwedecode.DecodedUpload;
import org.apache.flink.api.common.state.StateTtlConfig;
import org.apache.flink.api.common.state.ValueState;
import org.apache.flink.api.common.state.ValueStateDescriptor;
import org.apache.flink.api.common.time.Time;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.api.java.tuple.Tuple4;
import org.apache.flink.configuration.Configuration;
import org.apache.flink.metrics.Counter;
import org.apache.flink.streaming.api.functions.KeyedProcessFunction;
import org.apache.flink.util.Collector;

import java.util.Collections;
import java.util.List;

/**
 * Flink {@link KeyedProcessFunction} that infers one empty {@code active_dtc_snapshots}
 * row (a synthetic upload) when FWE's upload carries no DTC data after a confirmed
 * non-empty DTC campaign, using a two-event confirmation rule to guard against
 * FWE's payload splitting.
 *
 * <p>The stream must be keyed by VIN before connecting this function (between
 * {@code upload-deduplicator} and {@code sample-rows}).
 *
 * <h3>Rules (D-L2C amended)</h3>
 * <ol>
 *   <li>Decode failure ({@code failureReason} non-null): pass through unchanged, state
 *       unchanged.</li>
 *   <li>{@code activeDtcs} non-null and non-empty: original passes through unchanged;
 *       the held (campaign, snapshotTimeMs) state is updated only when no held state
 *       exists or the upload's {@code activeDtcs.snapshotTimeMs} is strictly newer;
 *       any pending clear for the same campaign is cancelled when the DTC upload's
 *       snapshot time is strictly newer than the pending event time, or its
 *       {@code collectionEventId} matches the pending event (split-event guard).</li>
 *   <li>{@code activeDtcs} non-null and empty (FWE-sent empty, unreachable on v1.3.5):
 *       original passes through unchanged; all state is cleared only when
 *       {@code collectionEventTimeMs} is strictly newer than the held snapshot time.</li>
 *   <li>{@code activeDtcs} null, held state exists, same non-null campaign name, and
 *       {@code collectionEventTimeMs} strictly greater than the held snapshot time:
 *       <ul>
 *         <li>(a) if no pending clear is set: record a pending clear with this event's
 *             {@code collectionEventId} and {@code collectionEventTimeMs}.</li>
 *         <li>(b) if a pending clear is set for a <em>different</em>
 *             {@code collectionEventId} whose pending event time is strictly less than
 *             this event's {@code collectionEventTimeMs}: emit one synthetic upload
 *             (empty samples; vehicle context from this upload; both
 *             {@code collectionEventTimeMs} and {@code activeDtcs.snapshotTimeMs} set
 *             to the pending event time); clear all state; increment the
 *             {@code dtcClearInferred} metric counter.</li>
 *         <li>A second chunk of the pending event (same {@code collectionEventId})
 *             changes nothing — the accompanying DTC chunk will cancel the pending via
 *             rule 2, so a split event cannot infer a false clear.</li>
 *       </ul>
 *       The original null-DTC upload <strong>always passes through unchanged</strong>.</li>
 *   <li>Otherwise: pass through unchanged.</li>
 * </ol>
 *
 * <p><strong>Null campaign guard</strong>: a null upload campaign name never matches the
 * held campaign ({@code heldCampaign != null &amp;&amp; heldCampaign.equals(uploadCampaign)}),
 * so uploads without a campaign sync ID are always passed through without changing state.
 *
 * <p>State: one {@link ValueState} of {@code Tuple4<String, Long, Long, Long>} =
 * (heldCampaignName, heldSnapshotMs, pendingCollectionEventId, pendingEventTimeMs).
 * {@code f0 == null} means no held state.
 * {@code f2 == -1L} ({@link #NO_PENDING}) means no pending clear.
 * TTL: 30 days {@code OnCreateAndWrite}.
 *
 * <p>Synthetic upload context: vehicleId, vin, receivedTimeMs, collectionEventId,
 * decoderSyncId, campaignSyncId, contentSha256 are taken from the triggering null-DTC
 * upload.  {@code collectionEventTimeMs} and {@code activeDtcs.snapshotTimeMs} are
 * both set to the pending event time — the first time the absence of DTCs was observed.
 * Samples are empty: the synthetic contributes only to {@code active_dtc_snapshots}.
 *
 * <p>Snapshot restore: this operator carries no state in snapshots produced before it was
 * added to the pipeline; with {@code AllowNonRestoredState=false} the absent operator
 * state is treated as empty, which is correct.
 *
 * <p>spec: 2026-12-02-fwe-edge-interfaces D-L2C amended / Fix Group 11-L2C T11F.1
 *
 * <p>Mutation log (testing.md § "Mutation testing at the green boundary"):
 * <pre>
 * M1 (drop campaign-name check — emit for any no-DTC upload while state is held):
 *   Change: replace `heldCampaign != null &amp;&amp; heldCampaign.equals(uploadCampaign)` with `true`
 *   → test_non_dtc_campaign_does_not_clear FAIL ✓ caught
 *     (non-matching campaign B triggers inference; output size 5 not 4)
 *
 * M2 (drop rule-2 newer-than guard — late non-empty regresses held time):
 *   Change: replace `held == null || dtcs.snapshotTimeMs > held.f1` with `true`
 *   → test_rule2_late_nonempty_does_not_regress_held FAIL ✓ caught
 *     (late non-empty at 500 regresses held from 2000 to 500; subsequent null at 600
 *      sets pending; next null at 2100 triggers premature inference; size differs)
 *
 * M3 (infer on first null event — no two-event confirmation):
 *   Change: in case (a), emit synthetic immediately instead of setting pending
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
 *     (equal-cet null event sets pending with M5-`>=`; next event triggers inference;
 *      size is 4 not 3)
 *
 * M6 (null campaign matches held campaign):
 *   Change: replace `uploadCampaign != null &amp;&amp; uploadCampaign.equals(held.f0)` with
 *           `uploadCampaign == null || uploadCampaign.equals(held.f0)`
 *   → test_null_campaign_never_matches FAIL ✓ caught
 *     (null-campaign upload matches held; two null-campaign events trigger inference;
 *      size is 4 not 3)
 *
 * M7 (remove operator from pipeline):
 *   Change: remove .keyBy.process(new DtcClearInference()) from FweSampleLakeWriter
 *   → test_dtc_clear_inference_is_wired_downstream_of_deduplicator FAIL ✓ caught
 *     (uid "dtc-clear-inference" not found in pipeline transformations)
 *
 * M8 (rename uid to "dtc-clear-inference-v2"):
 *   Change: uid("dtc-clear-inference-v2") in FweSampleLakeWriter.buildPipeline
 *   → test_dtc_clear_inference_is_wired_downstream_of_deduplicator FAIL ✓ caught
 *     (uid "dtc-clear-inference" not found in pipeline transformations)
 *
 * M9 (counter not incremented):
 *   Change: remove dtcClearInferred.inc()
 *   → test_counter_increments_once_per_inference FAIL ✓ caught
 *     (dtcClearInferredTestCount is 0 instead of 2)
 * </pre>
 */
public final class DtcClearInference
        extends KeyedProcessFunction<String, DecodedUpload, DecodedUpload> {

    /** Sentinel value for "no pending clear" stored in state.f2. */
    static final long NO_PENDING = -1L;

    /** TTL for per-VIN state: 30 days. Refreshed on create and write. */
    static final long TTL_DAYS = 30L;

    /**
     * Per-VIN state: Tuple4 of (heldCampaign, heldSnapshotMs, pendingCollectionEventId,
     * pendingEventTimeMs).
     * {@code f0 == null} means no held state.
     * {@code f2 == NO_PENDING} means no pending clear is recorded.
     */
    private transient ValueState<Tuple4<String, Long, Long, Long>> state;

    /** Counts each inferred empty DTC row emitted (Flink metric group counter). */
    private transient Counter dtcClearInferred;

    /**
     * Package-private test-only counter that tracks the number of synthetic rows emitted
     * in this operator instance.  Not serialized; not part of the state contract.
     */
    transient long dtcClearInferredTestCount = 0L;

    @Override
    public void open(Configuration parameters) throws Exception {
        StateTtlConfig ttlConfig = StateTtlConfig
                .newBuilder(Time.days(TTL_DAYS))
                .setUpdateType(StateTtlConfig.UpdateType.OnCreateAndWrite)
                .setStateVisibility(StateTtlConfig.StateVisibility.NeverReturnExpired)
                .cleanupInRocksdbCompactFilter(1000)
                .cleanupIncrementally(10, false)
                .build();

        ValueStateDescriptor<Tuple4<String, Long, Long, Long>> descriptor =
                new ValueStateDescriptor<>(
                        "dtc-clear-state",
                        Types.TUPLE(Types.STRING, Types.LONG, Types.LONG, Types.LONG));
        descriptor.enableTimeToLive(ttlConfig);
        state = getRuntimeContext().getState(descriptor);

        dtcClearInferred = getRuntimeContext().getMetricGroup().counter("dtcClearInferred");
    }

    @Override
    public void processElement(
            DecodedUpload upload,
            Context ctx,
            Collector<DecodedUpload> out) throws Exception {

        // Rule 1: decode failure — pass through, state unchanged.
        if (upload.failureReason != null) {
            out.collect(upload);
            return;
        }

        ActiveDtcs dtcs = upload.activeDtcs;

        // Rule 2: non-null, non-empty DTC codes — update held if newer; cancel any
        //         pending clear from the same campaign.
        if (dtcs != null && !dtcs.codes.isEmpty()) {
            String campaignName = SampleRows.campaignName(upload.campaignSyncId);
            Tuple4<String, Long, Long, Long> held = state.value();
            long pendingId  = (held != null) ? held.f2 : NO_PENDING;
            long pendingMs  = (held != null) ? held.f3 : 0L;
            String heldCamp = (held != null) ? held.f0 : null;
            long heldSnapMs = (held != null) ? held.f1 : 0L;

            // Cancel pending clear when this DTC upload is from the held campaign AND
            // either (a) its snapshot time is strictly newer than the pending event time
            // (DTC confirmed active after the null-DTC event), OR
            // (b) its collectionEventId matches the pending event (split-event: the DTC
            // chunk of the same collection event that set the pending null chunk).
            boolean clearPending = pendingId != NO_PENDING
                    && heldCamp != null && heldCamp.equals(campaignName)
                    && (dtcs.snapshotTimeMs > pendingMs
                        || upload.collectionEventId == pendingId);
            if (clearPending) { pendingId = NO_PENDING; pendingMs = 0L; }

            boolean updateHeld = (held == null || dtcs.snapshotTimeMs > heldSnapMs);
            if (updateHeld || clearPending) {
                String newCamp = updateHeld ? campaignName : heldCamp;
                long   newSnap = updateHeld ? dtcs.snapshotTimeMs : heldSnapMs;
                state.update(Tuple4.of(newCamp, newSnap, pendingId, pendingMs));
            }
            out.collect(upload);
            return;
        }

        // Rule 3: non-null but empty (FWE-sent empty) — clear all state only when the
        //         upload is strictly newer than the held snapshot; pass through unchanged.
        if (dtcs != null) {
            // dtcs.codes.isEmpty() == true (guarded by rule 2 above)
            Tuple4<String, Long, Long, Long> held = state.value();
            if (held != null && held.f0 != null
                    && upload.collectionEventTimeMs > held.f1) {
                state.clear();
            }
            out.collect(upload);
            return;
        }

        // Rule 4: activeDtcs == null — two-event pending confirmation.
        Tuple4<String, Long, Long, Long> held = state.value();
        if (held != null && held.f0 != null) {
            String uploadCampaign = SampleRows.campaignName(upload.campaignSyncId);
            // Null campaign never matches (fail closed per D-L2C amended).
            if (uploadCampaign != null
                    && uploadCampaign.equals(held.f0)
                    && upload.collectionEventTimeMs > held.f1) {

                long pendingId = held.f2;
                long pendingMs = held.f3;

                if (pendingId == NO_PENDING) {
                    // Case (a): first null-DTC event — record pending clear.
                    state.update(Tuple4.of(held.f0, held.f1,
                            upload.collectionEventId, upload.collectionEventTimeMs));
                } else if (upload.collectionEventId != pendingId
                        && upload.collectionEventTimeMs > pendingMs) {
                    // Case (b): second null-DTC event from a different collection event,
                    // strictly newer — emit synthetic empty row at the pending event time.
                    out.collect(buildSynthetic(upload, pendingMs));
                    dtcClearInferred.inc();
                    dtcClearInferredTestCount++;
                    state.clear();
                }
                // else: same collectionEventId as pending → "chunk of pending event,
                // changes nothing" (the DTC chunk will cancel pending via rule 2).
            }
        }

        // Original null-DTC upload always passes through unchanged.
        out.collect(upload);
    }

    /**
     * Builds the synthetic empty-DTC upload representing an inferred clear.
     *
     * <p>Samples are empty so that {@link SampleRows} writes only one DTC row
     * (the inferred empty snapshot) and no {@code signal_samples} /
     * {@code location_samples} rows.  Vehicle context is taken from the triggering
     * null-DTC upload.  Both {@code collectionEventTimeMs} and
     * {@code activeDtcs.snapshotTimeMs} are set to {@code pendingEventMs} — the
     * collection event time of the first null-DTC upload that set the pending state.
     *
     * @param trigger        the null-DTC upload that triggered case (b) inference
     * @param pendingEventMs pending event time (pending.f3 from state)
     * @return synthetic {@link DecodedUpload} representing the inferred empty DTC row
     */
    private static DecodedUpload buildSynthetic(DecodedUpload trigger, long pendingEventMs) {
        return new DecodedUpload(
                trigger.vehicleId,
                trigger.vin,
                trigger.receivedTimeMs,
                pendingEventMs,                                   // collectionEventTimeMs
                trigger.collectionEventId,                        // from triggering upload
                trigger.decoderSyncId,
                trigger.campaignSyncId,
                trigger.contentSha256,
                null,                                             // no failure
                Collections.emptyList(),                          // empty samples
                new ActiveDtcs(pendingEventMs, List.of()));       // inferred empty DTC
    }
}
