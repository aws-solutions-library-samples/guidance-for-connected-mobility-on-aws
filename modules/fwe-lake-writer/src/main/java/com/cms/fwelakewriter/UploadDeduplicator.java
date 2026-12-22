package com.cms.fwelakewriter;

import com.cms.fwedecode.DecodedUpload;
import org.apache.flink.api.common.state.MapState;
import org.apache.flink.api.common.state.MapStateDescriptor;
import org.apache.flink.api.common.state.StateTtlConfig;
import org.apache.flink.api.common.time.Time;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.configuration.Configuration;
import org.apache.flink.streaming.api.functions.KeyedProcessFunction;
import org.apache.flink.util.Collector;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

/**
 * Flink {@link KeyedProcessFunction} that deduplicates FWE uploads by content hash.
 *
 * <p>The stream must be keyed by VIN before connecting this function.  Within each
 * VIN partition, the function tracks the SHA-256 of every upload's decoded proto bytes
 * in Flink keyed {@link MapState} with a 2-hour TTL.
 *
 * <p><b>What this window covers</b>: near-time redeliveries — MQTT QoS-1 retransmits
 * from the vehicle and IoT-rule retries.  These arrive byte-identical within seconds of
 * the original and are suppressed.
 *
 * <p><b>What this window does NOT cover</b>: a store-and-forward resend after a lost
 * PUBACK.  FWE checkpoints a record as sent only when the send succeeds
 * ({@code StreamForwarder.cpp:198-208}); a publish that reached IoT Core but whose
 * acknowledgement was lost is resent byte-identical on the next connection — which, for
 * a car that went offline, can be days later, well past the 2-hour window.  Such an
 * upload is stored again.  Exact-count readers should dedup on the natural row key
 * {@code (vehicle_id, campaign_sync_id, collection_event_id, signal_id, sample_time)}.
 *
 * <p><b>Dedup key</b>: {@code (vin [Flink key], contentSha256 [MapState key])}.
 * <ul>
 *   <li>A QoS-1 redelivery from IoT Core carries a new {@code timestamp()} but
 *       byte-identical proto content → same SHA-256 → suppressed.</li>
 *   <li>Two consecutive chunks of an oversized upload (FWE
 *       {@code TelemetryDataSender.h:110-131}) carry the same sync ID, event ID and
 *       trigger time but different proto bytes → different SHA-256 → both emitted.</li>
 * </ul>
 *
 * <p>Uploads with a null {@code contentSha256} (decode failure) are always forwarded
 * without being recorded in state.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T6.1 / spec D4 / decisions.md
 * "Groups 4-6, cycle 2" W2.
 *
 * <p>Mutation log (testing.md § "Mutation testing at the green boundary"):
 * <pre>
 * M-HASH (hash dropped from key — key becomes receivedTimeMs):
 *   Change: seen.contains(upload.contentSha256) → seen.contains(String.valueOf(upload.receivedTimeMs))
 *   → test_P2_two_parts_same_ms_different_content_both_kept FAIL ✓ caught
 *   → test_P1_redelivery_different_iot_timestamp_is_duplicate FAIL ✓ caught
 *
 * M-TTL (TTL ignored — state never expires):
 *   Change: removed StateTtlConfig from the descriptor (no TTL set)
 *   → test_same_content_after_ttl_is_kept FAIL ✓ caught
 *
 * M-CLEANUP (background cleanup disabled — expired entries accumulate forever):
 *   Change: remove cleanupInRocksdbCompactFilter+cleanupIncrementally and
 *           re-add .disableCleanupInBackground()
 *   → test_expired_state_is_cleaned_up_incrementally FAIL ✓ caught
 *     (numKeyedStateEntries() stays at 2 instead of dropping to 1)
 * </pre>
 */
public final class UploadDeduplicator extends KeyedProcessFunction<String, DecodedUpload, DecodedUpload> {

    private static final Logger LOG = LoggerFactory.getLogger(UploadDeduplicator.class);

    /** Default TTL: 2 hours. Covers the max FWE checkpoint interval + network jitter. */
    public static final long DEFAULT_TTL_MS = 2L * 3_600_000L;

    private final long ttlMs;

    /**
     * State: for the current VIN, the set of content SHA-256 hashes seen within the TTL.
     * Key = contentSha256; value = Boolean.TRUE (the value is irrelevant; presence is what matters).
     */
    private transient MapState<String, Boolean> seen;

    public UploadDeduplicator() {
        this(DEFAULT_TTL_MS);
    }

    /**
     * Constructor with a custom TTL — primarily for testing with shortened windows.
     *
     * @param ttlMs TTL in milliseconds; must be &gt; 0
     */
    public UploadDeduplicator(long ttlMs) {
        if (ttlMs <= 0) {
            throw new IllegalArgumentException("ttlMs must be > 0, got " + ttlMs);
        }
        this.ttlMs = ttlMs;
    }

    @Override
    public void open(Configuration parameters) throws Exception {
        // Mutation M-TTL: removing StateTtlConfig here means state never expires;
        // test_same_content_after_ttl_is_kept catches it.
        //
        // Mutation M-CLEANUP: re-adding .disableCleanupInBackground() after the lines
        // below disables both cleanup strategies and causes expired entries to accumulate;
        // test_expired_state_is_cleaned_up_incrementally catches it.
        StateTtlConfig ttlConfig = StateTtlConfig
                .newBuilder(Time.milliseconds(ttlMs))
                .setUpdateType(StateTtlConfig.UpdateType.OnCreateAndWrite)
                .setStateVisibility(StateTtlConfig.StateVisibility.NeverReturnExpired)
                // Managed Flink (Kinesis Data Analytics) uses RocksDB; this removes expired
                // entries during RocksDB compaction, once every 1000 entries traversed.
                .cleanupInRocksdbCompactFilter(1000)
                // Heap backend (used in unit tests): on each state write, iterate up to 10
                // entries globally and remove any that have expired.
                .cleanupIncrementally(10, false)
                .build();

        MapStateDescriptor<String, Boolean> descriptor = new MapStateDescriptor<>(
                "dedup-seen-sha256", Types.STRING, Types.BOOLEAN);
        descriptor.enableTimeToLive(ttlConfig);

        seen = getRuntimeContext().getMapState(descriptor);
    }

    @Override
    public void processElement(
            DecodedUpload upload,
            Context ctx,
            Collector<DecodedUpload> out) throws Exception {

        String sha256 = upload.contentSha256;
        if (sha256 == null) {
            // Cannot dedup without a hash (decode failure); forward unconditionally.
            out.collect(upload);
            return;
        }

        // Mutation M-HASH: keying on receivedTimeMs here instead of sha256 causes P2 to fail.
        if (seen.contains(sha256)) {
            LOG.debug("Dedup: suppressing duplicate upload vin={} sha256={}", upload.vin, sha256);
        } else {
            seen.put(sha256, Boolean.TRUE);
            out.collect(upload);
        }
    }
}
