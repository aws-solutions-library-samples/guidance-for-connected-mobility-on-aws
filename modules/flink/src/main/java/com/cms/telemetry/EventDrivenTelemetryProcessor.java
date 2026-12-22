package com.cms.telemetry;

import com.amazonaws.services.kinesisanalytics.runtime.KinesisAnalyticsRuntime;
import org.apache.flink.api.common.eventtime.WatermarkStrategy;
import org.apache.flink.api.common.serialization.SimpleStringSchema;
import org.apache.flink.api.java.utils.ParameterTool;
import org.apache.flink.connector.kafka.source.KafkaSource;
import org.apache.flink.connector.kafka.source.enumerator.initializer.OffsetsInitializer;
import org.apache.flink.connector.kafka.sink.KafkaRecordSerializationSchema;
import org.apache.flink.connector.kafka.sink.KafkaSink;
import org.apache.flink.streaming.api.datastream.DataStream;
import org.apache.flink.streaming.api.environment.LocalStreamEnvironment;
import org.apache.flink.streaming.api.environment.StreamExecutionEnvironment;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import redis.clients.jedis.Jedis;
import redis.clients.jedis.JedisPool;
import redis.clients.jedis.JedisPoolConfig;
import redis.clients.jedis.Pipeline;
import redis.clients.jedis.params.XAddParams;
import redis.clients.jedis.StreamEntryID;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.QueryRequest;
import software.amazon.awssdk.services.dynamodb.model.QueryResponse;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.regions.Region;

import java.io.IOException;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.Iterator;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.Properties;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicLong;

/**
 * Event-Driven Telemetry Router
 *
 * Reads clean JSON from cms-telemetry-preprocessed, writes vehicle state to Redis,
 * and fans out to domain-specific Kafka topics.
 *
 * Redis writes per message (pipelined):
 *   vehicle:{id}:signals     — all signal values keyed by signal_id
 *   vehicle:{id}:timestamps  — per-signal last-update timestamp
 *   vehicle:{id}:meta        — connection state, trip, driver
 *   vehicle:{id}:stream      — append to stream (sparkline history, max 100)
 *   vehicle:locations         — GEOADD for map view
 */
public class EventDrivenTelemetryProcessor {

    private static final Logger LOG = LoggerFactory.getLogger(EventDrivenTelemetryProcessor.class);
    private static final ObjectMapper MAPPER = new ObjectMapper();
    static volatile JedisPool jedisPool;
    static volatile SignalCatalogLoader catalogLoader;
    static volatile DynamoDbClient ddbClient;
    static volatile long lastCatalogCheck = 0;
    private static final int REDIS_TTL = 300;
    private static final int LKS_TTL = 86400 * 7; // 7 days — persist last known state after disconnect
    private static final long CATALOG_CHECK_INTERVAL_MS = 60_000;

    /**
     * Maximum age (seconds) a signal sample time may lag behind IoT arrival time before
     * it is excluded from the live write.  Set via app property "live.max.age.seconds"
     * (deployment/stacks/flink_stack.py from deployment/config/fwe_lake.yaml
     * key live_max_age_seconds).  Default 172800 = 2 days.
     *
     * <p>The live path only receives uploads under the 900 s late-upload threshold
     * (D6a), so this bounds bad car clocks: a sample could arrive within the 900 s
     * window yet carry a sample time hours or days old if the car clock is broken.
     * The lake (fwe-lake-writer) keeps every sample regardless.
     *
     * <p>spec 2026-12-01-fwe-every-sample-stored D6 / T8.1
     */
    static volatile long liveMaxAgeSec = 172800L;

    /**
     * SHA1 of {@link #LUA_SCRIPT} as returned by Redis SCRIPT LOAD.
     * Loaded lazily on first FWE-path record; never null after first load.
     * Reset to null only by tests (to force re-load against a fresh Redis instance).
     */
    static volatile String luaScriptSha = null;

    /**
     * Lua car-time guard script loaded from classpath resource
     * {@code /car_time_guard.lua}.  Used by EVALSHA on every FWE-path record.
     */
    static final String LUA_SCRIPT;
    static {
        try (InputStream is = EventDrivenTelemetryProcessor.class
                .getResourceAsStream("/car_time_guard.lua")) {
            LUA_SCRIPT = new String(
                    Objects.requireNonNull(is, "/car_time_guard.lua not found in classpath")
                           .readAllBytes(),
                    StandardCharsets.UTF_8);
        } catch (IOException e) {
            throw new ExceptionInInitializerError(e);
        }
    }

    /**
     * Unmatched-field observability. Every JSON field on an incoming
     * telemetry message that has no corresponding {@code json_field} entry
     * in the signal catalog is silently dropped by the field-iteration
     * loop in {@link #writeVehicleState}. That silent drop hid the
     * simulator's actuator field-mapping bug for weeks — see
     * {@code issues/2026-08-03-sim-actuator-field-mapping/report.md} and
     * the class-of-defect predecessor at
     * {@code issues/2026-06-22-flink-campaign-sync-processor-decoder-default-hides-data-bugs/}.
     *
     * We log ONE {@code LOG.warn} per unique unmatched field name (via
     * {@link ConcurrentHashMap#newKeySet()} for atomic first-sighting),
     * plus keep a running counter so grep'ing CloudWatch reveals both
     * "this field is being dropped" and "it's being dropped a LOT".
     * Set is bounded implicitly by the finite json_field vocabulary of
     * telemetry emitters — worst-case ~100s of entries. Reset only on
     * task restart.
     */
    static final Set<String> LOGGED_UNMATCHED_FIELDS =
            ConcurrentHashMap.newKeySet();
    static final ConcurrentHashMap<String, AtomicLong> UNMATCHED_FIELD_COUNTS =
            new ConcurrentHashMap<>();
    /** Records not decoded because no signal catalog has loaded yet in this JVM (logged at powers of two). */
    static final AtomicLong CATALOG_NOT_LOADED_DROPS = new AtomicLong();
    /** JSON envelope keys that are metadata, not signal values. Not warned about. */
    static final Set<String> ENVELOPE_KEYS = Set.of(
            "vehicleId", "timestamp", "tripId", "driverId", "source",
            "fleetId", "engineEvent", "safetyEvents", "vin", "eventType",
            "campaignName", "campaignArn", "collectionSchemeName", "signals",
            "messageId", "receivedAt",
            // FWE additions (spec 2026-12-01-fwe-every-sample-stored D6 / T8.1 req 4):
            // vehicleTime (epoch ms of largest sample in record) and signalTimes (object
            // mapping field names to per-signal sample epoch ms) are metadata, not signals.
            "vehicleTime", "signalTimes"
    );

    private static ParameterTool loadApplicationParameters(String[] args, StreamExecutionEnvironment env) throws IOException {
        if (env instanceof LocalStreamEnvironment) return ParameterTool.fromArgs(args);
        Map<String, Properties> props = KinesisAnalyticsRuntime.getApplicationProperties();
        Properties p = props.get("consumer.config.0");
        if (p == null) throw new RuntimeException("consumer.config.0 not found");
        Map<String, String> map = new HashMap<>();
        p.forEach((k, v) -> map.put((String) k, (String) v));
        return ParameterTool.fromMap(map);
    }

    public static void execute(String[] args) throws Exception {
        LOG.warn("=== EVENT-DRIVEN TELEMETRY ROUTER STARTING ===");

        StreamExecutionEnvironment env = StreamExecutionEnvironment.getExecutionEnvironment();
        ParameterTool params = loadApplicationParameters(args, env);

        String bootstrapServers = params.get("bootstrap.servers", "localhost:9092");
        String saslJaasConfig = params.get("sasl.jaas.config", "");
        String groupId = params.get("group.id", "cms-event-driven-telemetry-processor-consumer");
        String redisEndpoint = params.get("REDIS_ENDPOINT", "");
        String region = params.get("aws.region", System.getenv("AWS_REGION") != null ? System.getenv("AWS_REGION") : "us-east-2");
        String stage = params.get("DEPLOYMENT_STAGE", "prod");
        String catalogTable = params.get("CATALOG_TABLE",
            params.get("SIGNAL_CATALOG_TABLE", "cms-" + stage + "-signal-catalog"));
        String enrollmentTable = params.get("ENROLLMENT_TABLE",
            params.get("FLEET_ENROLLMENT_TABLE", "cms-" + stage + "-storage-fleet-enrollment"));

        // D6 / T8.1: live-path car-time guard window.
        // Signals with sample times older than this many seconds before IoT arrival are
        // excluded from the live Redis write.  Set from app property "live.max.age.seconds"
        // which deployment/stacks/flink_stack.py reads from deployment/config/fwe_lake.yaml
        // key live_max_age_seconds.  Default 172800 = 2 days.
        liveMaxAgeSec = Long.parseLong(params.get("live.max.age.seconds", "172800"));
        LOG.info("🔴 Config: live.max.age.seconds={}", liveMaxAgeSec);

        LOG.info("🔴 Config: redis={}, catalogTable={}, region={}", redisEndpoint, catalogTable, region);

        if (bootstrapServers.equals("localhost:9092") || saslJaasConfig.isEmpty()) {
            throw new RuntimeException("Missing required Kafka configuration");
        }

        Properties kafkaProps = new Properties();
        kafkaProps.setProperty("bootstrap.servers", bootstrapServers);
        kafkaProps.setProperty("security.protocol", "SASL_SSL");
        kafkaProps.setProperty("sasl.mechanism", "AWS_MSK_IAM");
        kafkaProps.setProperty("sasl.jaas.config", saslJaasConfig);
        kafkaProps.setProperty("sasl.client.callback.handler.class",
                "software.amazon.msk.auth.iam.IAMClientCallbackHandler");

        KafkaSource<String> source = KafkaSource.<String>builder()
                .setBootstrapServers(bootstrapServers)
                .setTopics("cms-telemetry-preprocessed")
                .setGroupId(groupId)
                // latest(): stay at the cms-telemetry-preprocessed tail. SKIP_RESTORE redeploys
                // reset this earliest()-based source to offset 0, forcing a ~1.5M-record replay
                // (today's records sit at the tail) and re-flooding the fan-out topics ahead of
                // live data. See issues/2026-06-12-flink-domain-consumer-backlog-reset.
                .setStartingOffsets(OffsetsInitializer.latest())
                .setValueOnlyDeserializer(new SimpleStringSchema())
                .setProperties(KafkaConfig.withReconnect(kafkaProps))
                .build();

        KafkaSink<String> processedSink = createKafkaSink(bootstrapServers, kafkaProps, "cms-telemetry-processed");
        KafkaSink<String> tripsSink = createKafkaSink(bootstrapServers, kafkaProps, "cms-telemetry-trips");
        KafkaSink<String> safetySink = createKafkaSink(bootstrapServers, kafkaProps, "cms-telemetry-safety");
        KafkaSink<String> maintenanceSink = createKafkaSink(bootstrapServers, kafkaProps, "cms-telemetry-maintenance");

        DataStream<String> telemetryStream = env.fromSource(
                source, WatermarkStrategy.noWatermarks(), "Preprocessed Telemetry Source");

        // Filter stale messages — threshold configurable via MAX_RECORD_AGE_MS application
        // property (default 24h = 86_400_000 ms). Set higher (e.g. 30 days = 2_592_000_000 ms)
        // when running a backlog-replay window where the connector emits records with
        // original event timestamps from days/weeks ago. Restore default once backlog is
        // burned down to prevent stale-data corruption of downstream dashboards.
        long maxRecordAgeMs = Long.parseLong(params.get("MAX_RECORD_AGE_MS", "86400000"));
        LOG.warn("=== Timestamp filter: max age = {} ms ({} days)", maxRecordAgeMs, maxRecordAgeMs / 86_400_000.0);
        DataStream<String> validStream = telemetryStream
                .filter(json -> {
                    String ts = extractJsonValue(json, "timestamp");
                    if (ts == null) return true;
                    try {
                        long age = System.currentTimeMillis() - Long.parseLong(ts);
                        return age <= maxRecordAgeMs;
                    } catch (NumberFormatException e) { return true; }
                })
                .name("Timestamp Filter");

        // Write to Redis and route to processed topic.
        // redisWriter() captures rHost, catTable, and liveMaxAgeSec in a named, serialisable
        // function so the TaskManager sees the deployment-time value from the JobManager.
        // A lambda would capture the same local, but a named class is easier to serialise,
        // round-trip-test (InstantiationUtil), and read (F12.1 L-M2).
        validStream
                .map(redisWriter(redisEndpoint, catalogTable, liveMaxAgeSec))
                .sinkTo(processedSink)
                .name("Processed Telemetry Sink");

        // Route to domain topics
        validStream.filter(json -> extractJsonValue(json, "vehicleId") != null)
                .sinkTo(tripsSink).name("Trip Events Sink");
        validStream.sinkTo(safetySink).name("Safety Telemetry Sink");
        validStream.sinkTo(maintenanceSink).name("Maintenance Telemetry Sink");

        // Route to per-fleet topics for real-time distribution
        String enrollTable = enrollmentTable;
        String rHostFleet = redisEndpoint;
        String regionFleet = region;
        validStream
                .filter(json -> extractJsonValue(json, "vehicleId") != null)
                .map(json -> {
                    String vehicleId = extractJsonValue(json, "vehicleId");
                    String fleetId = lookupFleetId(vehicleId, rHostFleet, enrollTable, regionFleet);
                    if (fleetId != null) {
                        // Inject fleetId into the message for downstream consumers
                        try {
                            JsonNode root = MAPPER.readTree(json);
                            ((com.fasterxml.jackson.databind.node.ObjectNode) root).put("fleetId", fleetId);
                            return MAPPER.writeValueAsString(root);
                        } catch (Exception e) { return json; }
                    }
                    return null; // no fleet = unassigned
                })
                .filter(json -> json != null)
                .sinkTo(KafkaSink.<String>builder()
                        .setBootstrapServers(bootstrapServers)
                        .setRecordSerializer(KafkaRecordSerializationSchema.<String>builder()
                                .setTopicSelector(json -> {
                                    String fid = extractJsonValue(json, "fleetId");
                                    return fid != null ? "cms-fleet-" + fid + "-telemetry" : "cms-telemetry-unassigned";
                                })
                                .setValueSerializationSchema(new SimpleStringSchema())
                                .build())
                        .setKafkaProducerConfig(kafkaProps)
                        .build())
                .name("Per-Fleet Telemetry Sink");

        env.execute("Event-Driven CMS Telemetry Router");
    }

    static void writeVehicleState(String vehicleId, String json, String redisHost, String catalogTable) {
        writeVehicleState(vehicleId, json, redisHost, catalogTable, liveMaxAgeSec);
    }

    static void writeVehicleState(String vehicleId, String json, String redisHost, String catalogTable,
                                  long liveMaxAgeSecParam) {
        try {
            if (jedisPool == null) {
                JedisPoolConfig cfg = new JedisPoolConfig();
                cfg.setMaxTotal(8);
                cfg.setMaxIdle(4);
                jedisPool = new JedisPool(cfg, redisHost, 6379, 2000);
                LOG.info("🔴 Redis pool created: host={}", redisHost);
            }

            // Load/refresh signal catalog
            if (catalogLoader == null) {
                LOG.info("🔴 Loading signal catalog from table: {}", catalogTable);
                catalogLoader = new SignalCatalogLoader(catalogTable);
                catalogLoader.load(jedisPool);
                if (catalogLoader.isLoaded()) {
                    LOG.info("🔴 Signal catalog loaded: {} mappings", catalogLoader.getMapping().size());
                } else {
                    LOG.warn("🔴 Signal catalog not loaded; nothing is decoded until a load succeeds");
                }
            } else {
                long now = System.currentTimeMillis();
                if (now - lastCatalogCheck > CATALOG_CHECK_INTERVAL_MS) {
                    lastCatalogCheck = now;
                    catalogLoader.checkForUpdates(jedisPool);
                }
            }

            // Fail closed until a catalog load has succeeded: there are no fallback IDs, and decoding
            // against an empty map would log every field as missing from the catalog
            // (issues/2026-12-07-flink-catalog-fallback-map-wrong-ids).
            if (!catalogLoader.isLoaded()) {
                long n = CATALOG_NOT_LOADED_DROPS.incrementAndGet();
                if ((n & (n - 1)) == 0) {
                    LOG.warn("🔴 Signal catalog not loaded yet: record not decoded ({} so far; sample vehicle={}). "
                            + "Retried every {} s; see 'Failed to load signal catalog'.",
                            n, CampaignSchemeValidator.sanitize(vehicleId != null ? vehicleId : ""),
                            CATALOG_CHECK_INTERVAL_MS / 1000);
                }
                return;
            }

            // Parse JSON with Jackson
            JsonNode root = MAPPER.readTree(json);
            Map<String, String> catalog = catalogLoader.getMapping();
            long nowMs = System.currentTimeMillis();
            String nowStr = String.valueOf(nowMs);

            // FWE path: a record carries signalTimes (object: field → sample epoch ms)
            // when it was decoded from a FleetWise upload by FWTelemetryProcessor (T7.2).
            // Simulator and OEM records do not carry signalTimes (legacy / blind-write path).
            JsonNode signalTimesJsonNode = root.get("signalTimes");
            boolean fwePath = signalTimesJsonNode != null
                    && !signalTimesJsonNode.isNull()
                    && signalTimesJsonNode.isObject();

            // Map all JSON fields → signal IDs (catalog lookup).
            // Used in both paths; unmatched-field observability logic unchanged.
            Map<String, String> sigIdToValue = new HashMap<>();
            Iterator<String> fieldNames = root.fieldNames();
            while (fieldNames.hasNext()) {
                String field = fieldNames.next();
                String sigId = catalog.get(field);
                if (sigId != null) {
                    JsonNode val = root.get(field);
                    String strVal = val.isTextual() ? val.asText() : val.toString();
                    // Clean boolean/number formatting
                    if (val.isBoolean()) strVal = String.valueOf(val.asBoolean());
                    else if (val.isNumber()) strVal = val.asText();
                    sigIdToValue.put(sigId, strVal);
                } else if (!ENVELOPE_KEYS.contains(field)) {
                    AtomicLong counter = UNMATCHED_FIELD_COUNTS
                            .computeIfAbsent(field, k -> new AtomicLong());
                    long n = counter.incrementAndGet();
                    if (LOGGED_UNMATCHED_FIELDS.add(field)) {
                        LOG.warn("🔴 Unmatched telemetry field '{}' has no json_field entry in signal_catalog, or its row has no numeric signal_id (see the 'Signal catalog: skipped' warning) — dropped (first sighting; sample vehicle={}). Add a catalog row (see deployment/scripts/patch_catalog_actuator_aliases.py for the alias pattern) OR remove the field from the emitter.",
                                CampaignSchemeValidator.sanitize(field != null ? field : ""), CampaignSchemeValidator.sanitize(vehicleId != null ? vehicleId : ""));
                    } else if ((n & (n - 1)) == 0) {
                        LOG.warn("🔴 Unmatched telemetry field '{}' dropped {} times (still no catalog entry).", CampaignSchemeValidator.sanitize(field != null ? field : ""), n);
                    }
                }
            }

            if (sigIdToValue.isEmpty()) {
                LOG.info("🔴 No signals mapped for vehicle={}, catalog size={}, json fields sample={}",
                    CampaignSchemeValidator.sanitize(vehicleId != null ? vehicleId : ""), catalog.size(), CampaignSchemeValidator.sanitize(json.substring(0, Math.min(200, json.length()))));
                return;
            }

            LOG.info("🔴 Writing {} signals to Redis for vehicle={}", sigIdToValue.size(), CampaignSchemeValidator.sanitize(vehicleId != null ? vehicleId : ""));

            String sigKey    = "vehicle:" + vehicleId + ":signals";
            String tsKey     = "vehicle:" + vehicleId + ":timestamps";
            String metaKey   = "vehicle:" + vehicleId + ":meta";
            String streamKey = "vehicle:" + vehicleId + ":stream";

            try (Jedis jedis = jedisPool.getResource()) {
                if (fwePath) {
                    writeFwePath(vehicleId, root, jedis, sigIdToValue, signalTimesJsonNode,
                            catalog, sigKey, tsKey, metaKey, streamKey, nowStr, liveMaxAgeSecParam);
                } else {
                    writeLegacyPath(vehicleId, root, jedis, sigIdToValue,
                            sigKey, tsKey, metaKey, streamKey, nowStr);
                }
            }

        } catch (Exception e) {
            // No trailing throwable: its stack trace would print every chained cause message raw
            // (security-review-g10-12-cycle1 Warning). describeFailure sanitises each layer instead.
            LOG.error("🔴 Redis write FAILED for {}: {}", CampaignSchemeValidator.sanitize(vehicleId != null ? vehicleId : ""), describeFailure(e));
        }
    }

    /**
     * FWE path: use a Lua script (EVALSHA) to advance each signal's value and timestamp
     * only when the new sample time is strictly newer than the stored one.
     *
     * <p>Before comparing:
     * <ul>
     *   <li>A sample time later than {@code iotTs + 300 s} is clamped to {@code iotTs}
     *       (bad car clock ahead of IoT Core time).</li>
     *   <li>A sample time older than {@code iotTs − live.max.age.seconds} skips the live
     *       write (sample is outside the plausibility window).</li>
     * </ul>
     *
     * <p>Only advanced signals go to the sparkline stream (XADD) and the geo index
     * (GEOADD).
     *
     * <p>spec 2026-12-01-fwe-every-sample-stored D6 / T8.1
     */
    private static void writeFwePath(
            String vehicleId,
            JsonNode root,
            Jedis jedis,
            Map<String, String> sigIdToValue,
            JsonNode signalTimesJsonNode,
            Map<String, String> catalog,
            String sigKey, String tsKey, String metaKey, String streamKey,
            String nowStr, long liveMaxAgeSec) {

        long iotTs = root.has("timestamp") ? root.get("timestamp").asLong()
                                            : Long.parseLong(nowStr);

        // Build sigId → sampleTimeMs from signalTimes entries that map to catalog signals.
        Map<String, Long> sigIdToSampleTime = new HashMap<>();
        Iterator<Map.Entry<String, JsonNode>> stIt = signalTimesJsonNode.fields();
        while (stIt.hasNext()) {
            Map.Entry<String, JsonNode> e = stIt.next();
            String sigId = catalog.get(e.getKey());
            if (sigId != null && sigIdToValue.containsKey(sigId)) {
                try {
                    sigIdToSampleTime.put(sigId, e.getValue().asLong());
                } catch (Exception ignored) {}
            }
        }

        // Build Lua KEYS and ARGV.
        List<String> luaKeys = new ArrayList<>(2);
        luaKeys.add(sigKey);
        luaKeys.add(tsKey);

        List<String> luaArgs = new ArrayList<>(2 + sigIdToSampleTime.size() * 3);
        luaArgs.add(String.valueOf(iotTs));
        luaArgs.add(String.valueOf(liveMaxAgeSec));
        for (Map.Entry<String, Long> e : sigIdToSampleTime.entrySet()) {
            String val = sigIdToValue.get(e.getKey());
            if (val != null) {
                luaArgs.add(e.getKey());                      // signalId
                luaArgs.add(val);                             // signalValue
                luaArgs.add(String.valueOf(e.getValue()));    // sampleTimeMs
            }
        }

        // Execute Lua guard; returns set of signal IDs that advanced.
        Set<String> advanced = evalLuaGuard(jedis, luaKeys, luaArgs);

        // Pipeline: TTLs, meta, stream and geo for advanced signals only.
        Pipeline p = jedis.pipelined();
        p.expire(sigKey, LKS_TTL);
        p.expire(tsKey, LKS_TTL);

        // Meta (unchanged logic from legacy path)
        Map<String, String> meta = new HashMap<>();
        String source = root.has("source") ? root.get("source").asText() : "fleetwise";
        if (!"fleetwise".equals(source)) {
            meta.put("connectionStatus", "connected");
        }
        meta.put("lastSeenAt", nowStr);
        if (root.has("tripId") && !root.get("tripId").isNull())
            meta.put("tripId", root.get("tripId").asText());
        if (root.has("driverId") && !root.get("driverId").isNull())
            meta.put("driverId", root.get("driverId").asText());
        meta.put("source", source);
        p.hset(metaKey, meta);
        p.expire(metaKey, LKS_TTL);

        // Sparkline stream: advanced signals only.
        if (!advanced.isEmpty()) {
            Map<String, String> streamEntry = new HashMap<>();
            for (String advSigId : advanced) {
                String v = sigIdToValue.get(advSigId);
                if (v != null) streamEntry.put(advSigId, v);
            }
            if (!streamEntry.isEmpty()) {
                p.xadd(streamKey, XAddParams.xAddParams().maxLen(100).approximateTrimming(), streamEntry);
                p.expire(streamKey, REDIS_TTL);
            }
        }

        // Geo index: GEOADD only when both lat and lng advanced.
        // No fallback read — if neither coordinate advanced, the geo index is not updated.
        String latId = catalogLoader != null ? catalogLoader.getSignalId("lat") : null;
        String lngId = catalogLoader != null ? catalogLoader.getSignalId("lng") : null;
        if (latId != null && lngId != null
                && advanced.contains(latId) && advanced.contains(lngId)) {
            String lat = sigIdToValue.get(latId);
            String lng = sigIdToValue.get(lngId);
            if (lat != null && lng != null) {
                try {
                    p.geoadd("vehicle:locations",
                            Double.parseDouble(lng), Double.parseDouble(lat), vehicleId);
                } catch (NumberFormatException ignored) {}
            }
        }

        // ENGINE_STOP / ignition cleanup.
        // The two conditions are independent: ENGINE_STOP always removes the car (it is an
        // event flag on the JSON envelope, not a signal).  ignitionOn=false removes the car
        // only when the ignition signal itself advanced (D6: geo index takes only advanced
        // signals), so a stale upload whose ignitionOn=false sample is older than the stored
        // timestamp must NOT remove a car that is currently on.
        boolean ignitionOff = root.has("ignitionOn") && !root.get("ignitionOn").asBoolean();
        boolean engineStop  = root.has("engineEvent")
                && "ENGINE_STOP".equals(root.get("engineEvent").asText());
        if (ignitionOff) {
            String ignitionSigId = catalog.get("ignitionOn");
            if (ignitionSigId != null && advanced.contains(ignitionSigId)) {
                p.zrem("vehicle:locations", vehicleId);
            }
        }
        if (engineStop) {
            p.zrem("vehicle:locations", vehicleId);
        }

        p.sync();
    }

    /**
     * Execute the car-time guard Lua script via EVALSHA, falling back to EVAL+SCRIPT LOAD
     * if the SHA is not yet loaded in this Redis instance.
     *
     * @return set of signal IDs that advanced (were written)
     */
    // ── Redis-writer factory (F12.1 L-M2) ───────────────────────────────────

    /**
     * Factory for the Redis-writing map function used in {@link #execute}.
     * Returns a named, serialisable {@link RedisWriterFunction} that stores
     * {@code rHost}, {@code catTable}, and {@code liveMaxAgeSec} as instance
     * fields so the TaskManager sees the deployment-time values set by the
     * JobManager, not the static-field default (172800).
     *
     * <p>spec 2026-12-01-fwe-every-sample-stored T8.1 / F12.1 (L-M2 guard)
     */
    static org.apache.flink.api.common.functions.MapFunction<String, String> redisWriter(
            String rHost, String catTable, long liveMaxAgeSec) {
        return new RedisWriterFunction(rHost, catTable, liveMaxAgeSec);
    }

    /** Serialisable map function for the Redis live-state write in {@link #execute}. */
    static final class RedisWriterFunction
            implements org.apache.flink.api.common.functions.MapFunction<String, String>,
                       java.io.Serializable {
        private static final long serialVersionUID = 1L;
        private final String rHost;
        private final String catTable;
        private final long liveMaxAgeSec;

        RedisWriterFunction(String rHost, String catTable, long liveMaxAgeSec) {
            this.rHost        = rHost;
            this.catTable     = catTable;
            this.liveMaxAgeSec = liveMaxAgeSec;
        }

        @Override
        public String map(String json) {
            String vehicleId = extractJsonValue(json, "vehicleId");
            if (vehicleId != null && !rHost.isEmpty()) {
                writeVehicleState(vehicleId, json, rHost, catTable, liveMaxAgeSec);
            }
            return json;
        }
    }

    @SuppressWarnings("unchecked")
    private static Set<String> evalLuaGuard(Jedis jedis, List<String> keys, List<String> args) {
        if (luaScriptSha == null) {
            luaScriptSha = jedis.scriptLoad(LUA_SCRIPT);
        }
        Object result;
        try {
            result = jedis.evalsha(luaScriptSha, keys, args);
        } catch (Exception e) {
            String msg = e.getMessage();
            if (msg != null && msg.startsWith("NOSCRIPT")) {
                // Redis may evict scripts under memory pressure; reload and retry once.
                luaScriptSha = jedis.scriptLoad(LUA_SCRIPT);
                result = jedis.evalsha(luaScriptSha, keys, args);
            } else {
                throw new RuntimeException("car_time_guard evalsha failed", e);
            }
        }
        Set<String> advanced = new LinkedHashSet<>();
        if (result instanceof List) {
            for (Object o : (List<?>) result) {
                if (o instanceof String)   advanced.add((String) o);
                else if (o instanceof byte[]) advanced.add(new String((byte[]) o, StandardCharsets.UTF_8));
            }
        }
        return advanced;
    }

    /**
     * Legacy path (simulator, OEM): blind write — same behaviour as before T8.1.
     * Records without {@code signalTimes} take this path unchanged.
     */
    private static void writeLegacyPath(
            String vehicleId,
            JsonNode root,
            Jedis jedis,
            Map<String, String> sigIdToValue,
            String sigKey, String tsKey, String metaKey, String streamKey,
            String nowStr) {

        // Timestamps: all signals stamped with IoT arrival wall-clock time.
        Map<String, String> timestamps = new HashMap<>();
        for (String sigId : sigIdToValue.keySet()) timestamps.put(sigId, nowStr);

        Pipeline p = jedis.pipelined();

        // 1. Signals + timestamps — persist for 7 days (last known state)
        p.hset(sigKey, sigIdToValue);
        p.hset(tsKey, timestamps);
        p.expire(sigKey, LKS_TTL);
        p.expire(tsKey, LKS_TTL);

        // 2. Meta
        Map<String, String> meta = new HashMap<>();
        String source = root.has("source") ? root.get("source").asText() : "simulator";
        // FWE connection status is managed by CampaignSyncProcessor via checkins
        if (!"fleetwise".equals(source)) {
            meta.put("connectionStatus", "connected");
        }
        meta.put("lastSeenAt", nowStr);
        if (root.has("tripId") && !root.get("tripId").isNull())
            meta.put("tripId", root.get("tripId").asText());
        if (root.has("driverId") && !root.get("driverId").isNull())
            meta.put("driverId", root.get("driverId").asText());
        meta.put("source", root.has("source") ? root.get("source").asText() : "simulator");
        p.hset(metaKey, meta);
        p.expire(metaKey, LKS_TTL);

        // 3. Stream (sparkline history, trim to 100) — shorter TTL
        p.xadd(streamKey, XAddParams.xAddParams().maxLen(100).approximateTrimming(), sigIdToValue);
        p.expire(streamKey, REDIS_TTL);

        // 4. Geo index — FWE telemetry is sparse: most messages carry only
        // a few non-GPS signals, so reading lat/lng from the CURRENT message
        // alone left vehicle:locations empty (even though the signals hash
        // accumulates position, which is why the detail view's currentLocation
        // works). Fall back to the persisted last-known-state so the geo index
        // reflects the vehicle's current position on every message.
        String latId = catalogLoader != null ? catalogLoader.getSignalId("lat") : null;
        String lngId = catalogLoader != null ? catalogLoader.getSignalId("lng") : null;
        String lat = root.has("lat") ? root.get("lat").asText()
                : (latId != null ? sigIdToValue.get(latId) : null);
        String lng = root.has("lng") ? root.get("lng").asText()
                : (lngId != null ? sigIdToValue.get(lngId) : null);
        if ((lat == null && latId != null) || (lng == null && lngId != null)) {
            // Separate connection: do not interleave reads with the open pipeline.
            try (Jedis jr = jedisPool.getResource()) {
                if (lat == null && latId != null) lat = jr.hget(sigKey, latId);
                if (lng == null && lngId != null) lng = jr.hget(sigKey, lngId);
            } catch (Exception ignored) {}
        }
        if (lat != null && lng != null) {
            try {
                p.geoadd("vehicle:locations",
                        Double.parseDouble(lng), Double.parseDouble(lat), vehicleId);
            } catch (NumberFormatException ignored) {}
        }

        // 5. ENGINE_STOP cleanup — remove from geo index
        boolean ignitionOff = root.has("ignitionOn") && !root.get("ignitionOn").asBoolean();
        boolean engineStop  = root.has("engineEvent")
                && "ENGINE_STOP".equals(root.get("engineEvent").asText());
        if (ignitionOff || engineStop) {
            p.zrem("vehicle:locations", vehicleId);
        }

        p.sync();
    }

    static byte[] vehicleIdKey(String json) {
        String vehicleId = extractJsonValue(json, "vehicleId");
        return vehicleId != null ? vehicleId.getBytes(StandardCharsets.UTF_8) : null;
    }

    private static KafkaSink<String> createKafkaSink(String bootstrapServers, Properties kafkaProps, String topic) {
        return KafkaSink.<String>builder()
                .setBootstrapServers(bootstrapServers)
                .setRecordSerializer(KafkaRecordSerializationSchema.<String>builder()
                        .setTopic(topic)
                        .setValueSerializationSchema(new SimpleStringSchema())
                        .setKeySerializationSchema(EventDrivenTelemetryProcessor::vehicleIdKey)
                        .build())
                .setKafkaProducerConfig(kafkaProps)
                .build();
    }

    static String extractJsonValue(String json, String key) {
        try {
            JsonNode root = MAPPER.readTree(json);
            JsonNode node = root.get(key);
            if (node == null || node.isNull()) return null;
            return node.isTextual() ? node.asText() : node.toString();
        } catch (Exception e) {
            return null;
        }
    }

    /**
     * Look up fleetId for a vehicle. Redis cache (5 min TTL) → DynamoDB fallback.
     */
    static String lookupFleetId(String vehicleId, String redisHost, String enrollmentTable, String region) {
        String cacheKey = "vehicle:" + vehicleId + ":fleetId";
        try {
            if (jedisPool != null) {
                try (Jedis jedis = jedisPool.getResource()) {
                    String cached = jedis.get(cacheKey);
                    if (cached != null) return cached.isEmpty() ? null : cached;
                }
            }
        } catch (Exception e) {
            LOG.warn("Redis fleet cache miss for {}: {}", CampaignSchemeValidator.sanitize(vehicleId != null ? vehicleId : ""), CampaignSchemeValidator.sanitize(e.getMessage() != null ? e.getMessage() : ""));
        }

        // DynamoDB fallback — query vehicleId-index GSI
        try {
            if (ddbClient == null) {
                ddbClient = DynamoDbClient.builder().region(Region.of(region)).build();
            }
            QueryResponse resp = ddbClient.query(QueryRequest.builder()
                    .tableName(enrollmentTable)
                    .indexName("vehicleId-index")
                    .keyConditionExpression("vehicleId = :vid")
                    .expressionAttributeValues(Map.of(":vid", AttributeValue.builder().s(vehicleId).build()))
                    .limit(1)
                    .build());

            String fleetId = null;
            if (!resp.items().isEmpty()) {
                fleetId = resp.items().get(0).get("fleetId").s();
            }

            // Cache result in Redis (even null → empty string to avoid repeated DDB lookups)
            if (jedisPool != null) {
                try (Jedis jedis = jedisPool.getResource()) {
                    jedis.setex(cacheKey, 300, fleetId != null ? fleetId : "");
                }
            }
            return fleetId;
        } catch (Exception e) {
            LOG.error("Fleet enrollment lookup failed for {}: {}", CampaignSchemeValidator.sanitize(vehicleId != null ? vehicleId : ""), CampaignSchemeValidator.sanitize(e.getMessage() != null ? e.getMessage() : ""));
            return null;
        }
    }

    /**
     * One-line description of a failure and up to four causes, each as {@code SimpleName: message} with the message
     * passed through {@link CampaignSchemeValidator#sanitize}. Used instead of a trailing throwable on log lines whose
     * exceptions can carry car-supplied text (Redis/Lua errors echo keys and values; parse errors echo input).
     */
    static String describeFailure(Throwable t) {
        StringBuilder sb = new StringBuilder();
        int depth = 0;
        for (Throwable c = t; c != null && depth < 5; c = c.getCause(), depth++) {
            if (depth > 0) sb.append(" <- ");
            String msg = c.getMessage();
            sb.append(c.getClass().getSimpleName()).append(": ")
              .append(CampaignSchemeValidator.sanitize(msg != null ? msg : ""));
            if (c.getCause() == c) break;
        }
        return sb.toString();
    }
}
