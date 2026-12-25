package com.cms.fwedecode;

import java.util.Collections;
import java.util.List;

/**
 * Result of decoding one FleetWise Edge IoT-rule JSON upload.
 *
 * <p>Contains the per-upload context plus all decoded {@link Sample} objects.
 * The {@code receivedTimeMs} is the IoT Core receive timestamp ({@code "ts"} in the
 * outer JSON envelope) and is used by the lake-writer as the {@code received_time}
 * column in {@code sample_errors}.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T4.1 / F7.1a
 */
public final class DecodedUpload {

    /** Resolved vehicle ID (from DDB vin-index) or VIN when no vehicle row exists. */
    public final String vehicleId;

    /** Raw VIN from the outer JSON envelope. */
    public final String vin;

    /** IoT Core receive timestamp in ms since Unix epoch ("ts" field). */
    public final long receivedTimeMs;

    /** VehicleData.collection_event_time_ms_epoch (the absolute event trigger time). */
    public final long collectionEventTimeMs;

    /**
     * VehicleData.collection_event_id interpreted as an unsigned 32-bit integer
     * (via {@link Integer#toUnsignedLong}).  This is a D3 column and part of the
     * dedup key (spec D4).
     */
    public final long collectionEventId;

    /** Decoder sync ID as transmitted in the proto (may carry a {@code @version} tag). */
    public final String decoderSyncId;

    /**
     * Campaign sync ID exactly as transmitted in the proto (full {@code name@h} form).
     * <strong>Not stripped</strong> here; {@code FWTelemetryProcessor} strips it after
     * checking for emptiness (spec D3, review W2 fix).
     * {@code null} when the proto field is absent or empty.
     */
    public final String campaignSyncId;

    /**
     * Lowercase hex SHA-256 of the raw proto bytes (after Snappy decompression and
     * double-wrap unwrapping).  Used as the writer's dedup key (spec D4, review C1 fix).
     * {@code null} on failure.
     */
    public final String contentSha256;

    /**
     * Non-null when this upload failed to decode; {@code null} on success.
     * No sentinel value (e.g. empty {@code decoderSyncId}) is used to signal failure;
     * callers must check this field (review W1 fix).
     */
    public final String failureReason;

    /**
     * {@link #failureReason} when the IoT rule JSON has no {@code data} field or an empty one.
     * The live path skips such input silently, as it did before T4.1; the lake writer still
     * records it in {@code sample_errors}.
     */
    public static final String FAILURE_NO_DATA = "empty or missing data field";

    /** All samples from this upload; never null, empty on a decode failure. */
    public final List<Sample> samples;

    /**
     * Active DTC snapshot decoded from {@code VehicleData.dtc_data}, or {@code null} when
     * the proto field is absent (proto3 default / not set by FWE).
     * A non-null value with an empty {@code codes} list means FWE sent a {@code DtcData}
     * with zero codes — which is distinct from absent (null).
     *
     * <p>spec: 2026-12-02-fwe-edge-interfaces T5.1
     */
    public final ActiveDtcs activeDtcs;

    /**
     * Full constructor used by {@link FweUploadDecoder} when {@code dtc_data} may be present.
     *
     * @param activeDtcs null when {@code VehicleData.dtc_data} was absent; non-null otherwise
     */
    public DecodedUpload(
            String vehicleId,
            String vin,
            long receivedTimeMs,
            long collectionEventTimeMs,
            long collectionEventId,
            String decoderSyncId,
            String campaignSyncId,
            String contentSha256,
            String failureReason,
            List<Sample> samples,
            ActiveDtcs activeDtcs) {
        this.vehicleId = vehicleId;
        this.vin = vin;
        this.receivedTimeMs = receivedTimeMs;
        this.collectionEventTimeMs = collectionEventTimeMs;
        this.collectionEventId = collectionEventId;
        this.decoderSyncId = decoderSyncId;
        this.campaignSyncId = campaignSyncId;
        this.contentSha256 = contentSha256;
        this.failureReason = failureReason;
        this.samples = Collections.unmodifiableList(samples);
        this.activeDtcs = activeDtcs;
    }

    /**
     * Legacy 10-argument constructor kept for the ~10 existing callers in other modules.
     * Equivalent to calling the 11-argument form with {@code activeDtcs = null}.
     */
    public DecodedUpload(
            String vehicleId,
            String vin,
            long receivedTimeMs,
            long collectionEventTimeMs,
            long collectionEventId,
            String decoderSyncId,
            String campaignSyncId,
            String contentSha256,
            String failureReason,
            List<Sample> samples) {
        this(vehicleId, vin, receivedTimeMs, collectionEventTimeMs, collectionEventId,
                decoderSyncId, campaignSyncId, contentSha256, failureReason, samples,
                null /* activeDtcs */);
    }

    @Override
    public String toString() {
        return "DecodedUpload{vin=" + vin
                + ", vehicleId=" + vehicleId
                + ", receivedTimeMs=" + receivedTimeMs
                + ", collectionEventId=" + collectionEventId
                + ", contentSha256=" + contentSha256
                + ", failureReason=" + failureReason
                + ", samples=" + samples.size()
                + ", activeDtcs=" + (activeDtcs == null ? "null"
                        : activeDtcs.snapshotTimeMs + "[" + activeDtcs.codes.size() + "]")
                + "}";
    }
}
