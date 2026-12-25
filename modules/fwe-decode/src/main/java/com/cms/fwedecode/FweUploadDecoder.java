package com.cms.fwedecode;

import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.CapturedSignal;
import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.DtcData;
import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.VehicleData;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.*;

/**
 * Decodes one FleetWise Edge IoT-rule JSON upload into a {@link DecodedUpload}.
 *
 * <p>Input format (IoT Core rule JSON):
 * <pre>
 * {"vehicleId":"VIN","ts":1234567890123,"data":"base64(snappy(proto))"}
 * </pre>
 * FWE may double-wrap: the outer {@code data} field is itself a JSON string
 * containing the real base64 protobuf.
 *
 * <p>For each {@link CapturedSignal}:
 * <pre>
 *   sample_time_ms = VehicleData.collection_event_time_ms_epoch
 *                    + CapturedSignal.relative_time_ms
 * </pre>
 *
 * <p>{@code relative_time_ms} is a signed 64-bit integer (sint64 in the proto):
 * negative means the sample was collected before the trigger event, positive after.
 * Mutation guard: a decoder that ignores {@code relative_time_ms} produces all
 * samples in the same upload with identical sample_times — the golden test catches
 * this by asserting that at least one upload has signals with differing sample_times.
 *
 * <p>On any failure path the resolvers are <em>not</em> called, and
 * {@link DecodedUpload#failureReason} is non-null (review W1 fix).
 *
 * <p>Snappy decompression is capped at {@link #DEFAULT_SNAPPY_CAP} (16 MiB) by default
 * to prevent memory exhaustion from a crafted upload claiming a 2 GiB uncompressed
 * length (security-review.md Groups 4-6 Suggestion 1).
 * A claim above the cap produces failure reason {@code snappy_length_over_cap}.
 * Payloads that are not valid Snappy fall through to raw bytes as before.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T4.1 / F7.1a / T7.0
 */
public final class FweUploadDecoder {

    private static final Logger LOG = LoggerFactory.getLogger(FweUploadDecoder.class);
    private static final ObjectMapper MAPPER = new ObjectMapper();

    /** Default cap on Snappy uncompressed length: 16 MiB (security-review Groups 4-6, S1). */
    static final int DEFAULT_SNAPPY_CAP = 16 * 1024 * 1024; // 16,777,216

    /** Failure reason when the claimed Snappy uncompressed length exceeds the cap. */
    static final String FAILURE_SNAPPY_LENGTH_OVER_CAP = "snappy_length_over_cap";

    private final SignalNameResolver signalNames;
    private final VehicleIdResolver vehicleIds;
    private final int snappyCap;

    /**
     * @param signalNames resolves signal IDs to names; use {@link NoopSignalNameResolver}
     *                    in tests that need no DDB connectivity.
     * @param vehicleIds  resolves raw VINs to CMS vehicleIds; pass a lambda
     *                    {@code vin -> vin} in tests.
     */
    public FweUploadDecoder(SignalNameResolver signalNames, VehicleIdResolver vehicleIds) {
        this(signalNames, vehicleIds, DEFAULT_SNAPPY_CAP);
    }

    /**
     * Constructor with an explicit Snappy cap.
     * Use in tests to verify the bomb-probe logic with a small cap.
     *
     * @param snappyCap maximum allowed Snappy uncompressed length in bytes
     */
    public FweUploadDecoder(SignalNameResolver signalNames, VehicleIdResolver vehicleIds,
                            int snappyCap) {
        this.signalNames = signalNames;
        this.vehicleIds = vehicleIds;
        this.snappyCap = snappyCap;
    }

    /**
     * The units {@code decoderSyncId}'s snapshot decodes ({@link SignalNameResolver#vssUnits}); readers convert an
     * OLD snapshot's samples and drop an UNKNOWN one's converted IDs with {@link VssUnitConversions} (spec
     * 2026-12-07 D11).
     */
    public SignalNameResolver.VssUnits vssUnits(String decoderSyncId) {
        return signalNames.vssUnits(decoderSyncId);
    }

    /**
     * Decodes one IoT-rule JSON line.
     *
     * @param iotRuleJson one line from the {@code fw-telemetry-raw} Kafka topic
     * @return decoded upload; {@code samples} is empty on a parse failure, never null;
     *         {@link DecodedUpload#failureReason} is null on success.
     */
    public DecodedUpload decode(String iotRuleJson) {
        try {
            JsonNode wrapper = MAPPER.readTree(iotRuleJson);
            String base64Data = wrapper.path("data").asText("");
            String vin = wrapper.path("vehicleId").asText("");
            long ts = wrapper.path("ts").asLong(0L);

            if (base64Data.isEmpty()) {
                // No resolver call on failure path (review W1 fix).
                return failedUpload(vin, ts, DecodedUpload.FAILURE_NO_DATA);
            }

            // Handle double-wrapping: the outer "data" field may be a JSON string
            // whose value is itself the real base64 payload.
            //
            // W3 fix (review-g4-6-cycle2.md Warning 3 / decisions.md Groups 4-6 cycle 2):
            // A Snappy-compressed payload whose uncompressed length is exactly 123 bytes
            // has first compressed byte 0x7B = '{' (the varint encoding of 123).  The old
            // first-byte check sent those compressed bytes to readTree, which threw, and the
            // whole upload was dropped.  Fix: treat the bytes as a JSON object only when they
            // successfully parse as a JSON object *with a text "data" field*.  On any parse
            // failure (or missing/non-text "data") fall through and treat the bytes as the
            // payload directly — Snappy will handle them in the next step.
            //
            // This is an accepted exception to T5.1's no-output-change rule: such an upload
            // was dropped as a failure before T4.1 and is now decoded (golden case 26).
            // An inner JSON wrapper with no "data" field is a failure (golden case 27, T7.0).
            // See decisions.md "Groups 4-6, cycle 2" W3 and "Groups 4-6, cycle 3" S1a.
            //
            // T7.0 (review-g4-6-cycle3.md Suggestion 1b / S1b):
            // Only MAPPER.readTree is inside the try block.  The inner Base64 decode is
            // OUTSIDE the try so a malformed inner base64 propagates as an
            // IllegalArgumentException (which the outer catch turns into a failure reason),
            // rather than being swallowed and re-thrown as InvalidProtocolBufferException.
            //
            // Mutation guard: if the first-byte check is restored (original buggy check
            // without try-catch on the parse failure), the 123-byte Snappy case below
            // catches it — test_123_byte_snappy_proto_decoded FAIL when mutant applied.
            byte[] dataBytes = Base64.getDecoder().decode(base64Data);
            if (dataBytes.length > 0 && dataBytes[0] == '{') {
                String innerBase64 = null; // set only when a valid double-wrap header is found
                try {
                    JsonNode inner = MAPPER.readTree(dataBytes);
                    String innerData = inner.isObject() ? inner.path("data").asText(null) : null;
                    if (innerData != null) {
                        // Valid double-wrap: inner JSON object with a text "data" field.
                        innerBase64 = innerData;
                        if (inner.has("vehicleId")) vin = inner.path("vehicleId").asText("");
                        if (inner.has("ts")) ts = inner.path("ts").asLong(ts);
                    }
                    // else: JSON parsed but no text "data" field → treat bytes as payload.
                } catch (Exception ignored) {
                    // Not valid JSON (e.g. Snappy payload with 0x7B first byte) → treat
                    // dataBytes as the payload directly; Snappy step follows.
                }
                if (innerBase64 != null) {
                    // Inner Base64 decode is OUTSIDE the try block (T7.0 S1b):
                    // a malformed inner base64 throws IllegalArgumentException here,
                    // which is caught by the outer catch and becomes the failure reason.
                    dataBytes = Base64.getDecoder().decode(innerBase64);
                }
            }

            // Decompress with Snappy; fail fast on a claimed length above the cap
            // (T7.0, security-review Groups 4-6 Suggestion 1).
            // Fall through to raw bytes when the bytes are not valid Snappy.
            //
            // Mutation guard: cap check removed → test_snappy_bomb_probe_fails_with_reason
            // passes without OOM but the reason is null → assertion catches it.
            byte[] protoBytes;
            try {
                int claimedLen = org.xerial.snappy.Snappy.uncompressedLength(
                        dataBytes, 0, dataBytes.length);
                if (claimedLen > snappyCap) {
                    return failedUpload(vin, ts, FAILURE_SNAPPY_LENGTH_OVER_CAP);
                }
                protoBytes = org.xerial.snappy.Snappy.uncompress(dataBytes);
            } catch (Exception e) {
                // Not valid Snappy (e.g. raw proto bytes, inner JSON) → fall through.
                protoBytes = dataBytes;
            }

            // contentSha256 is the hash of proto bytes AFTER Snappy decompression
            // and double-wrap unwrapping — this is the writer's dedup key (spec D4).
            // Mutation MD8: computing the hash before Snappy produces a different value
            // for Snappy-compressed payloads — caught by test_snappy_hash_is_of_uncompressed_bytes.
            String contentSha256 = sha256Hex(protoBytes);

            VehicleData vehicleData = VehicleData.parseFrom(protoBytes);
            long collectionEventTimeMs = vehicleData.getCollectionEventTimeMsEpoch();
            // collection_event_id is uint32 in the proto; use Integer.toUnsignedLong so values
            // above Integer.MAX_VALUE are not sign-extended to negative longs.
            long collectionEventId = Integer.toUnsignedLong(vehicleData.getCollectionEventId());
            String decoderSyncId = vehicleData.getDecoderSyncId();

            // Keep the full campaignSyncId (name@h) — do NOT strip here (review W2 fix).
            // FWTelemetryProcessor (F7.1b) strips it after the emptiness check.
            String campaignSyncId = vehicleData.getCampaignSyncId();
            if (campaignSyncId == null || campaignSyncId.isEmpty()) {
                campaignSyncId = null;
            }

            // Resolvers are only called on the success path.
            Map<Integer, String> nameMap = signalNames.resolve(decoderSyncId);
            String vehicleId = vehicleIds.resolve(vin);

            List<Sample> samples = new ArrayList<>();
            for (CapturedSignal cs : vehicleData.getCapturedSignalsList()) {
                // sample_time = collection event time + per-signal relative offset.
                // relative_time_ms is sint64 and may be negative (pre-trigger samples).
                long sampleTimeMs = collectionEventTimeMs + cs.getRelativeTimeMs();

                // Complex-typed signal: primitive_type_in_signal (field 10) is set
                // instead of the legacy signal_id (field 2).
                // Mutation MD2 (double-wrap branch removed) would cause the protoBytes
                // parse to fail; MD3 (Snappy removed) likewise.
                boolean complexType = cs.getPrimitiveTypeCase()
                        == CapturedSignal.PrimitiveTypeCase.PRIMITIVE_TYPE_IN_SIGNAL;
                int signalId = complexType
                        ? cs.getPrimitiveTypeInSignal().getSignalId()
                        : cs.getSignalId();

                // Mutation MD6: a decoder that ignores resolved names always uses
                // "signal_<id>" — caught by test_name_resolution_via_resolver.
                String name = nameMap.getOrDefault(signalId, "signal_" + signalId);

                Sample sample;
                if (cs.getSignalValueCase() == CapturedSignal.SignalValueCase.STRING_VALUE) {
                    sample = new Sample(vehicleId, name, signalId, sampleTimeMs,
                            cs.getStringValue(), decoderSyncId, campaignSyncId, complexType);
                } else {
                    sample = new Sample(vehicleId, name, signalId, sampleTimeMs,
                            cs.getDoubleValue(), decoderSyncId, campaignSyncId, complexType);
                }
                samples.add(sample);
            }

            return new DecodedUpload(vehicleId, vin, ts,
                    collectionEventTimeMs, collectionEventId, decoderSyncId, campaignSyncId,
                    contentSha256, null /* failureReason = null on success */, samples,
                    buildActiveDtcs(vehicleData, collectionEventTimeMs));

        } catch (Exception e) {
            // T7.0 (security-review Groups 4-6 Suggestion 2): route exception messages
            // through LogSanitizer to prevent log-line injection from car-supplied bytes.
            LOG.warn("FweUploadDecoder.decode failed: {} — {}",
                    e.getClass().getSimpleName(),
                    LogSanitizer.sanitize(String.valueOf(e.getMessage())));
            String vinFallback = "";
            long tsFallback = 0L;
            String failureReason = e.getClass().getSimpleName();
            if (e.getMessage() != null) failureReason += ": " + e.getMessage();
            try {
                JsonNode n = MAPPER.readTree(iotRuleJson);
                vinFallback = n.path("vehicleId").asText("");
                tsFallback = n.path("ts").asLong(0L);
            } catch (Exception ignored) {
                // best-effort extraction for the error record
            }
            // No resolver call on the failure path (review W1 fix).
            return failedUpload(vinFallback, tsFallback, failureReason);
        }
    }

    // ── Helpers ───────────────────────────────────────────────────────────────

    /**
     * Returns {@link ActiveDtcs} when {@code VehicleData.dtc_data} is present (i.e. the
     * proto field is set, even if its {@code active_dtc_codes} list is empty).
     * Returns {@code null} when {@code dtc_data} is absent (proto3 default / not set).
     *
     * <p>{@code snapshotTimeMs = collectionEventTimeMs + DtcData.relative_time_ms}.
     * {@code relative_time_ms} is sint64 and may be negative.
     *
     * <p>Codes are stored in proto wire order, exactly as sent — no case change, no
     * trimming, duplicates kept.
     *
     * <p>Mutation guards:
     * <ul>
     *   <li>MUTANT-DTC-CASE: upper/lower-casing a code on the way in →
     *       {@code test_dtc_codes_exact_strings} FAIL</li>
     *   <li>MUTANT-DTC-EMPTY-TO-NULL: returning null when codes is empty →
     *       {@code test_dtc_zero_codes_non_null_empty_list} FAIL</li>
     *   <li>MUTANT-DTC-IGNORE-RELATIVE: ignoring relative_time_ms →
     *       {@code test_dtc_snapshot_time_uses_relative_time_ms} FAIL</li>
     *   <li>MUTANT-DTC-REVERSE-ORDER: reversing codes list →
     *       {@code test_dtc_codes_exact_strings} FAIL</li>
     * </ul>
     *
     * <p>spec: 2026-12-02-fwe-edge-interfaces T5.1
     */
    private static ActiveDtcs buildActiveDtcs(VehicleData vd, long collectionEventTimeMs) {
        if (!vd.hasDtcData()) {
            return null;
        }
        DtcData dtc = vd.getDtcData();
        long snapshotTimeMs = collectionEventTimeMs + dtc.getRelativeTimeMs();
        // codes: preserve wire order, case, duplicates exactly
        return new ActiveDtcs(snapshotTimeMs, new java.util.ArrayList<>(dtc.getActiveDtcCodesList()));
    }

    /**
     * Returns a failed upload with no samples and no resolver call.
     * {@code vehicleId} is set to {@code vin} since we cannot resolve without DDB.
     */
    private DecodedUpload failedUpload(String vin, long ts, String failureReason) {
        return new DecodedUpload(vin, vin, ts, ts, 0L, "", null, null,
                failureReason, Collections.emptyList());
    }

    /**
     * Returns the lowercase hex SHA-256 of {@code bytes}.
     * Package-private so tests can compute expected values.
     */
    static String sha256Hex(byte[] bytes) {
        try {
            byte[] hash = MessageDigest.getInstance("SHA-256").digest(bytes);
            StringBuilder sb = new StringBuilder(64);
            for (byte b : hash) sb.append(String.format("%02x", b & 0xff));
            return sb.toString();
        } catch (NoSuchAlgorithmException e) {
            throw new IllegalStateException("SHA-256 not available", e);
        }
    }
}
