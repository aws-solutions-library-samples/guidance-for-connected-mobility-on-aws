// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.*;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import software.amazon.awssdk.regions.Region;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.ScanRequest;
import software.amazon.awssdk.services.dynamodb.model.ScanResponse;

import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.function.LongSupplier;

/**
 * DynamoDB rule source (spec D2, T2.2).
 *
 * <p>Every {@link #REFRESH_INTERVAL_MS} it scans {@code cms-{stage}-signal-catalog} and
 * {@code cms-{stage}-critical-event-rules} in full (following {@code LastEvaluatedKey} on every page), builds a
 * {@link SignalCatalog}, converts each rule item to plain JSON and runs {@link EventRuleValidator#validate}. Refused
 * rows are logged with {@code event_id} and error code and counted ({@link RuleSource.Snapshot#refusedCount},
 * Flink counter {@code EventRulesRefused} registered by the engine). An empty catalog scan refuses every rule. A
 * failed scan keeps the previous snapshot (and is logged); the first load failing yields an empty snapshot.
 *
 * <p>Catalog item attributes read: {@code signal_id} (number or numeric string), {@code json_field},
 * {@code alternate_json_fields} (list or string set), {@code unit}, {@code alias_of_signal_id}, {@code vss_path}.
 */
public final class EventRuleSource implements RuleSource {
    private static final long serialVersionUID = 1L;
    private static final Logger LOG = LoggerFactory.getLogger(EventRuleSource.class);
    private static final ObjectMapper MAPPER = new ObjectMapper();

    public static final long REFRESH_INTERVAL_MS = 5 * 60 * 1000L;

    /** Full-table scan, all pages. The production implementation wraps a {@code DynamoDbClient}; tests pass a fake. */
    public interface TableScanner extends java.io.Serializable {
        List<Map<String, AttributeValue>> scanAll(String tableName);
    }

    /**
     * Serializable {@link LongSupplier}.
     *
     * <p>EventRuleSource is captured by {@link CriticalEventEngine} (a KeyedProcessFunction), which Flink's
     * ClosureCleaner serializes when building the JobGraph. Every reachable instance field must be serializable or
     * the job refuses to start with {@code CodeError.InvalidApplicationCode: ... is not serializable}. A plain
     * {@link LongSupplier} target captures method references and lambdas that compile WITHOUT the
     * {@code Serializable} marker, so a {@code System::currentTimeMillis} default (or any raw lambda in tests) made
     * the whole source unserialisable. Issue 2026-12-10-ce-engine-lambda-not-serializable.
     */
    interface SerializableLongSupplier extends LongSupplier, java.io.Serializable {}

    private final String rulesTableName;
    private final String catalogTableName;
    private final TableScanner scanner;
    private final SerializableLongSupplier clock;
    /** Tracks the last attempt time (success or failure) for rate-limiting refreshes. */
    private volatile long lastAttemptMs = -REFRESH_INTERVAL_MS;
    /** Set by a successful open(); consumed by the first current() to adopt nowMs as the load time. */
    private volatile boolean firstCurrent = false;
    private volatile Snapshot snapshot;
    /** Package-private: error codes of rows refused at the last load; test-inspectable. */
    volatile List<String> lastRefusedCodes = List.of();

    /** Maximum number of DynamoDB scan pages per table per load; prevents runaway pagination. */
    static final int DEFAULT_PAGE_CAP = 1_000;
    /** Injected by tests to trigger the cap with a small fake that never ends. */
    final int pageCap;

    public EventRuleSource(String rulesTableName, String catalogTableName, TableScanner scanner) {
        this(rulesTableName, catalogTableName, scanner,
                (SerializableLongSupplier) System::currentTimeMillis);
    }

    /** Package-private constructor for tests with a controlled clock. */
    EventRuleSource(String rulesTableName, String catalogTableName, TableScanner scanner,
                    SerializableLongSupplier clock) {
        this(rulesTableName, catalogTableName, scanner, clock, DEFAULT_PAGE_CAP);
    }

    /** Package-private constructor for tests that need to control the page cap. */
    EventRuleSource(String rulesTableName, String catalogTableName, TableScanner scanner,
                    SerializableLongSupplier clock, int pageCap) {
        this.rulesTableName    = rulesTableName;
        this.catalogTableName  = catalogTableName;
        this.scanner           = scanner;
        this.clock             = clock;
        this.pageCap           = pageCap;
    }

    /** Production scanner: DynamoDB client built in the task manager, paginating with {@code LastEvaluatedKey}. */
    public static TableScanner dynamoScanner(String region) {
        return new DynamoTableScanner(region, DEFAULT_PAGE_CAP);
    }

    @Override
    public void open() {
        long now = clock.getAsLong();
        try {
            snapshot = loadSnapshot(now);
            firstCurrent = true; // first current(nowMs) adopts nowMs; no rescan
        } catch (Exception e) {
            LOG.warn("EventRuleSource: initial load failed, using empty snapshot: {}", e.getMessage());
            snapshot = new Snapshot(List.of(), SignalCatalog.of(List.of()), 0, 0L);
            // lastAttemptMs stays at -REFRESH_INTERVAL_MS so the first current() retries
        }
    }

    @Override
    public Snapshot peek() {
        return snapshot;
    }

    @Override
    public Snapshot current(long nowMs) {
        if (firstCurrent) {
            firstCurrent = false;
            lastAttemptMs = nowMs; // interval counts from the first record's time, not open()'s wall clock
            return snapshot;
        }
        if (nowMs - lastAttemptMs >= REFRESH_INTERVAL_MS) {
            lastAttemptMs = nowMs; // record attempt before scanning; rate-limits failures too
            try {
                snapshot = loadSnapshot(nowMs);
            } catch (Exception e) {
                LOG.warn("EventRuleSource: refresh scan failed, keeping previous snapshot: {}", e.getMessage());
            }
        }
        return snapshot;
    }

    // ── load ──────────────────────────────────────────────────────────────────

    private Snapshot loadSnapshot(long nowMs) {
        List<Map<String, AttributeValue>> catalogItems = scanner.scanAll(catalogTableName);
        List<SignalCatalog.Entry> entries = new ArrayList<>();
        for (Map<String, AttributeValue> item : catalogItems) {
            SignalCatalog.Entry entry = parseCatalogEntry(item);
            if (entry != null) entries.add(entry);
        }
        SignalCatalog catalog = SignalCatalog.of(entries);

        List<Map<String, AttributeValue>> ruleItems = scanner.scanAll(rulesTableName);
        List<EventRule> rules = new ArrayList<>();
        int refused = 0;
        List<String> codes = new ArrayList<>();
        for (Map<String, AttributeValue> item : ruleItems) {
            ObjectNode json = toJsonObject(item);
            EventRuleValidator.Result result = EventRuleValidator.validate(json, catalog);
            if (result.isOk()) {
                rules.add(result.rule);
            } else {
                LOG.warn("EventRuleSource: rule refused id={} code={}",
                        result.eventId, result.errorCode);
                refused++;
                codes.add(result.errorCode);
            }
        }
        lastRefusedCodes = List.copyOf(codes);
        return new Snapshot(rules, catalog, refused, nowMs);
    }

    // ── catalog item parsing ──────────────────────────────────────────────────

    private static SignalCatalog.Entry parseCatalogEntry(Map<String, AttributeValue> item) {
        // Skip rows whose status is present and not "active" (matches SignalCatalogLoader.java:55-57 intent)
        AttributeValue statusAttr = item.get("status");
        if (statusAttr != null && statusAttr.s() != null && !"active".equals(statusAttr.s())) {
            return null;
        }

        AttributeValue sidAttr = item.get("signal_id");
        if (sidAttr == null) return null;
        int signalId;
        if (sidAttr.n() != null) {
            try { signalId = Integer.parseInt(sidAttr.n()); } catch (NumberFormatException e) { return null; }
        } else if (sidAttr.s() != null) {
            try { signalId = Integer.parseInt(sidAttr.s()); } catch (NumberFormatException e) { return null; }
        } else {
            return null;  // non-numeric signal_id: skip
        }

        List<String> altFields = new ArrayList<>();
        AttributeValue altAttr = item.get("alternate_json_fields");
        if (altAttr != null) {
            if (altAttr.hasL()) {
                for (AttributeValue av : altAttr.l()) { if (av.s() != null) altFields.add(av.s()); }
            } else if (altAttr.hasSs()) {
                altFields.addAll(altAttr.ss());
            }
        }

        Integer aliasOf = null;
        AttributeValue aliasAttr = item.get("alias_of_signal_id");
        if (aliasAttr != null) {
            String raw = aliasAttr.n() != null ? aliasAttr.n() : aliasAttr.s();
            if (raw != null) { try { aliasOf = Integer.parseInt(raw); } catch (NumberFormatException ignored) {} }
        }

        return new SignalCatalog.Entry(signalId, str(item, "json_field"), altFields,
                str(item, "unit"), aliasOf, str(item, "vss_path"));
    }

    private static String str(Map<String, AttributeValue> item, String key) {
        AttributeValue av = item.get(key);
        return av != null && av.s() != null ? av.s() : null;
    }

    // ── DynamoDB item → JSON ──────────────────────────────────────────────────

    static ObjectNode toJsonObject(Map<String, AttributeValue> item) {
        ObjectNode node = MAPPER.createObjectNode();
        for (Map.Entry<String, AttributeValue> e : item.entrySet()) node.set(e.getKey(), attrToJson(e.getValue()));
        return node;
    }

    static JsonNode attrToJson(AttributeValue av) {
        if (av.n() != null) {
            String n = av.n();
            if (n.contains(".") || n.contains("e") || n.contains("E"))
                return new DoubleNode(Double.parseDouble(n));
            try { return new LongNode(Long.parseLong(n)); } catch (NumberFormatException e) { return new DoubleNode(Double.parseDouble(n)); }
        }
        if (av.s() != null) return new TextNode(av.s());
        if (av.bool() != null) return BooleanNode.valueOf(av.bool());
        if (Boolean.TRUE.equals(av.nul())) return NullNode.instance;
        if (av.hasL()) {
            ArrayNode arr = MAPPER.createArrayNode();
            for (AttributeValue child : av.l()) arr.add(attrToJson(child));
            return arr;
        }
        if (av.hasM()) {
            ObjectNode obj = MAPPER.createObjectNode();
            for (Map.Entry<String, AttributeValue> e : av.m().entrySet()) obj.set(e.getKey(), attrToJson(e.getValue()));
            return obj;
        }
        if (av.hasSs()) { ArrayNode arr = MAPPER.createArrayNode(); av.ss().forEach(arr::add); return arr; }
        if (av.hasNs()) {
            ArrayNode arr = MAPPER.createArrayNode();
            for (String n : av.ns()) { try { arr.add(Long.parseLong(n)); } catch (NumberFormatException e) { arr.add(Double.parseDouble(n)); } }
            return arr;
        }
        return NullNode.instance;
    }

    // ── production scanner ────────────────────────────────────────────────────

    /**
     * Full-table scan following {@code LastEvaluatedKey}; also called directly in tests to verify pagination.
     * Stops after {@link #DEFAULT_PAGE_CAP} pages to prevent runaway pagination.
     */
    public static List<Map<String, AttributeValue>> scanAll(DynamoDbClient client, String tableName) {
        return scanAll(client, tableName, DEFAULT_PAGE_CAP);
    }

    /**
     * Full-table scan with an explicit page cap. Logs and throws if the cap is reached so the
     * caller can keep the previous snapshot.
     */
    static List<Map<String, AttributeValue>> scanAll(DynamoDbClient client, String tableName, int maxPages) {
        List<Map<String, AttributeValue>> all = new ArrayList<>();
        ScanRequest req = ScanRequest.builder().tableName(tableName).build();
        ScanResponse resp = client.scan(req);
        all.addAll(resp.items());
        int pages = 1;
        while (resp.lastEvaluatedKey() != null && !resp.lastEvaluatedKey().isEmpty()) {
            if (pages >= maxPages) {
                LOG.error("EventRuleSource: scanAll exceeded page cap ({}) on table {}; aborting scan",
                        maxPages, tableName);
                throw new RuntimeException(
                        "EventRuleSource: scan page cap (" + maxPages + ") exceeded for table " + tableName);
            }
            req = ScanRequest.builder().tableName(tableName)
                    .exclusiveStartKey(resp.lastEvaluatedKey()).build();
            resp = client.scan(req);
            all.addAll(resp.items());
            pages++;
        }
        return all;
    }

    private static final class DynamoTableScanner implements TableScanner {
        private static final long serialVersionUID = 1L;
        private final String region;
        private final int pageCap;
        DynamoTableScanner(String region, int pageCap) {
            this.region  = region;
            this.pageCap = pageCap;
        }

        @Override
        public List<Map<String, AttributeValue>> scanAll(String tableName) {
            try (DynamoDbClient client = DynamoDbClient.builder().region(Region.of(region)).build()) {
                return EventRuleSource.scanAll(client, tableName, pageCap);
            }
        }
    }
}
