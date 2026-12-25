package com.cms.telemetry.sink;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.apache.flink.streaming.api.functions.sink.SinkFunction;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.ConditionalCheckFailedException;
import software.amazon.awssdk.services.dynamodb.model.PutItemRequest;

import java.util.HashMap;
import java.util.Iterator;
import java.util.Map;
import redis.clients.jedis.JedisPool;
import redis.clients.jedis.JedisPoolConfig;

/**
 * Writes telemetry JSON to DynamoDB. Uses Jackson to parse — handles any signal schema.
 * Required DDB keys: vehicleId (S, HASH) + timestamp (N, RANGE).
 * Refreshes DDB client every 30 min to avoid stale SSL connections.
 *
 * <p><b>FWE uploads never overwrite each other</b> (issue
 * {@code 2026-12-07-telemetry-upload-key-collision-same-event-time}). The key's {@code timestamp}
 * is the IoT Core receive time in epoch ms, and two campaigns triggered by one CAN frame are
 * usually received in the same millisecond; a plain PutItem then kept only one of them. A record
 * that carries a {@code campaignSyncId} (an FWE upload) is written by {@link #putUnique}: it takes
 * the first millisecond from its own that no other upload owns, up to {@link #MAX_KEY_PROBES}. The
 * key keeps its meaning and format (epoch ms), so every reader's range query still works; a row
 * that had to move is at most a few ms later than its receive time. dtc-history solves the same
 * problem the same way ({@code MaintenanceProcessor.putNewRow}).
 *
 * <p>An upload is identified by its campaign and its {@code vehicleTime} (the newest sample's car
 * time): attributes every FWE row already stores, so no reader sees a new attribute, and values a
 * re-decode can't change (signal names can, with the decoder manifest the resolver has loaded).
 * Two uploads of one campaign with the same newest sample time whose probes meet (received in the
 * same millisecond, or one moved into the other's) still keep one row, as before the fix: in
 * practice the parts FWE splits one oversized upload into. The S3 backup and the lake keep every
 * part.
 *
 * <p>Records without a {@code campaignSyncId} (simulator MQTT, OEM) keep the plain PutItem.
 *
 * <p><b>Every row expires</b> (issue {@code 2026-12-09-telemetry-table-no-ttl}): it carries
 * {@code ttl} (epoch seconds), the table's TTL attribute ({@code storage_stack.py}), set to the
 * sink's write time plus {@code ttlDays} ({@link #DEFAULT_TTL_DAYS} unless the app property
 * {@code TELEMETRY_TTL_DAYS} says otherwise). Write time, not the record's {@code timestamp}: that
 * comes from the payload, so an old one would expire new data at once and a far-future one would
 * never expire. A record field named {@code ttl} is dropped for the same reason. The ADP lake
 * ignores TTL deletions, so its copy of an admitted car's history stays.
 */
public class DynamoDBTelemetrySink implements SinkFunction<String> {

    /** Builds the DynamoDB client. Serializable because Flink serializes the sink. */
    public interface ClientFactory extends java.io.Serializable {
        DynamoDbClient create();
    }

    /**
     * Most milliseconds past its receive time an FWE upload's row may move. Same bound as
     * dtc-history's {@code MAX_KEY_PROBES}: far above the campaigns one car runs.
     */
    public static final int MAX_KEY_PROBES = 32;

    /**
     * A PutItem may take a millisecond when it is free, or when the row there is this upload's own:
     * same campaign and same {@code vehicleTime}. That is what a Flink replay finds, an SDK retry of
     * a put DynamoDB had applied, and a replay just after the deploy finding the row the old code
     * wrote (rows written since FWTelemetryProcessor emits {@code vehicleTime} carry both; a replay
     * only reaches the last minutes). Any other row belongs to another upload, so the put moves on,
     * including a same-campaign row with no {@code vehicleTime}. None of these names is a DynamoDB
     * reserved word ({@code timestamp} is, so it isn't used).
     */
    public static final String TAKE_SLOT_CONDITION =
            "attribute_not_exists(vehicleId) OR (campaignSyncId = :c AND vehicleTime = :vt)";

    /**
     * {@link #TAKE_SLOT_CONDITION} for an upload with no samples: FWTelemetryProcessor then writes no
     * {@code vehicleTime}. Two such uploads of one campaign in one millisecond keep one row; they
     * carry no values. A same-campaign row that has a {@code vehicleTime} is another upload's.
     */
    public static final String TAKE_SLOT_CONDITION_NO_SAMPLES =
            "attribute_not_exists(vehicleId) OR (campaignSyncId = :c AND attribute_not_exists(vehicleTime))";

    private transient DynamoDbClient ddb;
    private transient ObjectMapper mapper;
    private transient long clientCreatedAt;
    private transient redis.clients.jedis.JedisPool redisPool;
    private final String tableName;
    private final String redisEndpoint;
    private final ClientFactory clientFactory;
    private final int ttlDays;
    /** Days a row lives after it is written, unless {@code TELEMETRY_TTL_DAYS} says otherwise. */
    public static final int DEFAULT_TTL_DAYS = 90;
    private static final long CLIENT_REFRESH_MS = 30 * 60 * 1000; // 30 min
    private static final CloudWatchLogger CW = CloudWatchLogger.forProcessor("DynamoDBTelemetrySink");
    private static final java.util.concurrent.atomic.AtomicLong WRITES = new java.util.concurrent.atomic.AtomicLong();
    private static final java.util.concurrent.atomic.AtomicLong ERRORS = new java.util.concurrent.atomic.AtomicLong();
    /** FWE upload rows written past their receive millisecond because another upload owned it. */
    static final java.util.concurrent.atomic.AtomicLong MOVED = new java.util.concurrent.atomic.AtomicLong();
    /** FWE uploads not written because every probed millisecond belonged to another upload. */
    static final java.util.concurrent.atomic.AtomicLong NO_FREE_KEY = new java.util.concurrent.atomic.AtomicLong();

    public DynamoDBTelemetrySink(String tableName) {
        this(tableName, "", null, DEFAULT_TTL_DAYS);
    }

    public DynamoDBTelemetrySink(String tableName, String redisEndpoint) {
        this(tableName, redisEndpoint, null, DEFAULT_TTL_DAYS);
    }

    /** {@code clientFactory} null builds {@code DynamoDbClient.create()}; tests pass a fake. */
    public DynamoDBTelemetrySink(String tableName, String redisEndpoint, ClientFactory clientFactory) {
        this(tableName, redisEndpoint, clientFactory, DEFAULT_TTL_DAYS);
    }

    /**
     * @param ttlDays days after the sink's write time before DynamoDB expires the row; must be in [1, 3650].
     */
    public DynamoDBTelemetrySink(String tableName, String redisEndpoint, ClientFactory clientFactory, int ttlDays) {
        if (ttlDays < 1 || ttlDays > 3650)
            throw new IllegalArgumentException("TELEMETRY_TTL_DAYS must be in [1, 3650]: " + ttlDays);
        this.tableName = tableName;
        this.redisEndpoint = redisEndpoint != null ? redisEndpoint : "";
        this.clientFactory = clientFactory;
        this.ttlDays = ttlDays;
    }

    /** Days a row lives after it is written. */
    public int ttlDays() {
        return ttlDays;
    }

    /** Table the sink writes to. */
    public String tableName() {
        return tableName;
    }

    /** Overridden in tests to control the clock without adding a non-serializable field. */
    protected long nowMillis() {
        return System.currentTimeMillis();
    }

    private DynamoDbClient getClient() {
        long now = System.currentTimeMillis();
        if (ddb == null || (now - clientCreatedAt) > CLIENT_REFRESH_MS) {
            if (ddb != null) {
                try { ddb.close(); } catch (Exception ignored) {}
            }
            ddb = clientFactory != null ? clientFactory.create() : DynamoDbClient.create();
            clientCreatedAt = now;
        }
        return ddb;
    }

    @Override
    public void invoke(String json, Context context) throws Exception {
        if (mapper == null) mapper = new ObjectMapper();
        if (redisPool == null && !redisEndpoint.isEmpty()) {
            try {
                JedisPoolConfig cfg = new JedisPoolConfig();
                cfg.setMaxTotal(4);
                redisPool = new JedisPool(cfg, redisEndpoint, 6379, 2000);
            } catch (Exception e) {
                CW.error("Redis init failed: %s", e.getMessage());
            }
        }
        try {
            JsonNode root = mapper.readTree(json);
            String vehicleId = root.has("vehicleId") ? root.get("vehicleId").asText() : null;
            if (vehicleId == null || vehicleId.isEmpty()) return;

            long timestamp = root.has("timestamp") ? root.get("timestamp").asLong() : System.currentTimeMillis();

            Map<String, AttributeValue> item = new HashMap<>();
            item.put("vehicleId", AttributeValue.builder().s(vehicleId).build());
            item.put("timestamp", AttributeValue.builder().n(String.valueOf(timestamp)).build());

            // Look up active trip ID from Redis (set by TripProcessor)
            if (redisPool != null && !root.has("tripId")) {
                try (redis.clients.jedis.Jedis jedis = redisPool.getResource()) {
                    String activeTripId = jedis.get("vehicle:" + vehicleId + ":activeTrip");
                    if (activeTripId != null) {
                        item.put("tripId", AttributeValue.builder().s(activeTripId).build());
                    }
                } catch (Exception e) {
                    // Redis unavailable — skip trip tagging
                }
            }

            Iterator<String> fields = root.fieldNames();
            while (fields.hasNext()) {
                String field = fields.next();
                if ("vehicleId".equals(field) || "timestamp".equals(field) || "ttl".equals(field)) continue;
                JsonNode val = root.get(field);
                if (val.isNull()) continue;
                if (val.isBoolean()) {
                    item.put(field, AttributeValue.builder().bool(val.asBoolean()).build());
                } else if (val.isNumber()) {
                    item.put(field, AttributeValue.builder().n(val.asText()).build());
                } else if (val.isTextual()) {
                    String text = val.asText();
                    if (!text.isEmpty()) {
                        item.put(field, AttributeValue.builder().s(text).build());
                    }
                }
            }

            // TTL: sink write time (not vehicle timestamp). Set after the field loop so a record
            // field named "ttl" never reaches the item — the server-side value always wins.
            long ttlSeconds = nowMillis() / 1000 + (long) ttlDays * 86400L;
            item.put("ttl", AttributeValue.builder().n(String.valueOf(ttlSeconds)).build());

            AttributeValue campaign = item.get("campaignSyncId");
            if (campaign != null && campaign.s() != null) {
                long key = putUnique(item, timestamp, campaign.s());
                if (key < 0) return;
            } else {
                put(PutItemRequest.builder().tableName(tableName).item(item).build());
            }
            long count = WRITES.incrementAndGet();
            if (count % 10 == 1) {
                CW.info("DDB write #%d: vehicle=%s table=%s", count, vehicleId, tableName);
            }
        } catch (Exception e) {
            ERRORS.incrementAndGet();
            CW.error("DDB write failed (total errors=%d, table=%s): %s", ERRORS.get(), tableName, e.getMessage());
            System.err.println("DDB write failed (" + tableName + "): " + e.getMessage());
        }
    }

    /**
     * Writes an FWE upload's row at {@code receivedMs}, or at the first later millisecond (up to
     * {@link #MAX_KEY_PROBES} - 1 later) that {@link #TAKE_SLOT_CONDITION} (or
     * {@link #TAKE_SLOT_CONDITION_NO_SAMPLES}) lets it take. Never overwrites another upload's row.
     *
     * @return the {@code timestamp} the row was written at, or -1 when every probed millisecond
     *         belonged to another upload (logged; the row is not written)
     */
    long putUnique(Map<String, AttributeValue> item, long receivedMs, String campaignSyncId) {
        Map<String, AttributeValue> values = new HashMap<>();
        values.put(":c", AttributeValue.builder().s(campaignSyncId).build());
        AttributeValue vehicleTime = item.get("vehicleTime");
        String condition;
        if (vehicleTime != null && vehicleTime.n() != null) {
            values.put(":vt", vehicleTime);
            condition = TAKE_SLOT_CONDITION;
        } else {
            condition = TAKE_SLOT_CONDITION_NO_SAMPLES;
        }
        for (int probe = 0; probe < MAX_KEY_PROBES; probe++) {
            long key = receivedMs + probe;
            item.put("timestamp", AttributeValue.builder().n(String.valueOf(key)).build());
            try {
                put(PutItemRequest.builder()
                        .tableName(tableName)
                        .item(item)
                        .conditionExpression(condition)
                        .expressionAttributeValues(values)
                        .build());
                if (probe > 0) {
                    long moved = MOVED.incrementAndGet();
                    CW.info("Telemetry row for %s (%s) written at %d, +%d ms: another upload owns %d (moved total=%d)",
                            attr(item, "vehicleId"), printable(campaignSyncId), key, probe, receivedMs, moved);
                }
                return key;
            } catch (ConditionalCheckFailedException taken) {
                // Another upload owns this millisecond; try the next one.
            }
        }
        long n = NO_FREE_KEY.incrementAndGet();
        CW.error("Telemetry row for %s (%s) NOT written: %d to %d all belong to other uploads (total=%d)",
                attr(item, "vehicleId"), printable(campaignSyncId), receivedMs, receivedMs + MAX_KEY_PROBES - 1, n);
        return -1L;
    }

    /**
     * PutItem with one retry on a fresh client after a connection-type error. A conditional
     * failure is not retried: the caller decides what it means.
     */
    private void put(PutItemRequest req) {
        try {
            getClient().putItem(req);
        } catch (ConditionalCheckFailedException e) {
            throw e;
        } catch (Exception e) {
            // Force client refresh on connection errors and retry once
            if (ddb != null) { try { ddb.close(); } catch (Exception ignored) {} }
            ddb = null;
            getClient().putItem(req);
        }
    }

    private static String attr(Map<String, AttributeValue> item, String name) {
        AttributeValue v = item.get(name);
        return v == null || v.s() == null ? "-" : printable(v.s());
    }

    /**
     * Vehicle ids and campaign sync ids come from vehicle uploads: cut to 120 characters and
     * escape control characters before they are logged, so a crafted value can't forge log lines.
     */
    static String printable(String s) {
        if (s == null) return "-";
        StringBuilder b = new StringBuilder(Math.min(s.length(), 120) + 3);
        for (int i = 0; i < s.length() && b.length() < 120; i++) {
            char c = s.charAt(i);
            if (c < 0x20 || c == 0x7f) b.append(String.format("\\u%04x", (int) c));
            else b.append(c);
        }
        if (s.length() > 120) b.append("...");
        return b.toString();
    }
}
