// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import java.io.Serializable;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.meridian.ota.v1.OtaState;
import com.meridian.ota.v1.OtaStatus;
import com.meridian.ota.v1.ReasonCode;
import com.meridian.ota.v1.TargetStatus;

import software.amazon.awssdk.awscore.exception.AwsErrorDetails;
import software.amazon.awssdk.awscore.exception.AwsServiceException;
import software.amazon.awssdk.core.exception.SdkClientException;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.ConditionalCheckFailedException;
import software.amazon.awssdk.services.dynamodb.model.ProvisionedThroughputExceededException;
import software.amazon.awssdk.services.dynamodb.model.RequestLimitExceededException;
import software.amazon.awssdk.services.dynamodb.model.UpdateItemRequest;

/**
 * Records and pure helpers of the OTA status app (SDV OTA v1a "Flink apps" OtaStatusProcessor, D7, D29, D31): the
 * Flink-side copies of {@code OtaStatus} and critical events (no protobuf objects travel between operators), the
 * {@code ota-vehicle-status} write, and the {@code WaveHalted} record published to {@code ota-control}.
 */
public final class OtaStatusRecords {

    private static final ObjectMapper MAPPER = new ObjectMapper();

    private OtaStatusRecords() {
    }

    /** One decoded {@code OtaStatus} from car {@code vin}. */
    public static final class StatusEvent implements Serializable {
        private static final long serialVersionUID = 1L;
        public final String vin;
        public final String offerId;
        public final String campaignId;
        public final OtaState state;
        public final long seq;
        public final long carTimeMs;
        public final int progressPct;
        /** Proto enum name of the reason code. */
        public final String reasonCode;
        /** Per-target results in car order, already validated and capped by {@link #perTargetOf}; never null. */
        public final List<TargetResult> perTarget;

        public StatusEvent(String vin, String offerId, String campaignId, OtaState state, long seq, long carTimeMs,
                int progressPct, String reasonCode) {
            this(vin, offerId, campaignId, state, seq, carTimeMs, progressPct, reasonCode, List.of());
        }

        public StatusEvent(String vin, String offerId, String campaignId, OtaState state, long seq, long carTimeMs,
                int progressPct, String reasonCode, List<TargetResult> perTarget) {
            this.vin = vin;
            this.offerId = offerId;
            this.campaignId = campaignId;
            this.state = state;
            this.seq = seq;
            this.carTimeMs = carTimeMs;
            this.progressPct = progressPct;
            this.reasonCode = reasonCode;
            this.perTarget = perTarget == null ? List.of() : List.copyOf(perTarget);
        }

        /** The {@code OtaStatus} the VIN stage's {@code seq} check reads. */
        OtaStatus toProto() {
            return OtaStatus.newBuilder().setOfferId(offerId).setCampaignId(campaignId).setSeq(seq).build();
        }
    }

    /**
     * One {@code TargetStatus} of an {@code OtaStatus}: {@code state} as {@link #stateName} ({@code INSTALLED}),
     * {@code reason} as the proto enum name;
     * {@code reason} is null when the car left it unset ({@code REASON_CODE_UNSPECIFIED}).
     */
    public static final class TargetResult implements Serializable {
        private static final long serialVersionUID = 1L;
        public final String targetId;
        public final String state;
        public final String fromVersion;
        public final String toVersion;
        public final String reason;

        public TargetResult(String targetId, String state, String fromVersion, String toVersion, String reason) {
            this.targetId = targetId;
            this.state = state;
            this.fromVersion = fromVersion;
            this.toVersion = toVersion;
            this.reason = reason;
        }
    }

    /** Input of the VIN-keyed stage: a status or an OPEN critical-event episode. Exactly one field is set. */
    @org.apache.flink.api.common.typeinfo.TypeInfo(OtaTypes.Factory.class)
    public static final class VinInput implements Serializable {
        private static final long serialVersionUID = 1L;
        public final String vin;
        public final StatusEvent status;
        /** Car-time ms the episode opened; meaningful when {@link #status} is null. */
        public final long openedAtCarMs;
        /** De-duplication key of the episode ({@link #episodeDedupKey}); null for a status. */
        public final String episodeKey;

        VinInput(String vin, StatusEvent status, long openedAtCarMs, String episodeKey) {
            this.vin = vin;
            this.status = status;
            this.openedAtCarMs = openedAtCarMs;
            this.episodeKey = episodeKey;
        }

        public static VinInput status(StatusEvent s) {
            return new VinInput(s.vin, s, 0L, null);
        }

        /** An episode without forwarder {@code episodeKey} or {@code alertCode}: keyed by its open time alone. */
        public static VinInput critical(String vin, long openedAtCarMs) {
            return critical(vin, openedAtCarMs, episodeDedupKey(null, null, openedAtCarMs));
        }

        public static VinInput critical(String vin, long openedAtCarMs, String episodeKey) {
            return new VinInput(vin, null, openedAtCarMs, episodeKey);
        }
    }

    /**
     * Per-car de-duplication key of a critical-event episode: the forwarder's {@code episodeKey} when present, else
     * {@code (alertCode, openedAtCarMs)}. Prefixed so the two forms never collide.
     */
    public static String episodeDedupKey(String episodeKey, String alertCode, long openedAtCarMs) {
        if (episodeKey != null && !episodeKey.isEmpty()) {
            return "k:" + episodeKey;
        }
        return "a:" + (alertCode == null ? "" : alertCode) + "#" + openedAtCarMs;
    }

    /** Input of the wave-keyed stage, keyed by {@code <campaignId>#<wave>}. */
    @org.apache.flink.api.common.typeinfo.TypeInfo(OtaTypes.Factory.class)
    public static final class WaveInput implements Serializable {
        private static final long serialVersionUID = 1L;
        public final String campaignId;
        public final int wave;
        public final String vin;
        /** Null for a critical event. */
        public final OtaState state;
        /** Cloud ms of the state change, or car ms of the critical episode. */
        public final long atMs;
        /**
         * Car ms of the status ({@code carTimeMs}); 0 when unknown or the car reported its clock unsynchronised. For a
         * critical event, equal to {@link #atMs}.
         */
        public final long carMs;
        /** De-duplication key of a critical episode ({@link #episodeDedupKey}); null for a status. */
        public final String episodeKey;

        /** A record whose car time equals {@code atMs} (tests, and the offers map, which reads neither). */
        public WaveInput(String campaignId, int wave, String vin, OtaState state, long atMs) {
            this(campaignId, wave, vin, state, atMs, atMs,
                    state == null ? episodeDedupKey(null, null, atMs) : null);
        }

        public WaveInput(String campaignId, int wave, String vin, OtaState state, long atMs, long carMs,
                String episodeKey) {
            this.campaignId = campaignId;
            this.wave = wave;
            this.vin = vin;
            this.state = state;
            this.atMs = atMs;
            this.carMs = carMs;
            this.episodeKey = episodeKey;
        }

        public String waveKey() {
            return OtaSyncRecords.waveKey(campaignId, wave);
        }
    }

    /** One record for {@code ota-control}: compacted key and JSON value. */
    @org.apache.flink.api.common.typeinfo.TypeInfo(OtaTypes.Factory.class)
    public static final class ControlOut implements Serializable {
        private static final long serialVersionUID = 1L;
        public final String key;
        public final String json;

        public ControlOut(String key, String json) {
            this.key = key;
            this.json = json;
        }
    }

    /**
     * Converts one {@code ota-status} Kafka record (key = thing name, value = {@code OtaStatus}) via
     * {@link OtaStatusProcessor#decodeStatus}. Returns null, never throws, for a malformed value (counted as
     * {@link OtaMetrics#STATUS_MALFORMED}) or a record without a key, {@code offerId} or {@code campaignId}.
     */
    public static StatusEvent toStatusEvent(byte[] key, byte[] value, OtaMetrics metrics) {
        OtaStatus s = OtaStatusProcessor.decodeStatus(value, metrics);
        if (s == null) {
            return null;
        }
        if (key == null || key.length == 0 || !validOfferId(s.getOfferId()) || !validCampaignId(s.getCampaignId())) {
            metrics.inc(OtaMetrics.STATUS_MALFORMED);
            return null;
        }
        OtaState state = s.getState();
        if (state == OtaState.UNRECOGNIZED || state == OtaState.OTA_STATE_UNSPECIFIED) {
            metrics.inc(OtaMetrics.STATUS_MALFORMED);
            return null;
        }
        return new StatusEvent(OtaSyncRecords.vinFor(new String(key, StandardCharsets.UTF_8)), s.getOfferId(),
                s.getCampaignId(), state, s.getSeq(), s.getCarTimeMs(), s.getProgressPct(), s.getReasonCode().name(),
                perTargetOf(s, metrics));
    }

    /**
     * A {@code campaignId} the status app accepts from a car: {@link OtaOfferIds}' rule, printable ASCII and 1 to
     * {@link OtaOfferIds#MAX_BYTES} bytes (security cycle 1 flink-status W3). Anything else is dropped before any state,
     * membership load or table call.
     */
    public static boolean validCampaignId(String campaignId) {
        if (campaignId == null || campaignId.isEmpty() || campaignId.length() > OtaOfferIds.MAX_BYTES) {
            return false;
        }
        for (int i = 0; i < campaignId.length(); i++) {
            char c = campaignId.charAt(i);
            if (c < 0x20 || c > 0x7e) {
                return false;
            }
        }
        return true;
    }

    /** An {@code offerId} the status app accepts from a car: 1 to {@link OtaOfferIds#MAX_BYTES} UTF-8 bytes. */
    public static boolean validOfferId(String offerId) {
        if (offerId == null || offerId.isEmpty() || offerId.length() > OtaOfferIds.MAX_BYTES) {
            return false;
        }
        return offerId.getBytes(StandardCharsets.UTF_8).length <= OtaOfferIds.MAX_BYTES;
    }

    /**
     * The loggable form of a car-supplied id: its length and the first 8 hex characters of its SHA-256, never the id
     * itself (a car chooses it: any length, newlines included).
     */
    public static String redact(String id) {
        if (id == null) {
            return "len=0";
        }
        byte[] digest;
        try {
            digest = java.security.MessageDigest.getInstance("SHA-256").digest(id.getBytes(StandardCharsets.UTF_8));
        } catch (java.security.NoSuchAlgorithmException e) {
            throw new IllegalStateException("SHA-256 unavailable", e);
        }
        StringBuilder out = new StringBuilder("len=").append(id.length()).append(" sha256=");
        for (int i = 0; i < 4; i++) {
            out.append(String.format("%02x", digest[i] & 0xff));
        }
        return out.toString();
    }

    /** A status whose {@code ota-vehicle-status} write DynamoDB refused as invalid (a poison record): dropped. */
    public static final String STATUS_WRITE_REJECTED = "StatusWriteRejected";
    /** A slide tick whose campaign-table call still failed after {@link #DDB_ATTEMPTS}: re-evaluated next tick. */
    public static final String CAMPAIGN_TABLE_UNAVAILABLE = "CampaignTableUnavailable";
    /** Attempts of one DynamoDB call on a retryable error (throttling, 5xx, client timeout). */
    static final int DDB_ATTEMPTS = 3;
    /** Sleep before attempt 2 and 3. */
    private static final long[] DDB_BACKOFF_MS = {50L, 100L};

    /** True for DynamoDB's {@code ValidationException} (an invalid request: retrying cannot help). */
    public static boolean isValidation(Throwable e) {
        if (!(e instanceof AwsServiceException)) {
            return false;
        }
        AwsErrorDetails d = ((AwsServiceException) e).awsErrorDetails();
        return d != null && "ValidationException".equals(d.errorCode());
    }

    /** True for an error a retry can fix: throttling, a 5xx, or an SDK client error (timeouts, I/O). */
    public static boolean isRetryable(Throwable e) {
        if (e instanceof ConditionalCheckFailedException || isValidation(e)) {
            return false;
        }
        if (e instanceof SdkClientException) {
            return true;
        }
        if (e instanceof AwsServiceException) {
            AwsServiceException a = (AwsServiceException) e;
            return a instanceof ProvisionedThroughputExceededException || a instanceof RequestLimitExceededException
                    || a.isThrottlingException() || a.statusCode() >= 500;
        }
        return false;
    }

    /**
     * Runs {@code call}, retrying a {@link #isRetryable retryable} error up to {@link #DDB_ATTEMPTS} attempts in all
     * with a short backoff; the last error is thrown. Any other error is thrown at once.
     */
    static <T> T withRetry(java.util.function.Supplier<T> call) {
        for (int attempt = 1;; attempt++) {
            try {
                return call.get();
            } catch (RuntimeException e) {
                if (attempt >= DDB_ATTEMPTS || !isRetryable(e)) {
                    throw e;
                }
                try {
                    Thread.sleep(DDB_BACKOFF_MS[attempt - 1]);
                } catch (InterruptedException interrupted) {
                    Thread.currentThread().interrupt();
                    throw e;
                }
            }
        }
    }

    /** Counted once per status that carried a {@code TargetStatus} without {@code target_id} (entry dropped). */
    public static final String PER_TARGET_MALFORMED = "PerTargetMalformed";
    /** Counted once per status whose {@code per_target} exceeded {@link #MAX_PER_TARGET} entries. */
    public static final String PER_TARGET_TRUNCATED = "PerTargetTruncated";

    /** Most per-target entries one {@code ota-vehicle-status} item holds (item size; manifests have far fewer). */
    public static final int MAX_PER_TARGET = 64;

    /**
     * The {@code per_target} list of {@code s} in car order: an entry without {@code target_id} is dropped
     * ({@link #PER_TARGET_MALFORMED} counted once per status); past {@link #MAX_PER_TARGET} entries the rest
     * are dropped ({@link #PER_TARGET_TRUNCATED} counted once).
     */
    static List<TargetResult> perTargetOf(OtaStatus s, OtaMetrics metrics) {
        List<TargetResult> out = new ArrayList<>();
        boolean malformed = false;
        boolean truncated = false;
        for (TargetStatus t : s.getPerTargetList()) {
            if (t.getTargetId().isEmpty()) {
                malformed = true;
                continue;
            }
            if (out.size() >= MAX_PER_TARGET) {
                truncated = true;
                continue;
            }
            ReasonCode r = t.getReason();
            // Same form as the top-level state attribute (stateName); an unknown value stays UNRECOGNIZED.
            String st = t.getState() == OtaState.UNRECOGNIZED ? "UNRECOGNIZED" : stateName(t.getState());
            out.add(new TargetResult(t.getTargetId(), st, t.getFromVersion(), t.getToVersion(),
                    r == ReasonCode.REASON_CODE_UNSPECIFIED ? null : r.name()));
        }
        if (malformed) {
            metrics.inc(PER_TARGET_MALFORMED);
        }
        if (truncated) {
            metrics.inc(PER_TARGET_TRUNCATED);
        }
        return out;
    }

    /** The DynamoDB list of maps for {@code perTarget}; empty strings and an unset reason are omitted. */
    static AttributeValue perTargetAttribute(List<TargetResult> perTarget) {
        List<AttributeValue> items = new ArrayList<>(perTarget.size());
        for (TargetResult t : perTarget) {
            Map<String, AttributeValue> m = new LinkedHashMap<>();
            putIfNotEmpty(m, "targetId", t.targetId);
            putIfNotEmpty(m, "state", t.state);
            putIfNotEmpty(m, "fromVersion", t.fromVersion);
            putIfNotEmpty(m, "toVersion", t.toVersion);
            putIfNotEmpty(m, "reason", t.reason);
            items.add(AttributeValue.builder().m(m).build());
        }
        return AttributeValue.builder().l(items).build();
    }

    private static void putIfNotEmpty(Map<String, AttributeValue> m, String name, String value) {
        if (value != null && !value.isEmpty()) {
            m.put(name, AttributeValue.builder().s(value).build());
        }
    }

    /**
     * Parses an {@code ota-critical-events} record from the forwarder ({@code vehicleId} = VIN, {@code alertCode},
     * {@code openedAtCarMs}, optional {@code episodeKey}); null for anything malformed. The episode's de-duplication
     * key is {@code episodeKey} when present, else {@code (alertCode, openedAtCarMs)}.
     */
    public static VinInput parseCritical(String json) {
        if (json == null) {
            return null;
        }
        try {
            JsonNode n = MAPPER.readTree(json);
            String vin = n.path("vehicleId").asText("");
            long opened = n.path("openedAtCarMs").asLong(0);
            if (vin.isEmpty() || opened <= 0) {
                return null;
            }
            JsonNode key = n.path("episodeKey");
            JsonNode code = n.path("alertCode");
            return VinInput.critical(vin, opened, episodeDedupKey(key.isTextual() ? key.asText() : null,
                    code.isValueNode() && !code.isNull() ? code.asText() : null, opened));
        } catch (Exception e) {
            return null;
        }
    }

    /** Proto state name without the {@code OTA_STATE_} prefix, as the OTA API reads it ({@code INSTALLED}, ...). */
    public static String stateName(OtaState state) {
        return state.name().substring("OTA_STATE_".length());
    }

    /**
     * Writes one applied status to {@code cms-<stage>-storage-ota-vehicle-status} (pk {@code vin}, sk
     * {@code campaignId}) with {@code UpdateItem}, conditional on the stored {@code seq} being absent or lower (D21,
     * "Flink apps" item 2). {@code wave} is written when known ({@code >= 0}). Returns false when the condition fails
     * (a stale replay); a retryable error is retried ({@link #withRetry}), and any other or exhausted error propagates
     * (the VIN stage drops a {@code ValidationException}).
     */
    public static boolean writeVehicleStatus(DynamoDbClient ddb, String table, StatusEvent s, int wave,
            long nowMs) {
        return writeVehicleStatus(ddb, table, s, wave, OtaStatusMembership.Members.NONE, nowMs, null);
    }

    /**
     * A campaign link ({@code softwareCampaignId} / {@code recallCampaignId}) the writer refused: not printable ASCII
     * or longer than {@link OtaOfferIds#MAX_BYTES} ({@link #validCampaignId}'s rule). The link is left out of the
     * write, the status is still written.
     */
    public static final String STATUS_LINK_INVALID = "StatusLinkInvalid";

    /**
     * As {@link #writeVehicleStatus(DynamoDbClient, String, StatusEvent, int, long)}, also SETting each non-empty link
     * of {@code members} (D-223c, from the campaign row the membership loader read; never from the status). A link
     * that fails {@link #validCampaignId} is dropped and counted ({@link #STATUS_LINK_INVALID}), not written.
     */
    public static boolean writeVehicleStatus(DynamoDbClient ddb, String table, StatusEvent s, int wave,
            OtaStatusMembership.Members members, long nowMs, OtaMetrics metrics) {
        String stateAt = stateName(s.state) + "AtMs";
        Map<String, String> names = new HashMap<>();
        names.put("#seq", "seq");
        names.put("#state", "state");
        names.put("#offer", "offerId");
        names.put("#car", "carTimeMs");
        names.put("#upd", "updatedAtMs");
        names.put("#pct", "progressPct");
        names.put("#reason", "reasonCode");
        names.put("#stateAt", stateAt);
        Map<String, AttributeValue> values = new HashMap<>();
        values.put(":seq", n(s.seq));
        values.put(":state", AttributeValue.builder().s(stateName(s.state)).build());
        values.put(":offer", AttributeValue.builder().s(s.offerId).build());
        values.put(":car", n(s.carTimeMs));
        values.put(":upd", n(nowMs));
        values.put(":pct", n(s.progressPct));
        values.put(":reason", AttributeValue.builder().s(s.reasonCode).build());
        StringBuilder set = new StringBuilder("SET #seq = :seq, #state = :state, #offer = :offer, #car = :car, "
                + "#upd = :upd, #pct = :pct, #reason = :reason, #stateAt = if_not_exists(#stateAt, :upd)");
        if (wave >= 0) {
            names.put("#wave", "wave");
            values.put(":wave", n(wave));
            set.append(", #wave = :wave");
        }
        // A status without per-target entries (OFFERED, DOWNLOADING, ...) leaves earlier results in place.
        if (!s.perTarget.isEmpty()) {
            names.put("#perTarget", "perTarget");
            values.put(":perTarget", perTargetAttribute(s.perTarget));
            set.append(", #perTarget = :perTarget");
        }
        if (members != null) {
            setLink(names, values, set, "#sw", ":sw", OtaStatusMembership.SOFTWARE_CAMPAIGN_ID,
                    members.softwareCampaignId, metrics);
            setLink(names, values, set, "#rc", ":rc", OtaStatusMembership.RECALL_CAMPAIGN_ID,
                    members.recallCampaignId, metrics);
        }
        UpdateItemRequest request = UpdateItemRequest.builder()
                .tableName(table)
                .key(Map.of("vin", AttributeValue.builder().s(s.vin).build(),
                        "campaignId", AttributeValue.builder().s(s.campaignId).build()))
                .updateExpression(set.toString())
                .conditionExpression("attribute_not_exists(#seq) OR #seq < :seq")
                .expressionAttributeNames(names)
                .expressionAttributeValues(values)
                .build();
        try {
            withRetry(() -> ddb.updateItem(request));
            return true;
        } catch (ConditionalCheckFailedException stale) {
            return false;
        }
    }

    private static void setLink(Map<String, String> names, Map<String, AttributeValue> values, StringBuilder set,
            String name, String value, String attribute, String link, OtaMetrics metrics) {
        if (link == null || link.isEmpty()) {
            return;
        }
        if (!validCampaignId(link)) {
            if (metrics != null) {
                metrics.inc(STATUS_LINK_INVALID);
            }
            return;
        }
        names.put(name, attribute);
        values.put(value, AttributeValue.builder().s(link).build());
        set.append(", ").append(name).append(" = ").append(value);
    }

    /**
     * The wave of {@code offerId} for {@code (campaignId, vin)}: the {@code w} in {@code 0..maxWave} for which
     * {@link OtaOfferIds#of} gives {@code offerId}, or -1. {@code OtaStatus} does not carry the wave.
     */
    public static int resolveWave(String campaignId, String vin, String offerId, int maxWave) {
        for (int w = 0; w <= maxWave; w++) {
            try {
                if (OtaOfferIds.of(campaignId, w, vin).equals(offerId)) {
                    return w;
                }
            } catch (IllegalArgumentException invalid) {
                return -1;
            }
        }
        return -1;
    }

    /**
     * The {@code WaveHalted} record for {@code ota-control} (D7, D30): key {@code <cid>#<wave>#HALT}, the fields
     * {@code OtaSyncRecords.parseControl} reads, plus {@code reason} and {@code holdVins} (admitted cars not yet
     * activating, from {@code WaveStage}'s HOLDs; HOLDs reach cars only through the sync app, never from here).
     */
    public static ControlOut waveHalted(OtaStatusProcessor.WaveHalted h, List<OtaStatusProcessor.Hold> holds) {
        ObjectNode o = MAPPER.createObjectNode();
        o.put("type", OtaSyncRecords.Control.WAVE_HALTED);
        o.put("campaignId", h.campaignId);
        o.put("wave", h.wave);
        o.put("decidedAtMs", h.decidedAtMs);
        o.put("holdIssuedAtMs", h.holdIssuedAtMs);
        o.put("reason", h.reason);
        ArrayNode vins = o.putArray("holdVins");
        for (OtaStatusProcessor.Hold hold : holds) {
            vins.add(hold.vin);
        }
        return new ControlOut(h.controlKey(), o.toString());
    }

    /**
     * The {@code WaveReady} record for {@code ota-control} (D28 W1, D30): key {@code <cid>#<waveToOpen>#READY}, where
     * the wave is the one to open (the finished wave + 1). The OTA API reads only the key (the value is a wake-up);
     * {@code issuedAtMs} = {@code readyAtMs} so {@code OtaSyncRecords.parseControl} keeps the latest per key.
     */
    public static ControlOut waveReady(String campaignId, int waveToOpen, long readyAtMs) {
        ObjectNode o = MAPPER.createObjectNode();
        o.put("type", OtaSyncRecords.Control.WAVE_READY);
        o.put("campaignId", campaignId);
        o.put("wave", waveToOpen);
        o.put("readyAtMs", readyAtMs);
        o.put("issuedAtMs", readyAtMs);
        return new ControlOut(OtaSyncRecords.waveKey(campaignId, waveToOpen) + "#READY", o.toString());
    }

    private static AttributeValue n(long v) {
        return AttributeValue.builder().n(Long.toString(v)).build();
    }
}
