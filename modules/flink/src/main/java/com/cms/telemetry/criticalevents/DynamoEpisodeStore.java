// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import software.amazon.awssdk.regions.Region;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.io.Serializable;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.*;
import java.util.Comparator;

/**
 * {@link EpisodeStore} backed by DynamoDB (spec D5, D6, T3.2). Uses AWS SDK for Java v2.
 * Retries throttling / 5xx with exponential back-off; never retries conditional failures.
 */
public final class DynamoEpisodeStore implements EpisodeStore {
    private static final Logger LOG = LoggerFactory.getLogger(DynamoEpisodeStore.class);
    private static final ObjectMapper MAPPER = new ObjectMapper();

    static final int MAX_RETRIES = 3;
    static final long BASE_BACKOFF_MS = 100L;

    /** Injectable for tests (avoids real sleeps). */
    @FunctionalInterface
    interface Sleeper { void sleep(long ms) throws InterruptedException; }

    @FunctionalInterface
    private interface DdbOp<T> { T run(); }

    private final DynamoDbClient ddb;
    private final String table;
    private final Sleeper sleeper;

    DynamoEpisodeStore(DynamoDbClient ddb, String table, Sleeper sleeper) {
        this.ddb = ddb;
        this.table = table;
        this.sleeper = sleeper;
    }

    /** Serializable factory; builds client lazily inside {@link #create()}. */
    public static EpisodeStore.Factory factory(String tableName, String region) {
        return new DynamoStoreFactory(tableName, region);
    }

    // ── open ─────────────────────────────────────────────────────────────────

    @Override
    public OpenResult open(Episode e, long nowMs) throws EpisodeStoreException {
        return open(e, nowMs, 0);
    }

    /** One re-open after a takeover or a vanished marker; a second cancellation throws (no unbounded recursion). */
    private OpenResult open(Episode e, long nowMs, int attempt) throws EpisodeStoreException {
        List<Episode.EvidenceReading> ev = capEvidence(e);
        boolean truncated = e.evidenceTruncated || ev.size() < e.evidence.size();
        int evCount = Math.max(e.evidenceCount, e.evidence.size());
        String hash = inputsHash(ev);

        Map<String, AttributeValue> epItem = episodeItem(e, ev, hash, truncated, evCount);
        Map<String, AttributeValue> mkItem = markerItem(e);

        TransactWriteItemsRequest req = TransactWriteItemsRequest.builder()
                .transactItems(
                        TransactWriteItem.builder().put(Put.builder()
                                .tableName(table).item(epItem)
                                .conditionExpression("attribute_not_exists(episodeKey)")
                                .build()).build(),
                        TransactWriteItem.builder().put(Put.builder()
                                .tableName(table).item(mkItem)
                                .conditionExpression("attribute_not_exists(vehicleId) OR #status <> :open")
                                .expressionAttributeNames(Map.of("#status", "status"))
                                .expressionAttributeValues(Map.of(":open", s("OPEN")))
                                .build()).build())
                .build();
        try {
            withRetry(() -> { ddb.transactWriteItems(req); return null; });
            return new OpenResult(OpenOutcome.OPENED, null);
        } catch (TransactionCanceledException ex) {
            // Episode item is index 0, marker item is index 1. The marker is checked first, so an OPEN marker is
            // adopted (ALREADY_OPEN) even when the episode item also exists.
            boolean markerFailed = hasItemConditionalCheckFailed(ex, 1);
            if (!markerFailed && hasItemConditionalCheckFailed(ex, 0)) {
                // Same episode key already stored (a replay after restore, W7): no reopen, no second notify.
                return new OpenResult(OpenOutcome.EPISODE_EXISTS, null);
            }
            if (!markerFailed) throw new EpisodeStoreException("transact open failed", ex);
            if (attempt > 0) throw new EpisodeStoreException("open cancelled again after takeover", ex);
            return handleOpenCancel(e, ev, hash, truncated, evCount, ex, nowMs);
        }
    }

    private OpenResult handleOpenCancel(Episode e, List<Episode.EvidenceReading> ev, String hash,
            boolean truncated, int evCount, TransactionCanceledException ex, long nowMs)
            throws EpisodeStoreException {
        // The marker condition fired (C4 path): read the marker; an expired OPEN marker's episode is closed EXPIRED
        // and the open is retried once.
        GetItemResponse gi = withRetry(() -> ddb.getItem(GetItemRequest.builder()
                .tableName(table)
                .key(Map.of("vehicleId", s(e.vehicleId), "episodeKey", s(Episode.markerKey(e.eventId))))
                .consistentRead(true).build()));
        if (!gi.hasItem() || gi.item().isEmpty()) return open(e, nowMs, 1);
        Map<String, AttributeValue> item = gi.item();
        String status = strAttr(item, "status");
        long expires = numLong(item, "expiresAtMs");
        if ("OPEN".equals(status) && expires >= nowMs)
            return new OpenResult(OpenOutcome.ALREADY_OPEN, toMarker(e.vehicleId, e.eventId, item));
        if ("OPEN".equals(status)) {
            String oldEpKey = strAttr(item, "openEpisodeKey");
            if (oldEpKey != null) close(e.vehicleId, e.eventId, oldEpKey, Episode.Status.EXPIRED, nowMs, nowMs);
        }
        return open(e, nowMs, 1);
    }

    // ── promote ───────────────────────────────────────────────────────────────

    @Override
    public boolean promote(String vehicleId, String eventId, String episodeKey, long notifiedAtMs)
            throws EpisodeStoreException {
        TransactWriteItemsRequest req = TransactWriteItemsRequest.builder()
                .transactItems(
                        TransactWriteItem.builder().update(Update.builder()
                                .tableName(table)
                                .key(Map.of("vehicleId", s(vehicleId), "episodeKey", s(Episode.markerKey(eventId))))
                                .updateExpression("SET notified = :t, notifiedAt = :ts")
                                .conditionExpression("#st = :open AND notified = :f AND openEpisodeKey = :epKey")
                                .expressionAttributeNames(Map.of("#st", "status"))
                                .expressionAttributeValues(Map.of(":t", bool(true), ":f", bool(false),
                                        ":open", s("OPEN"), ":epKey", s(episodeKey), ":ts", n(notifiedAtMs)))
                                .build()).build(),
                        TransactWriteItem.builder().update(Update.builder()
                                .tableName(table)
                                .key(Map.of("vehicleId", s(vehicleId), "episodeKey", s(episodeKey)))
                                .updateExpression("SET notified = :t, notifiedAt = :ts")
                                .conditionExpression("notified = :f")
                                .expressionAttributeValues(Map.of(":t", bool(true), ":f", bool(false),
                                        ":ts", n(notifiedAtMs)))
                                .build()).build())
                .build();
        try {
            withRetry(() -> { ddb.transactWriteItems(req); return null; });
            return true;
        } catch (TransactionCanceledException ex) {
            if (hasConditionalCheckFailed(ex)) return false;
            throw new EpisodeStoreException("promote failed", ex);
        }
    }

    // ── close ─────────────────────────────────────────────────────────────────

    @Override
    public boolean close(String vehicleId, String eventId, String episodeKey, Episode.Status status,
                         long closedAtCarMs, long closedAtMs) throws EpisodeStoreException {
        TransactWriteItemsRequest req = TransactWriteItemsRequest.builder()
                .transactItems(
                        TransactWriteItem.builder().update(Update.builder()
                                .tableName(table)
                                .key(Map.of("vehicleId", s(vehicleId), "episodeKey", s(Episode.markerKey(eventId))))
                                .updateExpression("SET #st = :status")
                                .conditionExpression("#st = :open AND openEpisodeKey = :epKey")
                                .expressionAttributeNames(Map.of("#st", "status"))
                                .expressionAttributeValues(Map.of(":open", s("OPEN"),
                                        ":status", s(status.name()), ":epKey", s(episodeKey)))
                                .build()).build(),
                        TransactWriteItem.builder().update(Update.builder()
                                .tableName(table)
                                .key(Map.of("vehicleId", s(vehicleId), "episodeKey", s(episodeKey)))
                                .updateExpression("SET #st = :status, closedAtCarMs = :car, closedAtMs = :ts")
                                .conditionExpression("attribute_exists(episodeKey)")
                                .expressionAttributeNames(Map.of("#st", "status"))
                                .expressionAttributeValues(Map.of(":status", s(status.name()),
                                        ":car", n(closedAtCarMs), ":ts", n(closedAtMs)))
                                .build()).build())
                .build();
        try {
            withRetry(() -> { ddb.transactWriteItems(req); return null; });
            return true;
        } catch (TransactionCanceledException ex) {
            if (hasConditionalCheckFailed(ex)) return false;
            throw new EpisodeStoreException("close failed", ex);
        }
    }

    // ── openMarkers ───────────────────────────────────────────────────────────

    @Override
    public List<Marker> openMarkers(String vehicleId) throws EpisodeStoreException {
        List<Marker> out = new ArrayList<>();
        Map<String, AttributeValue> lastKey = null;
        do {
            QueryRequest.Builder qb = QueryRequest.builder()
                    .tableName(table)
                    .keyConditionExpression("vehicleId = :v AND begins_with(episodeKey, :pfx)")
                    .expressionAttributeValues(Map.of(":v", s(vehicleId), ":pfx", s("OPEN#")))
                    .consistentRead(true);
            if (lastKey != null) qb.exclusiveStartKey(lastKey);
            QueryResponse resp = withRetry(() -> ddb.query(qb.build()));
            for (Map<String, AttributeValue> item : resp.items()) {
                if ("OPEN".equals(strAttr(item, "status"))) {
                    String eventId = strAttr(item, "episodeKey");
                    if (eventId != null && eventId.startsWith("OPEN#"))
                        eventId = eventId.substring("OPEN#".length());
                    out.add(toMarker(vehicleId, eventId, item));
                }
            }
            lastKey = resp.hasLastEvaluatedKey() ? resp.lastEvaluatedKey() : null;
        } while (lastKey != null && !lastKey.isEmpty());
        return out;
    }

    // ── putCoverage ───────────────────────────────────────────────────────────

    @Override
    public void putCoverage(CoverageItem item) throws EpisodeStoreException {
        withRetry(() -> { ddb.putItem(PutItemRequest.builder().tableName(table).item(coverageItem(item)).build()); return null; });
    }

    // ── inputsHash ────────────────────────────────────────────────────────────

    static String inputsHash(List<Episode.EvidenceReading> evidence) {
        List<Episode.EvidenceReading> sorted = new ArrayList<>(evidence);
        sorted.sort(Comparator.comparingInt((Episode.EvidenceReading r) -> r.signalId)
                              .thenComparingLong(r -> r.carTimeMs));
        ArrayNode arr = MAPPER.createArrayNode();
        for (Episode.EvidenceReading r : sorted) {
            ObjectNode obj = MAPPER.createObjectNode();
            obj.put("carTimeMs", r.carTimeMs);
            obj.put("field", r.field);
            obj.put("signalId", r.signalId);
            obj.put("value", r.value);
            obj.put("window", r.window);
            obj.put("windowStartMs", r.windowStartMs);
            arr.add(obj);
        }
        try {
            byte[] json = MAPPER.writeValueAsBytes(arr);
            MessageDigest md = MessageDigest.getInstance("SHA-256");
            byte[] d = md.digest(json);
            StringBuilder sb = new StringBuilder(64);
            for (byte b : d) sb.append(String.format("%02x", b));
            return sb.toString();
        } catch (JsonProcessingException | NoSuchAlgorithmException e) {
            throw new IllegalStateException("inputsHash failed", e);
        }
    }

    // ── evidence cap ──────────────────────────────────────────────────────────

    private static List<Episode.EvidenceReading> capEvidence(Episode e) {
        List<Episode.EvidenceReading> ev = e.evidence;
        if (ev.size() > Episode.EVIDENCE_MAX_READINGS)
            ev = ev.subList(0, Episode.EVIDENCE_MAX_READINGS);
        // S3: 64 KB guard — measure full evidence JSON (field names may be long)
        try {
            ArrayNode arr = MAPPER.createArrayNode();
            for (Episode.EvidenceReading r : ev) {
                ObjectNode obj = MAPPER.createObjectNode();
                obj.put("carTimeMs", r.carTimeMs);
                obj.put("field", r.field);
                obj.put("signalId", r.signalId);
                obj.put("value", r.value);
                obj.put("window", r.window);
                obj.put("windowStartMs", r.windowStartMs);
                arr.add(obj);
            }
            while (ev.size() > 0 && MAPPER.writeValueAsBytes(arr).length > Episode.EVIDENCE_MAX_BYTES) {
                ev = ev.subList(0, ev.size() - 1);
                arr.remove(arr.size() - 1);
            }
        } catch (JsonProcessingException ignored) {}
        return ev;
    }

    // ── item builders ─────────────────────────────────────────────────────────

    private static Map<String, AttributeValue> episodeItem(Episode e,
            List<Episode.EvidenceReading> ev, String hash, boolean truncated, int evCount) {
        Map<String, AttributeValue> m = new LinkedHashMap<>();
        m.put("vehicleId", s(e.vehicleId));
        m.put("episodeKey", s(e.episodeKey));
        m.put("alertCode", s(e.alertCode));
        m.put("ruleVersion", n(e.ruleVersion));
        m.put("engineVersion", s(e.engineVersion));
        m.put("form", s(e.form));
        if (e.matchedLabel != null) m.put("matchedLabel", s(e.matchedLabel));
        m.put("notified", bool(e.notified));
        if (e.notifiedAtMs != null) m.put("notifiedAt", n(e.notifiedAtMs));
        m.put("openedAtCarMs", n(e.openedAtCarMs));
        m.put("detectedAt", n(e.detectedAtMs));
        m.put("expiresAtMs", n(e.expiresAtMs));
        m.put("completingArrivalMs", n(e.completingArrivalMs));
        if (e.completingKafkaTimestampMs != null) m.put("completingKafkaTimestampMs", n(e.completingKafkaTimestampMs));
        m.put("evidence", evidenceList(ev));
        m.put("windows", windowList(e.windows));
        m.put("confidence", s(Episode.CONFIDENCE_RULE));
        m.put("inputsHash", s(hash));
        m.put("evidenceTruncated", bool(truncated));
        m.put("evidenceCount", n(evCount));
        m.put("status", s(Episode.Status.OPEN.name()));
        return m;
    }

    private static Map<String, AttributeValue> markerItem(Episode e) {
        Map<String, AttributeValue> m = new LinkedHashMap<>();
        m.put("vehicleId", s(e.vehicleId));
        m.put("episodeKey", s(Episode.markerKey(e.eventId)));
        m.put("openEpisodeKey", s(e.episodeKey));
        m.put("status", s(Episode.Status.OPEN.name()));
        m.put("notified", bool(e.notified));
        m.put("expiresAtMs", n(e.expiresAtMs));
        m.put("form", s(e.form));
        m.put("openedAtCarMs", n(e.openedAtCarMs));
        m.put("ruleVersion", n(e.ruleVersion));
        return m;
    }

    private static Map<String, AttributeValue> coverageItem(CoverageItem c) {
        Map<String, AttributeValue> m = new LinkedHashMap<>();
        m.put("vehicleId", s(c.vehicleId));
        m.put("episodeKey", s(Episode.coverageKey(c.eventId)));
        m.put("ruleVersion", n(c.ruleVersion));
        if (c.formInUse != null) m.put("formInUse", s(c.formInUse));
        m.put("writtenAtMs", n(c.writtenAtMs));
        Map<String, AttributeValue> formsMap = new LinkedHashMap<>();
        c.forms.forEach((name, fc) -> formsMap.put(name, formCoverageAttr(fc)));
        m.put("forms", AttributeValue.builder().m(formsMap).build());
        return m;
    }

    private static AttributeValue formCoverageAttr(CoverageItem.FormCoverage fc) {
        Map<String, AttributeValue> m = new LinkedHashMap<>();
        m.put("state", s(fc.state.name()));
        if (fc.reason != null) m.put("reason", s(fc.reason));
        if (!fc.lastSeenAtCarMs.isEmpty()) m.put("lastSeenAtCarMs", numMapOfInt(fc.lastSeenAtCarMs));
        if (!fc.medianIntervalMs.isEmpty()) m.put("medianIntervalMs", numMapOfInt(fc.medianIntervalMs));
        return AttributeValue.builder().m(m).build();
    }

    private static AttributeValue numMapOfInt(Map<Integer, Long> src) {
        Map<String, AttributeValue> dm = new LinkedHashMap<>();
        src.forEach((k, v) -> dm.put(String.valueOf(k), n(v)));
        return AttributeValue.builder().m(dm).build();
    }

    private static AttributeValue evidenceList(List<Episode.EvidenceReading> ev) {
        List<AttributeValue> items = new ArrayList<>();
        for (Episode.EvidenceReading r : ev) {
            Map<String, AttributeValue> m = new LinkedHashMap<>();
            m.put("carTimeMs", n(r.carTimeMs));
            m.put("field", s(r.field));
            m.put("signalId", n(r.signalId));
            m.put("value", n(r.value));
            m.put("window", s(r.window));
            m.put("windowStartMs", n(r.windowStartMs));
            items.add(AttributeValue.builder().m(m).build());
        }
        return AttributeValue.builder().l(items).build();
    }

    private static AttributeValue windowList(List<Episode.WindowSummary> ws) {
        List<AttributeValue> items = new ArrayList<>();
        for (Episode.WindowSummary w : ws) {
            Map<String, AttributeValue> m = new LinkedHashMap<>();
            m.put("delta", n(w.delta));
            m.put("lastAvg", n(w.lastAvg));
            m.put("lastStartMs", n(w.lastStartMs));
            m.put("periodMs", n(w.periodMs));
            m.put("prevAvg", n(w.prevAvg));
            m.put("prevStartMs", n(w.prevStartMs));
            m.put("signalId", n(w.signalId));
            items.add(AttributeValue.builder().m(m).build());
        }
        return AttributeValue.builder().l(items).build();
    }

    // ── item parsing ──────────────────────────────────────────────────────────

    private static Marker toMarker(String vehicleId, String eventId, Map<String, AttributeValue> item) {
        return new Marker(vehicleId, eventId,
                strAttr(item, "openEpisodeKey"),
                Episode.Status.valueOf(strAttr(item, "status")),
                boolAttr(item, "notified"),
                numLong(item, "expiresAtMs"),
                strAttr(item, "form"),
                numLong(item, "openedAtCarMs"),
                numInt(item, "ruleVersion"));
    }

    // ── retry ─────────────────────────────────────────────────────────────────

    private <T> T withRetry(DdbOp<T> op) throws EpisodeStoreException {
        RuntimeException last = null;
        for (int attempt = 0; attempt <= MAX_RETRIES; attempt++) {
            try {
                return op.run();
            } catch (ConditionalCheckFailedException e) {
                throw e;
            } catch (TransactionCanceledException e) {
                // Retry only when all reasons are throttle/conflict/None; otherwise propagate.
                if (!isThrottleCancel(e)) throw e;
                last = e;
                if (attempt < MAX_RETRIES) {
                    try { sleeper.sleep(BASE_BACKOFF_MS << attempt); }
                    catch (InterruptedException ie) { Thread.currentThread().interrupt(); throw new EpisodeStoreException("interrupted", ie); }
                }
            } catch (DynamoDbException e) {
                if (!isRetryable(e)) throw new EpisodeStoreException("dynamo error: " + e.getMessage(), e);
                last = e;
                if (attempt < MAX_RETRIES) {
                    try { sleeper.sleep(BASE_BACKOFF_MS << attempt); }
                    catch (InterruptedException ie) { Thread.currentThread().interrupt(); throw new EpisodeStoreException("interrupted", ie); }
                }
            } catch (software.amazon.awssdk.core.exception.SdkClientException e) {
                last = e;
                if (attempt < MAX_RETRIES) {
                    try { sleeper.sleep(BASE_BACKOFF_MS << attempt); }
                    catch (InterruptedException ie) { Thread.currentThread().interrupt(); throw new EpisodeStoreException("interrupted", ie); }
                }
            }
        }
        throw new EpisodeStoreException("retries exhausted", last);
    }

    private static boolean isRetryable(DynamoDbException e) {
        if (e instanceof ProvisionedThroughputExceededException) return true;
        if (e instanceof RequestLimitExceededException) return true;
        return e.statusCode() >= 500;
    }

    private static boolean hasConditionalCheckFailed(TransactionCanceledException e) {
        for (CancellationReason r : e.cancellationReasons())
            if ("ConditionalCheckFailed".equals(r.code())) return true;
        return false;
    }

    /** True when the item at {@code index} in the cancellation reasons has ConditionalCheckFailed. */
    private static boolean hasItemConditionalCheckFailed(TransactionCanceledException e, int index) {
        List<CancellationReason> reasons = e.cancellationReasons();
        return index < reasons.size() && "ConditionalCheckFailed".equals(reasons.get(index).code());
    }

    /** True when all cancellation reasons are ThrottlingError, TransactionConflict, or None (no data failure). */
    private static boolean isThrottleCancel(TransactionCanceledException e) {
        for (CancellationReason r : e.cancellationReasons()) {
            String c = r.code();
            if (c != null && !c.isEmpty() && !"ThrottlingError".equals(c)
                    && !"TransactionConflict".equals(c) && !"None".equals(c)) return false;
        }
        return true;
    }

    // ── attr helpers ──────────────────────────────────────────────────────────

    private static AttributeValue s(String v) { return AttributeValue.builder().s(v).build(); }
    private static AttributeValue n(long v)   { return AttributeValue.builder().n(String.valueOf(v)).build(); }
    private static AttributeValue n(int v)    { return AttributeValue.builder().n(String.valueOf(v)).build(); }
    private static AttributeValue n(double v) { return AttributeValue.builder().n(Double.toString(v)).build(); }
    private static AttributeValue bool(boolean v) { return AttributeValue.builder().bool(v).build(); }

    private static String strAttr(Map<String, AttributeValue> m, String k) {
        AttributeValue av = m.get(k); return av != null ? av.s() : null;
    }
    private static long numLong(Map<String, AttributeValue> m, String k) {
        AttributeValue av = m.get(k); return (av != null && av.n() != null) ? Long.parseLong(av.n()) : 0L;
    }
    private static int numInt(Map<String, AttributeValue> m, String k) {
        AttributeValue av = m.get(k); return (av != null && av.n() != null) ? Integer.parseInt(av.n()) : 0;
    }
    private static boolean boolAttr(Map<String, AttributeValue> m, String k) {
        AttributeValue av = m.get(k); return av != null && Boolean.TRUE.equals(av.bool());
    }

    // ── factory ───────────────────────────────────────────────────────────────

    private static final class DynamoStoreFactory implements EpisodeStore.Factory {
        private static final long serialVersionUID = 1L;
        private final String tableName;
        private final String region;
        DynamoStoreFactory(String tableName, String region) { this.tableName = tableName; this.region = region; }

        @Override
        public EpisodeStore create() {
            DynamoDbClient client = DynamoDbClient.builder().region(Region.of(region)).build();
            return new DynamoEpisodeStore(client, tableName, ms -> Thread.sleep(ms));
        }
    }
}
