package com.cms.telemetry;

import com.amazonaws.services.kinesisanalytics.runtime.KinesisAnalyticsRuntime;
import org.apache.flink.api.common.serialization.SimpleStringSchema;
import org.apache.flink.streaming.api.datastream.DataStream;
import org.apache.flink.streaming.api.environment.StreamExecutionEnvironment;
import org.apache.flink.streaming.api.environment.LocalStreamEnvironment;
import org.apache.flink.connector.kafka.source.KafkaSource;
import org.apache.flink.connector.kafka.source.enumerator.initializer.OffsetsInitializer;
import org.apache.flink.api.common.eventtime.WatermarkStrategy;
import org.apache.flink.api.java.utils.ParameterTool;
import org.apache.flink.api.common.functions.RichFlatMapFunction;
import org.apache.flink.configuration.Configuration;
import org.apache.flink.util.Collector;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;
import software.amazon.awssdk.regions.Region;
import com.cms.telemetry.sink.CloudWatchLogger;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import java.util.*;
import java.util.concurrent.ConcurrentHashMap;
import java.io.IOException;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

public class SafetyProcessor {

    private static final Logger LOG = LoggerFactory.getLogger(SafetyProcessor.class);
    private static final CloudWatchLogger CW = CloudWatchLogger.forProcessor("SafetyProcessor");

    public static void main(String[] args) throws Exception {
        CW.info("SafetyProcessor starting (catalog-driven)");
        CW.flush();

        StreamExecutionEnvironment env = StreamExecutionEnvironment.getExecutionEnvironment();
        ParameterTool params = loadApplicationParameters(args, env);

        String bootstrapServers = params.get("bootstrap.servers", "localhost:9092");
        String safetyTable = params.get("safety.table.name", "cms-prod-storage-safety-events");
        String eventCatalogTable = params.get("event.catalog.table", "cms-prod-event-catalog");
        String signalCatalogTable = params.get("signal.catalog.table", "cms-prod-signal-catalog");
        String regionStr = params.get("aws.region", "us-east-2");
        String tripsTable = params.get("trips.table.name", null);

        Properties kafkaProps = new Properties();
        kafkaProps.setProperty("security.protocol", "SASL_SSL");
        kafkaProps.setProperty("sasl.mechanism", "AWS_MSK_IAM");
        kafkaProps.setProperty("sasl.jaas.config", "software.amazon.msk.auth.iam.IAMLoginModule required;");
        kafkaProps.setProperty("sasl.client.callback.handler.class", "software.amazon.msk.auth.iam.IAMClientCallbackHandler");

        KafkaSource<String> source = KafkaSource.<String>builder()
                .setBootstrapServers(bootstrapServers)
                .setTopics("cms-telemetry-safety")
                .setGroupId("safety-processor-group")
                .setStartingOffsets(OffsetsInitializer.earliest())
                .setValueOnlyDeserializer(new SimpleStringSchema())
                .setProperties(KafkaConfig.withReconnect(kafkaProps))
                .build();

        DataStream<String> stream = env.fromSource(source, WatermarkStrategy.noWatermarks(), "Safety Source");
        stream.flatMap(new CatalogDrivenSafetyHandler(safetyTable, eventCatalogTable, signalCatalogTable, regionStr, tripsTable));

        env.execute(params.get("job.name", "SafetyProcessor"));
    }

    private static ParameterTool loadApplicationParameters(String[] args, StreamExecutionEnvironment env) throws IOException {
        if (env instanceof LocalStreamEnvironment) {
            return ParameterTool.fromArgs(args);
        }
        Map<String, Properties> applicationProperties = KinesisAnalyticsRuntime.getApplicationProperties();
        Properties flinkProperties = applicationProperties.get("consumer.config.0");
        Map<String, String> map = new HashMap<>();
        if (flinkProperties != null) {
            flinkProperties.forEach((k, v) -> map.put((String) k, (String) v));
        }
        return ParameterTool.fromMap(map);
    }

    // === Catalog-driven safety handler ===
    public static class CatalogDrivenSafetyHandler extends RichFlatMapFunction<String, String> {
        private final String safetyTable, eventCatalogTable, signalCatalogTable, regionStr, tripsTable;
        private transient DynamoDbClient ddb;
        private transient List<EventRule> rules;
        private transient Map<String, EventRule> schemeToRule;
        private transient long lastCatalogLoad;
        private transient long processedCount;
        private transient long eventsGenerated;
        private transient Map<String, Long> cooldowns; // key: vehicleId+eventId → last fire time
        private static final long CATALOG_REFRESH_MS = 300_000; // 5 min
        private static final long COOLDOWN_MS = 300_000; // 5 min between same event for same vehicle

        // Trip cache — mirrors FWTelemetryProcessor.TRIP_CACHE
        private static final Map<String, TripCacheEntry> TRIP_CACHE = new ConcurrentHashMap<>();
        private static final long TRIP_CACHE_TTL_MS = 60_000;

        // Last-fix cache — maps tripId → LastFixCacheEntry (lat/lng from trips table)
        private static final Map<String, LastFixCacheEntry> LAST_FIX_CACHE = new ConcurrentHashMap<>();

        private transient boolean safetyLocationFallbackEnabled = true;

        public CatalogDrivenSafetyHandler(String safetyTable, String eventCatalogTable, String signalCatalogTable, String regionStr) {
            this(safetyTable, eventCatalogTable, signalCatalogTable, regionStr, null);
        }

        public CatalogDrivenSafetyHandler(String safetyTable, String eventCatalogTable, String signalCatalogTable, String regionStr, String tripsTable) {
            this.safetyTable = safetyTable;
            this.eventCatalogTable = eventCatalogTable;
            this.signalCatalogTable = signalCatalogTable;
            this.regionStr = regionStr;
            this.tripsTable = tripsTable;
        }

        @Override
        public void open(Configuration parameters) {
            ddb = DynamoDbClient.builder().region(Region.of(regionStr)).build();
            schemeToRule = new HashMap<>();
            cooldowns = new HashMap<>();
            rules = loadCatalogs();
            lastCatalogLoad = System.currentTimeMillis();
            processedCount = 0;
            eventsGenerated = 0;
            safetyLocationFallbackEnabled = TripProcessor.loadConfig().safetyLocationFallbackEnabled;
            CW.info("Loaded %d safety rules from catalogs", rules.size());
            CW.flush();
        }

        @Override
        public void flatMap(String json, Collector<String> out) {
            processedCount++;
            // Refresh catalogs periodically
            if (System.currentTimeMillis() - lastCatalogLoad > CATALOG_REFRESH_MS) {
                schemeToRule = new HashMap<>();
                rules = loadCatalogs();
                lastCatalogLoad = System.currentTimeMillis();
                CW.info("Refreshed catalogs: %d rules", rules.size());
            }

            try {
                String vehicleId = extractValue(json, "vehicleId");

                // Canonical-event passthrough — BEFORE rule-based eval to prevent double-counting
                String cmsEventType = extractValue(json, "cms_event_type");
                if (cmsEventType != null && cmsEventType.startsWith("cms.")) {
                    String safetyEventId = "safety." + cmsEventType.substring("cms.".length());
                    EventRule rule = lookupRuleByCanonicalEventType(safetyEventId);
                    if (rule != null) {
                        if (!isCoolingDown(vehicleId, rule.eventId)) {
                            storeSafetyEvent(json, rule, vehicleId, "cloud-canonical", null);
                            eventsGenerated++;
                        }
                    } else {
                        CW.warn("Canonical safety event %s has no matching rule in catalog", cmsEventType);
                    }
                    return; // skip rule-based eval to prevent double-counting
                }

                // Edge detection: if record has campaignSyncId mapped in catalog, store as edge event
                String campaignSyncId = extractValue(json, "campaignSyncId");
                if (campaignSyncId != null) {
                    EventRule edgeRule = schemeToRule.get(campaignSyncId);
                    if (edgeRule != null && !isCoolingDown(vehicleId, edgeRule.eventId)) {
                        storeSafetyEvent(json, edgeRule, vehicleId, "edge", campaignSyncId);
                        eventsGenerated++;
                        return;
                    }
                }

                // Cloud detection: evaluate all rules
                double speed = parseDouble(json, "speed");
                for (EventRule rule : rules) {
                    if (evaluateRule(rule, json, speed) && !isCoolingDown(vehicleId, rule.eventId)) {
                        storeSafetyEvent(json, rule, vehicleId, "cloud", null);
                        eventsGenerated++;
                    }
                }

                if (processedCount % 100 == 0) {
                    CW.info("Processed %d records, generated %d safety events", processedCount, eventsGenerated);
                }
            } catch (Exception e) {
                CW.warn("Error processing: %s", e.getMessage());
            }
        }

        /** Looks up an EventRule by its event_id (e.g. "safety.harsh_acceleration"). Returns null if not found. */
        EventRule lookupRuleByCanonicalEventType(String eventId) {
            if (rules == null) return null;
            for (EventRule rule : rules) {
                if (eventId.equals(rule.eventId)) return rule;
            }
            return null;
        }

        private boolean isCoolingDown(String vehicleId, String eventId) {
            String key = vehicleId + "|" + eventId;
            Long last = cooldowns.get(key);
            long now = System.currentTimeMillis();
            if (last != null && (now - last) < COOLDOWN_MS) return true;
            cooldowns.put(key, now);
            return false;
        }

        private boolean evaluateRule(EventRule rule, String json, double speed) {
            // Try each json_field name until we find one present
            double value = 0;
            boolean found = false;
            for (String field : rule.jsonFields) {
                double v = parseDouble(json, field);
                if (v != 0 || json.contains("\"" + field + "\"")) {
                    value = v;
                    found = true;
                    break;
                }
            }
            if (!found) return false;

            // For composite conditions, check all sub-conditions
            if ("composite".equals(rule.conditionType) && rule.compositeConditions != null) {
                for (CompositeCondition cc : rule.compositeConditions) {
                    double cv = 0;
                    boolean cfound = false;
                    for (String f : cc.jsonFields) {
                        double v = parseDouble(json, f);
                        if (v != 0 || json.contains("\"" + f + "\"")) { cv = v; cfound = true; break; }
                    }
                    if (!cfound) return false;
                    if (!evalOp(cv, cc.operator, cc.value)) return false;
                }
                return true;
            }

            // Simple threshold
            return evalOp(value, rule.operator, rule.threshold);
        }

        /**
         * One catalog comparison. {@code abs>} is |value| > threshold (3D.4 U4c: a signed reading such as lateralG,
         * where a left- and a right-hand event are the same event). A JAR without it evaluates the operator as false,
         * so a rule using it is inert until this processor deploys. Unknown operators are false.
         */
        static boolean evalOp(double value, String op, double threshold) {
            if (op == null) return false;
            switch (op) {
                case "abs>": return Math.abs(value) > threshold;
                case ">": return value > threshold;
                case "<": return value < threshold;
                case ">=": return value >= threshold;
                case "<=": return value <= threshold;
                case "=": case "==": return Math.abs(value - threshold) < 0.001;
                default: return false;
            }
        }

        private void storeSafetyEvent(String json, EventRule rule, String vehicleId, String detection, String campaignSyncId) {
            try {
                String timestamp = extractValue(json, "timestamp");
                String eventId = rule.eventId + "-" + timestamp + "-" + vehicleId;

                Map<String, AttributeValue> item = new HashMap<>();
                item.put("eventId", AttributeValue.builder().s(eventId).build());
                item.put("vehicleId", AttributeValue.builder().s(vehicleId != null ? vehicleId : "unknown").build());
                item.put("timestamp", AttributeValue.builder().n(timestamp != null ? timestamp : "0").build());
                item.put("event_id", AttributeValue.builder().s(rule.eventId).build());
                item.put("eventType", AttributeValue.builder().s(rule.eventId.replace("safety.", "").replace("maintenance.", "")).build());
                item.put("category", AttributeValue.builder().s(rule.category).build());
                item.put("severity", AttributeValue.builder().s(rule.severity).build());
                item.put("description", AttributeValue.builder().s(rule.description).build());
                item.put("detection", AttributeValue.builder().s(detection).build());
                if (campaignSyncId != null) {
                    item.put("campaignSyncId", AttributeValue.builder().s(campaignSyncId).build());
                }

                String lat = extractValue(json, "lat");
                String lng = extractValue(json, "lng");
                String speed = extractValue(json, "speed");
                String driverId = extractValue(json, "driverId");
                String tripId = extractValue(json, "tripId");
                if (tripId == null) tripId = resolveActiveTrip(vehicleId);
                if (driverId == null) driverId = lookupTripDriverId(tripId);
                String vin = extractValue(json, "vin");

                // fleetId stamp (ADP spec 2026-10-04-cms-adp-convergence-stage2, Fix Group 7).
                // The fleet-wide /safety-events scoped read queries
                // fleetId-timestamp-index, which holds only stamped events. No vehicle
                // row, no fleetId on it, an empty value, or a failed read: no attribute
                // (a GSI key cannot be empty), logged SAFETY_FLEET_STAMP_SKIPPED. One
                // GetItem (strongly consistent) per safety event stored; see
                // lookupVehicleFleetId below.
                String fleetId = lookupVehicleFleetId(vehicleId);
                if (fleetId != null) {
                    item.put("fleetId", AttributeValue.builder().s(fleetId).build());
                }

                if (lat != null) item.put("lat", AttributeValue.builder().n(lat).build());
                if (lng != null) item.put("lng", AttributeValue.builder().n(lng).build());

                // Location fallback: when lat or lng is absent, stamp the active trip's last-known position
                if ((lat == null || lng == null) && safetyLocationFallbackEnabled
                        && tripId != null && tripsTable != null) {
                    double[] lastFix = getActiveTripLastFix(tripId, tripsTable);
                    if (lastFix != null) {
                        item.put("lat", AttributeValue.builder().n(String.valueOf(lastFix[0])).build());
                        item.put("lng", AttributeValue.builder().n(String.valueOf(lastFix[1])).build());
                        item.put("locationSource", AttributeValue.builder().s("trip-last-fix").build());
                    }
                }
                if (speed != null) item.put("speed", AttributeValue.builder().n(speed).build());
                if (driverId != null) item.put("driverId", AttributeValue.builder().s(driverId).build());
                if (tripId != null) item.put("tripId", AttributeValue.builder().s(tripId).build());
                if (vin != null) item.put("vin", AttributeValue.builder().s(vin).build());

                ddb.putItem(PutItemRequest.builder().tableName(safetyTable).item(item).build());
            } catch (Exception e) {
                CW.warn("Failed to store safety event %s: %s", rule.eventId, e.getMessage());
            }
        }

        // === Trip resolution ===
        // The vehicle's newest trips by startTime (vehicleId-startTime-index, newest
        // first), and the first ACTIVE one. This used to be a one-page Scan of the whole
        // trips table filtered on vehicleId: a single page holds a few hundred of the
        // table's ~780k rows, so it almost never held the vehicle's trip, and every FWE
        // safety event was written with no tripId and so no driver (issue
        // 2026-10-20-safety-rules-without-json-fields). FWTelemetryProcessor's own
        // resolveActiveTrip has the same one-page Scan.
        static final String TRIPS_BY_VEHICLE_INDEX = "vehicleId-startTime-index";
        static final int RECENT_TRIPS = 5;

        String resolveActiveTrip(String vehicleId) {
            if (vehicleId == null || tripsTable == null) return null;
            TripCacheEntry entry = TRIP_CACHE.get(vehicleId);
            if (entry != null && !entry.isExpired()) return entry.tripId;
            try {
                QueryResponse resp = ddb.query(QueryRequest.builder()
                        .tableName(tripsTable)
                        .indexName(TRIPS_BY_VEHICLE_INDEX)
                        .keyConditionExpression("vehicleId = :v")
                        .expressionAttributeValues(Map.of(
                                ":v", AttributeValue.builder().s(vehicleId).build()))
                        .expressionAttributeNames(Map.of("#s", "status"))
                        .projectionExpression("tripId, #s")
                        .scanIndexForward(false)
                        .limit(RECENT_TRIPS)
                        .build());
                String tripId = null;
                for (Map<String, AttributeValue> row : resp.items()) {
                    AttributeValue status = row.get("status");
                    AttributeValue id = row.get("tripId");
                    if (status != null && "ACTIVE".equals(status.s()) && id != null && id.s() != null) {
                        tripId = id.s();
                        break;
                    }
                }
                // A miss is not cached: the trip row is often written in the same second
                // as the trip's first frame, and a cached miss dropped the trip (and so
                // the driver) from every event in the trip's first minute (live run
                // 2026-10-20 11:54Z). This runs once per safety event, not per record.
                if (tripId != null) TRIP_CACHE.put(vehicleId, new TripCacheEntry(tripId));
                else TRIP_CACHE.remove(vehicleId);
                return tripId;
            } catch (Exception e) {
                CW.warn("Trip lookup failed for %s: %s", vehicleId, e.getMessage());
                return entry != null ? entry.tripId : null;
            }
        }

        private static class TripCacheEntry {
            final String tripId;
            final long createdAt;
            TripCacheEntry(String tripId) { this.tripId = tripId; this.createdAt = System.currentTimeMillis(); }
            boolean isExpired() { return System.currentTimeMillis() - createdAt > TRIP_CACHE_TTL_MS; }
        }

        // Vehicle-fleet cache for storeSafetyEvent's stamp lookup. Mirrors TRIP_CACHE
        // in TTL and in holding a null answer (so a repeated miss stays cheap). The
        // cache is static — a Flink task re-create keeps the stamps hot across
        // re-runs on the same TaskManager (ADP spec Fix Group 7).
        private static final Map<String, VehicleFleetCacheEntry> VEHICLE_FLEET_CACHE =
                new ConcurrentHashMap<>();
        private static final long VEHICLE_FLEET_CACHE_TTL_MS = 60_000;

        private static class VehicleFleetCacheEntry {
            final String fleetId; // null = row absent / fleetId absent / empty / failed
            final long createdAt;
            VehicleFleetCacheEntry(String fleetId) {
                this.fleetId = fleetId;
                this.createdAt = System.currentTimeMillis();
            }
            boolean isExpired() {
                return System.currentTimeMillis() - createdAt > VEHICLE_FLEET_CACHE_TTL_MS;
            }
        }

        /**
         * The vehicle row's non-empty fleetId, by one GetItem on the vehicles table
         * (strongly consistent, projection fleetId), or null when the row is missing,
         * carries no fleetId or an empty one, or the read fails.
         *
         * A GSI key attribute cannot be an empty string, so returning null is "no
         * attribute": storeSafetyEvent omits the key in that case, matching
         * TripProcessor's rule and the restamp script's ``no_vehicle_row`` /
         * ``remove`` plan kinds.
         *
         * One GetItem per cache miss (60 s TTL). Cache misses after a fleet move land
         * within the TTL; a shorter freshness window belongs to the restamp script,
         * not the hot path.
         */
        String lookupVehicleFleetId(String vehicleId) {
            if (vehicleId == null || vehicleId.isEmpty()) return null;
            VehicleFleetCacheEntry cached = VEHICLE_FLEET_CACHE.get(vehicleId);
            if (cached != null && !cached.isExpired()) return cached.fleetId;
            String vehiclesTable = deriveVehiclesTable();
            if (vehiclesTable == null) {
                CW.warn("SAFETY_FLEET_STAMP_UNCONFIGURED - cannot derive vehicles table from safety table %s",
                        safetyTable);
                return null;
            }
            try {
                GetItemResponse resp = ddb.getItem(GetItemRequest.builder()
                        .tableName(vehiclesTable)
                        .key(Map.of("vehicleId", AttributeValue.builder().s(vehicleId).build()))
                        .projectionExpression("fleetId")
                        .consistentRead(true)
                        .build());
                String fleetId = null;
                if (resp != null && resp.hasItem()) {
                    AttributeValue v = resp.item().get("fleetId");
                    if (v != null && v.s() != null && !v.s().isEmpty()) {
                        fleetId = v.s();
                    }
                }
                VEHICLE_FLEET_CACHE.put(vehicleId, new VehicleFleetCacheEntry(fleetId));
                return fleetId;
            } catch (Exception e) {
                CW.warn("SAFETY_FLEET_STAMP_SKIPPED - vehicleId: %s, error: %s",
                        vehicleId, e.getMessage());
                VEHICLE_FLEET_CACHE.put(vehicleId, new VehicleFleetCacheEntry(null));
                return null;
            }
        }

        // Trip → driver cache for storeSafetyEvent's driver stamp. Hits only: a miss
        // is retried, because the trip row can gain its driver after the first frame.
        // Bounded by clearing; a trip's driver never changes, so a clear only costs reads.
        private static final Map<String, String> TRIP_DRIVER_CACHE = new ConcurrentHashMap<>();
        private static final int TRIP_DRIVER_CACHE_MAX = 10_000;

        /**
         * The driver of the event's trip, for events whose telemetry carries no
         * driverId. FleetWise telemetry never does, so every event from an FWE vehicle
         * was written driverless and the Safety alerts screen ranked it under "Unknown"
         * (issues/2026-10-19-safety-alerts-unknown-top-driver). TripProcessor stamps the
         * trip with the vehicle's assigned driver. One GetItem per uncached trip;
         * any failure returns null and the event is written without a driver.
         */
        String lookupTripDriverId(String tripId) {
            if (tripId == null || tripId.isEmpty() || tripsTable == null) return null;
            String cached = TRIP_DRIVER_CACHE.get(tripId);
            if (cached != null) return cached;
            try {
                GetItemResponse resp = ddb.getItem(GetItemRequest.builder()
                        .tableName(tripsTable)
                        .key(Map.of("tripId", AttributeValue.builder().s(tripId).build()))
                        .projectionExpression("driverId")
                        .build());
                if (resp != null && resp.hasItem()) {
                    AttributeValue v = resp.item().get("driverId");
                    if (v != null && v.s() != null && !v.s().isEmpty()) {
                        if (TRIP_DRIVER_CACHE.size() >= TRIP_DRIVER_CACHE_MAX) TRIP_DRIVER_CACHE.clear();
                        TRIP_DRIVER_CACHE.put(tripId, v.s());
                        return v.s();
                    }
                }
                return null;
            } catch (Exception e) {
                CW.warn("SAFETY_DRIVER_STAMP_SKIPPED - tripId: %s, error: %s", tripId, e.getMessage());
                return null;
            }
        }

        /** For tests: drop the trip → driver cache. */
        static void _resetTripDriverCacheForTests() {
            TRIP_DRIVER_CACHE.clear();
        }

        /** Derive the vehicles table name from the safety-events table name. */
        private String deriveVehiclesTable() {
            if (safetyTable == null) return null;
            if (!safetyTable.endsWith("-safety-events")) return null;
            return safetyTable.substring(0, safetyTable.length() - "-safety-events".length())
                    + "-vehicles";
        }

        /** For tests: drop the per-JVM cache between runs. */
        static void _resetVehicleFleetCacheForTests() {
            VEHICLE_FLEET_CACHE.clear();
        }

        /**
         * Returns [lat, lng] from the trip row's lastFixLat/lastFixLng, or null if unavailable.
         * Results are cached with a 60s TTL (same as resolveActiveTrip).
         */
        private double[] getActiveTripLastFix(String tripId, String tripsTable) {
            LastFixCacheEntry cached = LAST_FIX_CACHE.get(tripId);
            if (cached != null && !cached.isExpired()) return cached.fix;
            try {
                QueryResponse resp = ddb.query(QueryRequest.builder()
                        .tableName(tripsTable)
                        .keyConditionExpression("tripId = :t")
                        .expressionAttributeValues(Map.of(":t", AttributeValue.builder().s(tripId).build()))
                        .projectionExpression("tripId, lastFixLat, lastFixLng")
                        .build());
                if (!resp.items().isEmpty()) {
                    Map<String, AttributeValue> row = resp.items().get(0);
                    AttributeValue fixLat = row.get("lastFixLat");
                    AttributeValue fixLng = row.get("lastFixLng");
                    if (fixLat != null && fixLng != null) {
                        double[] fix = new double[]{ Double.parseDouble(fixLat.n()), Double.parseDouble(fixLng.n()) };
                        LAST_FIX_CACHE.put(tripId, new LastFixCacheEntry(fix));
                        return fix;
                    }
                }
                LAST_FIX_CACHE.put(tripId, new LastFixCacheEntry(null));
                return null;
            } catch (Exception e) {
                CW.warn("getActiveTripLastFix failed for tripId=%s: %s", tripId, e.getMessage());
                return null;
            }
        }

        private static class LastFixCacheEntry {
            final double[] fix; // null = no position available
            final long createdAt;
            LastFixCacheEntry(double[] fix) { this.fix = fix; this.createdAt = System.currentTimeMillis(); }
            boolean isExpired() { return System.currentTimeMillis() - createdAt > TRIP_CACHE_TTL_MS; }
        }

        // === Catalog loading ===
        private List<EventRule> loadCatalogs() {
            List<EventRule> loaded = new ArrayList<>();
            try {
                // Load signal catalog for alternate field name resolution
                Map<String, List<String>> signalAlternates = new HashMap<>();
                ScanResponse sigResp = ddb.scan(ScanRequest.builder().tableName(signalCatalogTable).build());
                for (Map<String, AttributeValue> item : sigResp.items()) {
                    String jsonField = item.containsKey("json_field") ? item.get("json_field").s() : null;
                    if (jsonField != null && item.containsKey("alternate_json_fields") && item.get("alternate_json_fields").l() != null) {
                        List<String> alts = new ArrayList<>();
                        alts.add(jsonField);
                        for (AttributeValue av : item.get("alternate_json_fields").l()) {
                            if (av.s() != null) alts.add(av.s());
                        }
                        signalAlternates.put(jsonField, alts);
                    }
                }

                // Load event catalog
                ScanResponse evtResp = ddb.scan(ScanRequest.builder().tableName(eventCatalogTable)
                        .filterExpression("category = :safety")
                        .expressionAttributeValues(Map.of(":safety", AttributeValue.builder().s("safety").build()))
                        .build());

                for (Map<String, AttributeValue> item : evtResp.items()) {
                    EventRule rule = new EventRule();
                    rule.eventId = item.containsKey("event_id") ? item.get("event_id").s() : "";
                    rule.category = item.containsKey("category") ? item.get("category").s() : "safety";
                    rule.severity = item.containsKey("severity") ? item.get("severity").n() : "1";
                    rule.description = item.containsKey("description") ? item.get("description").s() : "";
                    rule.operator = item.containsKey("threshold_operator") ? item.get("threshold_operator").s() : ">";
                    rule.threshold = 0;
                    if (item.containsKey("threshold_value")) {
                        try { rule.threshold = Double.parseDouble(item.get("threshold_value").s()); }
                        catch (Exception ignored) {}
                    }
                    if (item.containsKey("threshold_value") && item.get("threshold_value").n() != null) {
                        try { rule.threshold = Double.parseDouble(item.get("threshold_value").n()); }
                        catch (Exception ignored) {}
                    }
                    rule.conditionType = item.containsKey("condition_type") ? item.get("condition_type").s() : "threshold";
                    rule.detection = item.containsKey("detection") ? item.get("detection").s() : "cloud";

                    // Build json_fields list from event catalog + signal catalog alternates
                    rule.jsonFields = new ArrayList<>();
                    if (item.containsKey("json_fields")) {
                        for (AttributeValue av : item.get("json_fields").l()) {
                            rule.jsonFields.add(av.s());
                        }
                    }
                    // Also add alternates from signal catalog
                    for (String jf : new ArrayList<>(rule.jsonFields)) {
                        List<String> alts = signalAlternates.get(jf);
                        if (alts != null) {
                            for (String alt : alts) {
                                if (!rule.jsonFields.contains(alt)) rule.jsonFields.add(alt);
                            }
                        }
                    }

                    // Parse composite conditions
                    if ("composite".equals(rule.conditionType) && item.containsKey("composite_condition")) {
                        rule.compositeConditions = new ArrayList<>();
                        AttributeValue cc = item.get("composite_condition");
                        if (cc.m() != null && cc.m().containsKey("conditions")) {
                            for (AttributeValue cond : cc.m().get("conditions").l()) {
                                Map<String, AttributeValue> cm = cond.m();
                                CompositeCondition c = new CompositeCondition();
                                c.operator = cm.containsKey("operator") ? cm.get("operator").s() : ">";
                                c.value = cm.containsKey("value") ? Double.parseDouble(cm.get("value").n()) : 0;
                                c.jsonFields = new ArrayList<>();
                                if (cm.containsKey("json_fields")) {
                                    for (AttributeValue jf : cm.get("json_fields").l()) {
                                        c.jsonFields.add(jf.s());
                                    }
                                }
                                rule.compositeConditions.add(c);
                            }
                        }
                    }

                    if (!rule.jsonFields.isEmpty() || rule.compositeConditions != null || "canonical".equals(rule.conditionType)) {
                        loaded.add(rule);
                    }

                    // Build scheme_name → rule mapping for edge detection
                    if (item.containsKey("scheme_name") && item.get("scheme_name").s() != null) {
                        schemeToRule.put(item.get("scheme_name").s(), rule);
                    }
                }
            } catch (Exception e) {
                CW.warn("Failed to load catalogs: %s - %s", e.getClass().getSimpleName(), e.getMessage());
                LOG.error("Catalog load stacktrace", e);
            }
            return loaded;
        }

        private double parseDouble(String json, String field) {
            try {
                Matcher m = Pattern.compile("\"" + field + "\"\\s*:\\s*([0-9eE.+-]+)").matcher(json);
                return m.find() ? Double.parseDouble(m.group(1)) : 0.0;
            } catch (Exception e) { return 0.0; }
        }

        private String extractValue(String json, String field) {
            try {
                Matcher m = Pattern.compile("\"" + field + "\"\\s*:\\s*\"?([^,}\"]+)\"?").matcher(json);
                return m.find() ? m.group(1).trim() : null;
            } catch (Exception e) { return null; }
        }
    }

    static class EventRule {
        String eventId, category, severity, description, operator, conditionType, detection;
        double threshold;
        List<String> jsonFields;
        List<CompositeCondition> compositeConditions;
    }

    static class CompositeCondition {
        String operator;
        double value;
        List<String> jsonFields;
    }
}
