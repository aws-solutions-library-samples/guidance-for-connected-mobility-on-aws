package com.cms.telemetry;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import redis.clients.jedis.Jedis;
import redis.clients.jedis.JedisPool;
import redis.clients.jedis.Pipeline;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.io.Serializable;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

/**
 * Loads signal catalog from DDB, caches in Redis, provides json_field → signal_id mapping.
 * Checks signal_catalog:version in Redis for hot-reload.
 */
public class SignalCatalogLoader implements Serializable {

    private static final Logger LOG = LoggerFactory.getLogger(SignalCatalogLoader.class);

    // volatile: the loader is shared (static) by every subtask thread in the TaskManager, and isLoaded() gates decoding.
    private transient volatile Map<String, String> jsonFieldToId;   // "speed" → "66"
    private transient volatile Map<String, String> idToMeta;        // "66" → "speed|Vehicle.Speed|mph|float"
    private transient String lastVersion;
    private transient Set<String> lastSkipped;             // rows buildMaps skipped at the last load

    private final String catalogTableName;

    public SignalCatalogLoader(String catalogTableName) {
        this.catalogTableName = catalogTableName;
    }

    /** Get signal ID for a JSON field name. Returns null if not in catalog. */
    public String getSignalId(String jsonField) {
        if (jsonFieldToId == null) return null;
        return jsonFieldToId.get(jsonField);
    }

    /** Get the full mapping (json_field → signal_id). Empty until a catalog load has succeeded. */
    public Map<String, String> getMapping() {
        return jsonFieldToId != null ? jsonFieldToId : Map.of();
    }

    /**
     * True once a catalog load from DynamoDB has succeeded in this JVM. Until then nothing may be
     * decoded: there is no fallback mapping (issues/2026-12-07-flink-catalog-fallback-map-wrong-ids).
     */
    public boolean isLoaded() {
        return jsonFieldToId != null;
    }

    /** One scan of the active catalog rows (one page). Package-private so tests can make it fail. */
    List<Map<String, AttributeValue>> scanActiveRows() {
        try (DynamoDbClient ddb = DynamoDbClient.builder().build()) {
            ScanResponse resp = ddb.scan(ScanRequest.builder()
                    .tableName(catalogTableName)
                    .filterExpression("#s = :active")
                    .expressionAttributeNames(Map.of("#s", "status"))
                    .expressionAttributeValues(Map.of(":active", AttributeValue.builder().s("active").build()))
                    .build());
            return resp.items();
        }
    }

    /**
     * Load catalog from DDB, cache in Redis, build in-memory maps.
     * Call once at startup, then periodically via checkForUpdates().
     *
     * <p>If the scan fails, the maps from the last good load are kept. If no load has succeeded
     * yet, the maps stay unset and {@link #isLoaded()} stays false, so the caller decodes nothing
     * until a later load succeeds. There is deliberately no hard-coded fallback: the old one mapped
     * all 19 of its fields to IDs that belong to other signals in the catalog (e.g. {@code speed} → 1,
     * which is {@code abs_act}), so readers labelled values with the wrong signal.
     */
    public void load(JedisPool pool) {
        try {
            Maps maps = buildMaps(scanActiveRows());
            Map<String, String> fieldToId = maps.fieldToId;
            Map<String, String> idMeta = maps.idMeta;
            // Logged when the set changes, not on every 60 s reload.
            Set<String> skippedNow = new HashSet<>(maps.skipped);
            if (!skippedNow.equals(lastSkipped)) {
                if (!maps.skipped.isEmpty()) {
                    LOG.warn("Signal catalog: skipped {} row(s) with json_field but no usable numeric signal_id: {}",
                            maps.skipped.size(),
                            CampaignSchemeValidator.sanitize(String.join(",", maps.skipped)));
                }
                lastSkipped = skippedNow;
            }

            // idToMeta first: a thread that sees isLoaded() true then also sees the matching meta map.
            this.idToMeta = idMeta;
            this.jsonFieldToId = fieldToId;

            // Cache in Redis
            if (pool != null) {
                try {
                    Jedis jedis = pool.getResource();
                    try {
                        if (!fieldToId.isEmpty()) {
                            Pipeline p = jedis.pipelined();
                            p.del("signal_catalog:map", "signal_catalog:reverse");
                            p.hset("signal_catalog:map", fieldToId);
                            p.hset("signal_catalog:reverse", idMeta);
                            p.incr("signal_catalog:version");
                            p.sync();
                            // Read version back
                            Pipeline p2 = jedis.pipelined();
                            redis.clients.jedis.Response<String> vr = p2.get("signal_catalog:version");
                            p2.sync();
                            lastVersion = vr.get();
                        }
                    } finally {
                        jedis.close();
                    }
                } catch (Exception ignored) {}
            }

            LOG.info("Signal catalog loaded: {} signals from {}", fieldToId.size(), catalogTableName);

        } catch (Exception e) {
            if (jsonFieldToId == null) {
                LOG.error("Failed to load signal catalog from {}: {}. No catalog has loaded yet, so no telemetry "
                        + "is decoded until a load succeeds (no fallback mapping).", catalogTableName, e.getMessage());
            } else {
                LOG.error("Failed to load signal catalog from {}: {}. Keeping the last good load ({} signals).",
                        catalogTableName, e.getMessage(), jsonFieldToId.size());
            }
        }
    }

    /** The two catalog maps plus the names of rows left out of them. */
    static final class Maps {
        final Map<String, String> fieldToId = new HashMap<>();   // json_field → signal_id
        final Map<String, String> idMeta = new HashMap<>();      // signal_id → "json_field|vss_path|unit|data_type"
        final List<String> skipped = new ArrayList<>();          // signal_name of rows with a json_field but no usable ID
    }

    /**
     * Build json_field → signal_id and signal_id → meta from catalog items.
     *
     * <p>Only a row's own numeric {@code signal_id} is used. A row with a {@code json_field} whose
     * {@code signal_id} is missing, not a DDB number, or not a non-negative integer is left out of
     * both maps and named in {@link Maps#skipped}. It is never given an ID of its own: the old
     * fallback, the row's scan position, could equal a real signal's ID, so that row's field was
     * written into the real signal's Redis slot and could replace its {@code signal_catalog:reverse}
     * entry (issues/2026-12-07-signal-catalog-positional-id-collision). Rows without a
     * {@code json_field} are ignored, as before.
     */
    static Maps buildMaps(List<Map<String, AttributeValue>> items) {
        Maps maps = new Maps();
        // D10: an ID's emit_json_field (on the canonical primary row of a merged ID) picks the
        // row whose json_field is written to idMeta, whatever the scan order. IDs without one
        // keep the last row scanned. fieldToId still holds every row's json_field.
        Map<String, String> emitById = new HashMap<>();
        for (Map<String, AttributeValue> item : items) {
            String emit = str(item, "emit_json_field");
            String id = numericSignalId(item.get("signal_id"));
            if (!emit.isEmpty() && id != null) emitById.put(id, emit);
        }
        Set<String> emitRowSeen = new HashSet<>();
        for (Map<String, AttributeValue> item : items) {
            String jsonField = str(item, "json_field");
            if (jsonField.isEmpty()) continue;
            String signalId = numericSignalId(item.get("signal_id"));
            if (signalId == null) {
                String name = str(item, "signal_name");
                maps.skipped.add(name.isEmpty() ? jsonField : name);
                continue;
            }
            maps.fieldToId.put(jsonField, signalId);
            boolean isEmitRow = jsonField.equals(emitById.get(signalId));
            if (emitRowSeen.contains(signalId) && !isEmitRow) continue;
            if (isEmitRow) emitRowSeen.add(signalId);
            maps.idMeta.put(signalId, String.join("|", jsonField, str(item, "vss_path"),
                    str(item, "unit"), str(item, "data_type")));
        }
        return maps;
    }

    /** The ID as a canonical decimal string, or null when it is absent or not a non-negative integer. */
    private static String numericSignalId(AttributeValue v) {
        if (v == null || v.n() == null) return null;
        try {
            long parsed = new java.math.BigDecimal(v.n().trim()).longValueExact();
            return parsed >= 0 ? String.valueOf(parsed) : null;
        } catch (ArithmeticException | NumberFormatException e) {
            return null;
        }
    }

    private static String str(Map<String, AttributeValue> item, String key) {
        AttributeValue v = item.get(key);
        return (v == null || v.s() == null) ? "" : v.s();
    }

    /** Reload catalog from DDB. Called periodically by router. */
    public boolean checkForUpdates(JedisPool pool) {
        try {
            int prevSize = jsonFieldToId != null ? jsonFieldToId.size() : 0;
            load(pool);
            int newSize = jsonFieldToId != null ? jsonFieldToId.size() : 0;
            if (newSize != prevSize) {
                LOG.info("Signal catalog updated: {} → {} signals", prevSize, newSize);
                return true;
            }
        } catch (Exception e) {
            LOG.warn("Failed to reload catalog: {}", e.getMessage());
        }
        return false;
    }
}
