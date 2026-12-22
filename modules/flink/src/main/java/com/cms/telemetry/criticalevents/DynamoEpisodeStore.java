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
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.function.Consumer;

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
    /** One WARN per store instance when a coordinate-named attribute is dropped (review g4 W1, S18). */
    private final AtomicBoolean coordinateKeyWarned = new AtomicBoolean(false);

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
        List<Map<String, Object>> facts = factsWithoutCoordinates(e.evidenceFacts, this::coordinateKeyDropped);
        List<Episode.EvidenceReading> ev = capEvidence(e, facts);
        boolean truncated = e.evidenceTruncated || ev.size() < e.evidence.size();
        int evCount = Math.max(e.evidenceCount, e.evidence.size()) + facts.size();
        String hash = inputsHash(ev, facts);

        Map<String, AttributeValue> epItem = episodeItem(e, ev, facts, hash, truncated, evCount,
                this::coordinateKeyDropped);
        Map<String, AttributeValue> mkItem = markerItem(e, this::coordinateKeyDropped);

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

    // ── putUnconfirmedCarTrigger ──────────────────────────────────────────────

    @Override
    public void putUnconfirmedCarTrigger(UnconfirmedCarTrigger item) throws EpisodeStoreException {
        UpdateItemRequest req = unconfirmedCarTriggerUpdate(table, item);
        withRetry(() -> { ddb.updateItem(req); return null; });
    }

    /**
     * The one {@code CARTRIG#<eventId>} item per car and event (security review t71 c1 W1): every attribute name
     * aliased (DynamoDB reserves {@code trigger} and {@code count}); the latest trigger's fields SET,
     * {@code firstSeenAtMs} only if absent, {@code count} ADDed. Unconditional.
     */
    static UpdateItemRequest unconfirmedCarTriggerUpdate(String table, UnconfirmedCarTrigger t) {
        Map<String, AttributeValue> key = new LinkedHashMap<>();
        key.put("vehicleId", s(t.vehicleId));
        key.put("episodeKey", s(EpisodeStore.unconfirmedCarTriggerKey(t.eventId)));
        Map<String, String> names = new LinkedHashMap<>();
        Map<String, AttributeValue> values = new LinkedHashMap<>();
        List<String> sets = new ArrayList<>();
        int[] i = {0};
        Consumer<Object[]> set = kv -> {
            String nk = "#a" + i[0], vk = ":v" + i[0];
            i[0]++;
            names.put(nk, (String) kv[0]);
            values.put(vk, (AttributeValue) kv[1]);
            sets.add(nk + " = " + vk);
        };
        set.accept(new Object[]{"eventId", s(t.eventId)});
        set.accept(new Object[]{"trigger", s(CriticalEventEngine.TRIGGER_CAR)});
        set.accept(new Object[]{"triggerCarMs", n(t.triggerCarMs)});
        if (t.campaignSyncId != null) set.accept(new Object[]{"campaignSyncId", s(t.campaignSyncId)});
        set.accept(new Object[]{"sampleCount", n(t.sampleCount)});
        if (t.reason != null) set.accept(new Object[]{"reason", s(t.reason)});
        set.accept(new Object[]{"notified", bool(false)});
        set.accept(new Object[]{"writtenAtMs", n(t.writtenAtMs)});
        names.put("#first", "firstSeenAtMs");
        values.put(":first", n(t.writtenAtMs));
        sets.add("#first = if_not_exists(#first, :first)");
        names.put("#count", "count");
        values.put(":inc", n(t.countIncrement));
        return UpdateItemRequest.builder().tableName(table).key(key)
                .updateExpression("SET " + String.join(", ", sets) + " ADD #count :inc")
                .expressionAttributeNames(names).expressionAttributeValues(values).build();
    }

    // ── inputsHash ────────────────────────────────────────────────────────────

    static String inputsHash(List<Episode.EvidenceReading> evidence) {
        List<Episode.EvidenceReading> sorted = new ArrayList<>(evidence);
        sorted.sort(Comparator.comparingInt((Episode.EvidenceReading r) -> r.signalId)
                              .thenComparingLong(r -> r.carTimeMs));
        try {
            return sha256Hex(MAPPER.writeValueAsBytes(readingsArray(sorted)));
        } catch (JsonProcessingException | NoSuchAlgorithmException e) {
            throw new IllegalStateException("inputsHash failed", e);
        }
    }

    /**
     * {@code inputsHash} over the readings and the evidence facts that are written (issue
     * 2026-12-16-geofence-episode-empty-evidence). No facts: {@link #inputsHash(List)}, so every stage 1/2 episode
     * keeps its hash byte for byte. With facts: SHA-256 of the canonical JSON object
     * {@code {"facts":[...],"readings":[...]}} (keys sorted at every depth, facts in the engine's order, readings
     * sorted as in {@link #inputsHash(List)}), which can never equal a readings-only array's bytes.
     */
    static String inputsHash(List<Episode.EvidenceReading> evidence, List<Map<String, Object>> facts) {
        if (facts == null || facts.isEmpty()) return inputsHash(evidence);
        List<Episode.EvidenceReading> sorted = new ArrayList<>(evidence);
        sorted.sort(Comparator.comparingInt((Episode.EvidenceReading r) -> r.signalId)
                              .thenComparingLong(r -> r.carTimeMs));
        ObjectNode root = MAPPER.createObjectNode();
        ArrayNode fa = root.putArray("facts");
        for (Map<String, Object> f : facts) fa.add(MAPPER.valueToTree(canonical(f)));
        root.set("readings", readingsArray(sorted));
        try {
            return sha256Hex(MAPPER.writeValueAsBytes(root));
        } catch (JsonProcessingException | NoSuchAlgorithmException e) {
            throw new IllegalStateException("inputsHash failed", e);
        }
    }

    /** Maps → TreeMap (sorted keys) at every depth; leaves normalised as {@link #toAttr} writes them. */
    private static Object canonical(Object v) {
        if (v instanceof Map) {
            TreeMap<String, Object> out = new TreeMap<>();
            for (Map.Entry<?, ?> x : ((Map<?, ?>) v).entrySet()) {
                Object c = canonical(x.getValue());
                if (c != null) out.put(String.valueOf(x.getKey()), c);
            }
            return out;
        }
        if (v instanceof List) {
            List<Object> out = new ArrayList<>();
            for (Object x : (List<?>) v) {
                Object c = canonical(x);
                if (c != null) out.add(c);
            }
            return out;
        }
        // as toAttr, so the hash covers exactly what is written: integral types → long, any other number → a
        // finite double (non-finite is not written), String and Boolean as is, every other type dropped
        if (v instanceof Integer || v instanceof Long || v instanceof Short) return ((Number) v).longValue();
        if (v instanceof Number) {
            double d = ((Number) v).doubleValue();
            return Double.isFinite(d) ? d : null;
        }
        if (v instanceof String || v instanceof Boolean) return v;
        return null;
    }

    private static ArrayNode readingsArray(List<Episode.EvidenceReading> readings) {
        ArrayNode arr = MAPPER.createArrayNode();
        for (Episode.EvidenceReading r : readings) {
            ObjectNode obj = MAPPER.createObjectNode();
            obj.put("carTimeMs", r.carTimeMs);
            obj.put("field", r.field);
            obj.put("signalId", r.signalId);
            obj.put("value", r.value);
            obj.put("window", r.window);
            obj.put("windowStartMs", r.windowStartMs);
            arr.add(obj);
        }
        return arr;
    }

    private static String sha256Hex(byte[] bytes) throws NoSuchAlgorithmException {
        byte[] d = MessageDigest.getInstance("SHA-256").digest(bytes);
        StringBuilder sb = new StringBuilder(64);
        for (byte b : d) sb.append(String.format("%02x", b));
        return sb.toString();
    }

    /** Each fact with every coordinate-named key removed at any depth (S18); a fact left empty is dropped. */
    @SuppressWarnings("unchecked")
    static List<Map<String, Object>> factsWithoutCoordinates(List<Map<String, Object>> facts,
                                                            Consumer<String> dropped) {
        List<Map<String, Object>> out = new ArrayList<>();
        if (facts == null) return out;
        for (Map<String, Object> f : facts) {
            if (f == null) continue;
            Object clean = withoutCoordinateKeys(f, dropped);
            if (clean instanceof Map && !((Map<?, ?>) clean).isEmpty()) out.add((Map<String, Object>) clean);
        }
        return out;
    }

    // ── evidence cap ──────────────────────────────────────────────────────────

    /** Readings capped so readings plus {@code facts} stay inside S6's count and byte limits (facts never cut). */
    private static List<Episode.EvidenceReading> capEvidence(Episode e, List<Map<String, Object>> facts) {
        List<Episode.EvidenceReading> ev = e.evidence;
        int maxReadings = Math.max(0, Episode.EVIDENCE_MAX_READINGS - facts.size());
        long factBytes = 0;
        if (!facts.isEmpty()) {
            try {
                factBytes = MAPPER.writeValueAsBytes(canonical(facts)).length;
            } catch (JsonProcessingException ex) {
                throw new IllegalStateException("evidence facts size failed", ex);
            }
        }
        long maxBytes = Episode.EVIDENCE_MAX_BYTES - factBytes;
        if (ev.size() > maxReadings)
            ev = ev.subList(0, maxReadings);
        // S3: 64 KB guard — measure full evidence JSON (field names may be long)
        try {
            ArrayNode arr = readingsArray(ev);
            while (ev.size() > 0 && MAPPER.writeValueAsBytes(arr).length > maxBytes) {
                ev = ev.subList(0, ev.size() - 1);
                arr.remove(arr.size() - 1);
            }
        } catch (JsonProcessingException ignored) {}
        return ev;
    }

    // ── item builders ─────────────────────────────────────────────────────────

    private static Map<String, AttributeValue> episodeItem(Episode e, List<Episode.EvidenceReading> ev,
            List<Map<String, Object>> facts, String hash, boolean truncated, int evCount, Consumer<String> dropped) {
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
        m.put("evidence", evidenceList(ev, facts));
        m.put("windows", windowList(e.windows));
        m.put("confidence", s(Episode.CONFIDENCE_RULE));
        m.put("inputsHash", s(hash));
        m.put("evidenceTruncated", bool(truncated));
        m.put("evidenceCount", n(evCount));
        m.put("status", s(Episode.Status.OPEN.name()));
        if (e.trigger != null) m.put("trigger", s(e.trigger));
        if (e.alertGroup != null) m.put("alertGroup", s(e.alertGroup));
        if (e.knownPlace != null) m.put("knownPlace", knownPlaceAttr(e.knownPlace));
        putGeofenceAttributes(m, e, dropped);
        return m;
    }

    /**
     * Geofencing (D4, D8, T4.1b): an episode with {@link Episode#attributes} (fence events and vehicle_moved) gets
     * them as top-level attributes, plus {@code eventId} / {@code geofenceId} from the subject
     * ({@link com.cms.telemetry.criticalevents.geofence.FenceKeys#attributes}). Episodes without attributes (every
     * stage 1/2 event) are written byte for byte as before. Never overwrites a stage 1/2 attribute name.
     * An attribute whose name is coordinate-like ({@link #isCoordinateKey}), at any depth, is never written (S18:
     * no coordinates on episode or marker items); {@code dropped} gets its key name, never its value.
     */
    private static void putGeofenceAttributes(Map<String, AttributeValue> m, Episode e, Consumer<String> dropped) {
        if (e.attributes.isEmpty()) return;
        for (Map.Entry<String, Object> a : e.attributes.entrySet()) {
            if (isCoordinateEntry(a.getKey(), a.getValue())) {
                dropped.accept(a.getKey());
                continue;
            }
            AttributeValue v = toAttr(withoutCoordinateKeys(a.getValue(), dropped));
            if (v != null && !m.containsKey(a.getKey())) m.put(a.getKey(), v);
        }
        for (Map.Entry<String, AttributeValue> a
                : com.cms.telemetry.criticalevents.geofence.FenceKeys.attributes(e.eventId).entrySet()) {
            m.putIfAbsent(a.getKey(), a.getValue());
        }
    }

    /**
     * Exact (case-sensitive) names that contain {@code location} but carry no coordinate: missed arrival's
     * stale-location flag and the location's age (spec D6, security g7 c1 W1). Without these, the guard below dropped
     * them and the "no recent location" wording could never be chosen.
     */
    static final java.util.Set<String> NON_COORDINATE_KEYS = java.util.Set.of("locationStale", "lastLocationAgeMs");

    /**
     * Coordinate-like attribute name (review g4 W1): exactly {@code lat}, {@code lon}, {@code lng},
     * {@code latitude} or {@code longitude}, or containing {@code anchor}, {@code location} or {@code coord};
     * case-insensitive; never one of {@link #NON_COORDINATE_KEYS}.
     */
    static boolean isCoordinateKey(String key) {
        if (key == null) return false;
        if (NON_COORDINATE_KEYS.contains(key)) return false;
        String k = key.toLowerCase(Locale.ROOT);
        return k.equals("lat") || k.equals("lon") || k.equals("lng") || k.equals("latitude")
                || k.equals("longitude") || k.contains("anchor") || k.contains("location") || k.contains("coord");
    }

    /**
     * A coordinate-like entry: a coordinate-like name, or one of {@link #NON_COORDINATE_KEYS} whose value is not the
     * D6 type ({@code locationStale} a Boolean, {@code lastLocationAgeMs} an integral number), so the exemption can't
     * carry a list or a decimal (security g7 c2 S3).
     */
    static boolean isCoordinateEntry(String key, Object value) {
        if ("locationStale".equals(key)) return !(value instanceof Boolean);
        if ("lastLocationAgeMs".equals(key)) {
            return !(value instanceof Long || value instanceof Integer || value instanceof Short || value instanceof Byte);
        }
        return isCoordinateKey(key);
    }

    /** {@code v} with every coordinate-named map entry removed, recursively through maps and lists. */
    private static Object withoutCoordinateKeys(Object v, Consumer<String> dropped) {
        if (v instanceof Map) {
            Map<Object, Object> out = new LinkedHashMap<>();
            for (Map.Entry<?, ?> x : ((Map<?, ?>) v).entrySet()) {
                String k = String.valueOf(x.getKey());
                if (isCoordinateEntry(k, x.getValue())) {
                    dropped.accept(k);
                    continue;
                }
                out.put(x.getKey(), withoutCoordinateKeys(x.getValue(), dropped));
            }
            return out;
        }
        if (v instanceof List) {
            List<Object> out = new ArrayList<>();
            for (Object x : (List<?>) v) out.add(withoutCoordinateKeys(x, dropped));
            return out;
        }
        return v;
    }

    /** Logs the first dropped coordinate key name per store instance; never the value. */
    private void coordinateKeyDropped(String key) {
        if (coordinateKeyWarned.compareAndSet(false, true)) {
            LOG.warn("DynamoEpisodeStore: dropped coordinate-named episode attribute '{}' (S18); further drops on"
                    + " this instance are not logged", key);
        }
    }

    /** String → S, Number → N, Boolean → BOOL, Map → M, List → L; null (and anything else) → omitted. */
    static AttributeValue toAttr(Object v) {
        if (v == null) return null;
        if (v instanceof String) return s((String) v);
        if (v instanceof Boolean) return bool((Boolean) v);
        if (v instanceof Integer || v instanceof Long || v instanceof Short) return n(((Number) v).longValue());
        if (v instanceof Number) {
            double d = ((Number) v).doubleValue();
            return Double.isFinite(d) ? n(d) : null;
        }
        if (v instanceof Map) {
            Map<String, AttributeValue> mm = new LinkedHashMap<>();
            for (Map.Entry<?, ?> x : ((Map<?, ?>) v).entrySet()) {
                AttributeValue av = toAttr(x.getValue());
                if (av != null) mm.put(String.valueOf(x.getKey()), av);
            }
            return AttributeValue.builder().m(mm).build();
        }
        if (v instanceof List) {
            List<AttributeValue> l = new ArrayList<>();
            for (Object x : (List<?>) v) {
                AttributeValue av = toAttr(x);
                if (av != null) l.add(av);
            }
            return AttributeValue.builder().l(l).build();
        }
        return null;
    }

    /** Inverse of {@link #toAttr}: N → Long when integral, else Double. */
    static Object fromAttr(AttributeValue v) {
        if (v == null) return null;
        if (v.s() != null) return v.s();
        if (v.bool() != null) return v.bool();
        if (v.n() != null) {
            String raw = v.n();
            if (raw.indexOf('.') < 0 && raw.indexOf('e') < 0 && raw.indexOf('E') < 0) {
                try { return Long.parseLong(raw); } catch (NumberFormatException ignored) {}
            }
            return Double.parseDouble(raw);
        }
        if (v.hasM()) {
            Map<String, Object> m = new LinkedHashMap<>();
            v.m().forEach((k, x) -> m.put(k, fromAttr(x)));
            return m;
        }
        if (v.hasL()) {
            List<Object> l = new ArrayList<>();
            for (AttributeValue x : v.l()) l.add(fromAttr(x));
            return l;
        }
        return null;
    }

    /** Marker attribute names that are not geofencing attributes (excluded from {@link EpisodeStore.Marker#attributes}). */
    private static final Set<String> MARKER_CORE = Set.of("vehicleId", "episodeKey", "openEpisodeKey", "status",
            "notified", "notifiedAt", "expiresAtMs", "form", "openedAtCarMs", "ruleVersion");

    /** {@code {inside, nearestKind?, nearestDistanceM?}}; no coordinates, by construction (S13). */
    private static AttributeValue knownPlaceAttr(KnownPlaceLookup.Verdict v) {
        Map<String, AttributeValue> m = new LinkedHashMap<>();
        m.put("inside", bool(v.inside));
        if (v.nearestKind != null) m.put("nearestKind", s(v.nearestKind));
        if (v.nearestDistanceM != null) m.put("nearestDistanceM", n(v.nearestDistanceM.intValue()));
        return AttributeValue.builder().m(m).build();
    }

    private static Map<String, AttributeValue> markerItem(Episode e, Consumer<String> dropped) {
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
        putGeofenceAttributes(m, e, dropped);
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

    /** The readings, then the facts (already coordinate-free), as one list. */
    private static AttributeValue evidenceList(List<Episode.EvidenceReading> ev, List<Map<String, Object>> facts) {
        AttributeValue readings = evidenceList(ev);
        if (facts.isEmpty()) return readings;
        List<AttributeValue> items = new ArrayList<>(readings.l());
        for (Map<String, Object> f : facts) {
            AttributeValue av = toAttr(f);
            if (av != null) items.add(av);
        }
        return AttributeValue.builder().l(items).build();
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
        Map<String, Object> attrs = new LinkedHashMap<>();
        for (Map.Entry<String, AttributeValue> a : item.entrySet()) {
            if (MARKER_CORE.contains(a.getKey())) continue;
            Object v = fromAttr(a.getValue());
            if (v != null) attrs.put(a.getKey(), v);
        }
        return new Marker(vehicleId, eventId,
                strAttr(item, "openEpisodeKey"),
                Episode.Status.valueOf(strAttr(item, "status")),
                boolAttr(item, "notified"),
                numLong(item, "expiresAtMs"),
                strAttr(item, "form"),
                numLong(item, "openedAtCarMs"),
                numInt(item, "ruleVersion"),
                attrs);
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
