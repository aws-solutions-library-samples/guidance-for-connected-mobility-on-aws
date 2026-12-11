package com.cms.telemetry;

import com.amazonaws.services.kinesisanalytics.runtime.KinesisAnalyticsRuntime;
import com.amazonaws.iot.autobahn.schemas.CollectionSchemesOuterClass.*;
import com.amazonaws.iot.autobahn.schemas.CommonTypes.*;
import com.amazonaws.iot.autobahn.schemas.DecoderManifestOuterClass.*;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.apache.flink.api.common.eventtime.WatermarkStrategy;
import org.apache.flink.api.common.serialization.SimpleStringSchema;
import org.apache.flink.api.java.utils.ParameterTool;
import org.apache.flink.connector.kafka.source.KafkaSource;
import org.apache.flink.connector.kafka.source.enumerator.initializer.OffsetsInitializer;
import org.apache.flink.streaming.api.datastream.DataStream;
import org.apache.flink.streaming.api.environment.LocalStreamEnvironment;
import org.apache.flink.streaming.api.environment.StreamExecutionEnvironment;
import org.apache.flink.streaming.api.functions.sink.SinkFunction;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import software.amazon.awssdk.core.SdkBytes;
import software.amazon.awssdk.regions.Region;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;
import software.amazon.awssdk.services.iotdataplane.IotDataPlaneClient;
import software.amazon.awssdk.services.iotdataplane.model.PublishRequest;
import software.amazon.awssdk.services.s3.S3Client;
import software.amazon.awssdk.services.s3.model.GetObjectRequest;

import redis.clients.jedis.Jedis;
import redis.clients.jedis.JedisPool;
import redis.clients.jedis.JedisPoolConfig;

import java.io.IOException;
import java.net.URI;
import java.util.*;
import java.util.function.LongSupplier;

/**
 * Campaign Sync Processor — on FWE vehicle checkin:
 * 1. Query DDB for all RUNNING campaigns assigned to this vehicle
 * 2. Generate CollectionSchemes protobuf dynamically from campaign records
 * 3. Publish decoder manifest + collection schemes to vehicle via MQTT
 */
public class CampaignSyncProcessor {

    private static final Logger LOG = LoggerFactory.getLogger(CampaignSyncProcessor.class);
    private static final ObjectMapper MAPPER = new ObjectMapper();

    // ── ManifestInfo ─────────────────────────────────────────────────────────

    /**
     * Parsed decoder manifest binary.  Built once per 30-s cache window from the
     * single {@code fwe-config/DecoderManifest.bin} S3 object.
     */
    static final class ManifestInfo {
        /** Raw binary bytes to publish to the vehicle. */
        final byte[] bytes;
        /**
         * The binary's {@code sync_id} field — the versioned ID sent to FWE
         * (e.g. {@code cms-fleet-v3@d709385d19c5}).  Every sent scheme names this.
         */
        final String syncId;
        /**
         * Base name before the last {@code @} (e.g. {@code cms-fleet-v3}).
         * Row {@code decoderManifestId} must equal this for the row to be sent.
         */
        final String baseName;
        /** All signal IDs decodable by this manifest (CAN + OBD + custom-decoding). */
        final Set<Integer> signalIds;
        /**
         * T5.1b: subset of {@link #signalIds} whose {@code primitive_type} is STRING.
         * Passed to {@link CampaignSchemeValidator#validate} so conditions that
         * reference a STRING signal are refused (CONDITION_SIGNAL_STRING).
         *
         * <p>Defaults to an empty set when the 4-arg constructor is used (backward
         * compatibility for existing tests that do not construct manifests with
         * STRING signals).
         */
        // T5.1b — MUTANT: if left empty, STRING signals in conditions are accepted (wrong)
        final Set<Integer> stringSignalIds;

        /** Backward-compat constructor: {@code stringSignalIds} defaults to empty. */
        ManifestInfo(byte[] bytes, String syncId, String baseName, Set<Integer> signalIds) {
            this(bytes, syncId, baseName, signalIds, Collections.emptySet());
        }

        ManifestInfo(byte[] bytes, String syncId, String baseName, Set<Integer> signalIds,
                     Set<Integer> stringSignalIds) {
            this.bytes          = bytes;
            this.syncId         = syncId;
            this.baseName       = baseName;
            this.signalIds      = signalIds;
            this.stringSignalIds = stringSignalIds;
        }
    }

    /**
     * Parses a decoder-manifest binary into a {@link ManifestInfo}.
     *
     * <p>Returns {@code null} — indicating the binary is unusable and the sync
     * must be skipped — when:
     * <ul>
     *   <li>the parsed {@code sync_id} is blank, or
     *   <li>the binary carries no CAN, OBD or custom-decoding signals.
     * </ul>
     * This matches the FWE engine's own rejection rules
     * ({@code DecoderManifestIngestion.cpp:250} and {@code :307}) and avoids
     * sending an empty {@code CollectionSchemes} to the car when FWE will
     * reject the manifest itself.
     *
     * @param bytes raw protobuf bytes from S3
     * @return parsed manifest, or {@code null} if the binary is unusable
     * @throws Exception if the bytes cannot be parsed as a {@link DecoderManifest}
     */
    static ManifestInfo parseManifest(byte[] bytes) throws Exception {
        DecoderManifest dm = DecoderManifest.parseFrom(bytes);
        String syncId = dm.getSyncId();
        if (syncId == null || syncId.isBlank()) {
            return null;
        }
        Set<Integer> signalIds = new HashSet<>();
        // T5.1b: collect IDs whose primitive_type is STRING for condition-expression refusal
        // MUTANT: if this set is left empty, STRING signals pass in conditions (wrong)
        Set<Integer> stringSignalIds = new HashSet<>();
        for (CANSignal s : dm.getCanSignalsList()) {
            signalIds.add((int) s.getSignalId());
            if (s.getPrimitiveType() == PrimitiveType.STRING)   // T5.1b
                stringSignalIds.add((int) s.getSignalId());
        }
        for (OBDPIDSignal s : dm.getObdPidSignalsList()) {
            signalIds.add((int) s.getSignalId());
            if (s.getPrimitiveType() == PrimitiveType.STRING)   // T5.1b
                stringSignalIds.add((int) s.getSignalId());
        }
        for (CustomDecodingSignal s : dm.getCustomDecodingSignalsList()) {
            signalIds.add((int) s.getSignalId());
            if (s.getPrimitiveType() == PrimitiveType.STRING)   // T5.1b
                stringSignalIds.add((int) s.getSignalId());
        }
        if (signalIds.isEmpty()) {
            return null;
        }
        String baseName = SyncIds.baseName(syncId);
        return new ManifestInfo(bytes, syncId, baseName,
                Collections.unmodifiableSet(signalIds),
                Collections.unmodifiableSet(stringSignalIds));  // T5.1b
    }

    // ── CarSyncPlan ───────────────────────────────────────────────────────────

    /**
     * Result of {@link CampaignSyncSink#planForCar}: one outcome per input row
     * plus the serialised {@link CollectionSchemes} of the rows that were sent.
     */
    static final class CarSyncPlan {
        /** One entry per input row, in the same order as the input list. */
        final List<RowOutcome> outcomes;
        /** Serialised {@link CollectionSchemes} containing only the sent rows. */
        final byte[] schemesBytes;
        /** Manifest sync ID used when building this plan (e.g. {@code "cms-fleet-v3@d709385d19c5"}). */
        final String manifestSyncId;

        CarSyncPlan(List<RowOutcome> outcomes, byte[] schemesBytes, String manifestSyncId) {
            this.outcomes     = Collections.unmodifiableList(outcomes);
            this.schemesBytes = schemesBytes;
            this.manifestSyncId = manifestSyncId;
        }

        /** Per-row result of the plan computation. */
        static final class RowOutcome {
            /** The original DynamoDB row. */
            final Map<String, AttributeValue> row;
            /** The built scheme, or {@code null} if the row was not sent. */
            final CollectionScheme scheme;
            /**
             * {@code SyncIds.schemeSyncId(name, scheme)} — non-null iff the row
             * was sent.
             */
            final String syncId;
            /**
             * Reason the row was not sent; {@code null} iff the row was sent.
             * One of: {@code "INVALID: <code>"}, {@code "MANIFEST_MISMATCH: ..."},
             * {@code "DUPLICATE: superseded by <campaignId>"}.
             */
            final String notSentReason;
            /**
             * Signal IDs in {@code signalsToCollect} that the manifest cannot
             * decode (warning, not refusal).  Empty if the row was not sent or
             * has no undecodable signals.
             */
            final List<Integer> undecodableSignals;
            /**
             * Signal IDs that appeared more than once in {@code signalsToCollect}
             * (warning, sent once).
             */
            final List<Integer> duplicateSignals;

            RowOutcome(Map<String, AttributeValue> row,
                       CollectionScheme scheme,
                       String syncId,
                       String notSentReason,
                       List<Integer> undecodableSignals,
                       List<Integer> duplicateSignals) {
                this.row               = row;
                this.scheme            = scheme;
                this.syncId            = syncId;
                this.notSentReason     = notSentReason;
                this.undecodableSignals = (undecodableSignals != null)
                        ? Collections.unmodifiableList(undecodableSignals)
                        : Collections.emptyList();
                this.duplicateSignals  = (duplicateSignals != null)
                        ? Collections.unmodifiableList(duplicateSignals)
                        : Collections.emptyList();
            }
        }
    }

    // ── main ─────────────────────────────────────────────────────────────────

    public static void main(String[] args) throws Exception {
        LOG.info("=== CAMPAIGN SYNC PROCESSOR STARTING ===");

        StreamExecutionEnvironment env = StreamExecutionEnvironment.getExecutionEnvironment();
        ParameterTool params = loadParams(args, env);
        buildJob(env, params);
        env.execute("Campaign Sync Processor");
    }

    /**
     * Adds main()'s whole job (Kafka check-in source and the sync sink) to {@code env}. Package-private so
     * CampaignSyncJobGraphTest can build the same graph and turn it into a JobGraph, which runs every check Flink runs
     * before the job starts: on 2026-12-05 a non-serializable field in the sink passed every unit test and failed
     * only at the staging start (issues/2026-12-05-campaign-sync-agent-features-not-serializable).
     */
    static void buildJob(StreamExecutionEnvironment env, ParameterTool params) {
        String bootstrapServers = params.get("bootstrap.servers", "localhost:9092");
        String groupId = params.get("group.id", "campaign-sync-processor");
        String inputTopic = params.get("input.topic", "fw-checkin");
        String campaignsTable = params.get("campaigns.table", "");
        String iotEndpoint = params.get("iot.endpoint", "");

        LOG.info("Config: bootstrap={}, group={}, topic={}, campaignsTable={}, iotEndpoint={}",
                bootstrapServers, groupId, inputTopic, campaignsTable, iotEndpoint);

        Properties kafkaProps = new Properties();
        kafkaProps.setProperty("bootstrap.servers", bootstrapServers);
        kafkaProps.setProperty("security.protocol", params.get("security.protocol", "SASL_SSL"));
        kafkaProps.setProperty("sasl.mechanism", params.get("sasl.mechanism", "AWS_MSK_IAM"));
        kafkaProps.setProperty("sasl.jaas.config",
                params.get("sasl.jaas.config", "software.amazon.msk.auth.iam.IAMLoginModule required;"));
        kafkaProps.setProperty("sasl.client.callback.handler.class",
                params.get("sasl.client.callback.handler.class",
                        "software.amazon.msk.auth.iam.IAMClientCallbackHandler"));

        KafkaSource<String> source = KafkaSource.<String>builder()
                .setBootstrapServers(bootstrapServers)
                .setTopics(inputTopic)
                .setGroupId(groupId)
                .setStartingOffsets(OffsetsInitializer.latest())
                .setValueOnlyDeserializer(new SimpleStringSchema())
                .setProperties(KafkaConfig.withReconnect(kafkaProps))
                .build();

        LOG.info("Kafka source built: topic={}, group={}, offsets=latest", inputTopic, groupId);

        DataStream<String> checkins = env.fromSource(
                source, WatermarkStrategy.noWatermarks(), "FWE Checkin Source");

        // T5.1b: build AgentFeatures from application properties so D12 feature gates fire
        AgentFeatures features = AgentFeatures.fromParams(params);
        // FG9.1 / review g4 c3 S-1: one tested factory builds the sink and applies the per-model config + start check.
        // main() runs env.execute after buildJob (2a's CampaignSyncJobGraphTest builds this same graph).
        CampaignSyncSink sink = CampaignSyncSink.newSink(params, features);
        checkins.addSink(sink).name("Campaign Sync IoT Publisher");
    }

    static class CampaignSyncSink implements SinkFunction<String> {
        private final String campaignsTable;
        private final String fweConfigBucket;
        private final String region;
        private final String iotEndpoint;
        private final String redisEndpoint;
        // ── T3.2b: LKS configuration (final; set in constructor) ─────────────────
        private final boolean lksEnabled;
        private final String lksTemplatesTable;
        private final String lksVehicleStateTable;
        /**
         * T5.1b: agent feature flags loaded from application properties at startup.
         * Passed to CampaignSchemeValidator.validate so D12 feature gates are enforced.
         *
         * <p>Defaults to ALL_OFF for the 5-arg backward-compat constructor used by
         * existing tests (all features were off on the first deployment).
         */
        // T5.1b — MUTANT: if always ALL_OFF, feature gates from params are ignored
        private final AgentFeatures features;
        private transient DynamoDbClient ddb;
        private transient IotDataPlaneClient iotData;
        private transient S3Client s3;
        private transient JedisPool jedisPool;
        /** Cache of the parsed decoder manifest binary (key: "binary"). */
        private transient Map<String, ManifestInfo> manifestInfoCache;
        private transient Set<String> manifestDelivered;
        private transient Map<String, String> vinToVehicleId;
        private transient Map<String, Long> lastCheckin;
        private transient long cacheTime;
        // Configurable staleness threshold (default 2 minutes)
        private static final long DISCONNECT_TIMEOUT_MS = Long.parseLong(
                System.getenv().getOrDefault("FWE_DISCONNECT_TIMEOUT_MS", "120000"));
        private transient long lastStaleCheck;
        // Global campaign cache — refreshed every 60s instead of per-checkin DDB queries
        private transient List<Map<String, AttributeValue>> allCampaignsCache;
        private transient long campaignsCacheTime;
        private static final long CAMPAIGNS_CACHE_TTL_MS = 60_000;
        /** Baseline decoder-manifest base name; a row with this value in decoderManifestId is cross-model (D5). */
        static final String BASELINE_MANIFEST_NAME = "cms-fleet-v3";
        // S5: configurable baseline; set from FWE_BASELINE_DECODER_MANIFEST by applyParams
        String baselineManifestName = BASELINE_MANIFEST_NAME;
        // Track which vehicles have been synced this session — skip redundant IoT publishes
        private transient Set<String> syncedVehicles;
        // ── T3.1a: status wiring ──────────────────────────────────────────────
        /** Where per-car sync status is written. */
        private transient SyncStatusSink syncStatusSink;
        /** Last plan published per VIN (kept to reconcile against what was actually sent). */
        private transient Map<String, CarSyncPlan> lastPublishedPlanByVin;
        /**
         * Per (campaignId:vin): the syncId for which we are currently counting check-ins.
         * Reset only when outcome.syncId changes (not on each 60-s re-publish).
         */
        private transient Map<String, String> syncIdFirstPublishedFor;
        /** Per (campaignId:vin): count of check-ins since the current syncId was first published. */
        private transient Map<String, Integer> checkinsSinceSyncId;
        /** Per (campaignId:vin): last reconciled car state (in-memory; seeded from row on first use). */
        private transient Map<String, CheckinReconciler.CarState> lastCarState;
        /** Per (campaignId:vin): epoch-ms of the last writeCarStatus call (for 5-min heartbeat). */
        private transient Map<String, Long> lastCarStatusWrite;
        /** Per campaignId: the most recently written row syncId (to avoid duplicate writeRowSyncId). */
        private transient Map<String, String> lastWrittenRowSyncId;
        /** Per vehicle: the last {@link PerCarManifestResolver.Resolution} used (for context in reconcileCheckin). */
        transient PerCarManifestResolver perCarManifestResolver;
        /** Per VIN: the last resolution returned by {@link #perCarManifestResolver}. */
        private transient Map<String, PerCarManifestResolver.Resolution> lastResolutionByVin;
        /** Config: model-manifest DynamoDB table (empty → stage-1 fallback; set by applyParams). */
        private String modelManifestTable = "";
        /** Config: decoder-manifest DynamoDB table (empty → not used; set by applyParams). */
        private String decoderManifestTable = "";
        /** Config: vehicle-campaign status DynamoDB table (empty → stage-1 fallback; set by applyParams). */
        private String vehicleCampaignStatusTable = "";
        /** Injected clock (defaults to System::currentTimeMillis; replaceable in tests). */
        private transient LongSupplier clock;

        // ── T3.2b: LKS in-memory state ───────────────────────────────────────────
        /** LKS DynamoDB store; created in ensureClients() only when lksEnabled. */
        private transient LksSyncStore lksStore;
        /**
         * Per-VIN in-memory SYNC record.  Absent = not yet seeded from DDB.
         * Null value = readSync returned null (no prior record).
         */
        private transient Map<String, StateTemplateSync.SyncRecord> lksSyncByVin;
        /** VINs for which readSync was already attempted (distinguishes null-record from not-loaded). */
        private transient Set<String> lksSyncReadDone;
        /** Per (vin:name): previous CarState for LKS status reconciliation. */
        private transient Map<String, CheckinReconciler.CarState> lksPrevStateByKey;
        /** Per (vin:name): check-ins since the current sync ID was first sent. */
        private transient Map<String, Integer> lksCheckinCountByKey;
        /** Per (vin:name): sync ID for which the check-in counter is running. */
        private transient Map<String, String> lksSyncIdForKey;
        /** Per VIN: epoch-ms of the last writeSync call (drives the 60-s lastCheckinAt heartbeat). */
        private transient Map<String, Long> lksLastSyncWriteAt;
        /** Per (vin:name): epoch-ms of the last writeStatus call (drives the 5-min heartbeat). */
        private transient Map<String, Long> lksLastStatusWriteAt;
        /** Per VIN: epoch-ms of the last decoder-manifest publish from the LKS block (A-W3 15 s rate-limiter). */
        private transient Map<String, Long> lksLastManifestPublishAt;
        /** Per (vin:name): set when the final NOT_SENT "not assigned to this car" write was done (A-W2). */
        private transient Set<String> lksNotSentWrittenByKey;
        /** Per VIN: count of decoder-manifest publishes from the LKS block (for A-S3 back-off). */
        private transient Map<String, Integer> lksManifestPublishCountByVin;

        /** Five-argument constructor: LKS disabled, {@code features} CMS_BASELINE; kept for stage-1 tests. */
        CampaignSyncSink(String campaignsTable, String fweConfigBucket, String region,
                          String iotEndpoint, String redisEndpoint) {
            this(campaignsTable, fweConfigBucket, region, iotEndpoint, redisEndpoint,
                 false, "", "", AgentFeatures.CMS_BASELINE);
        }

        /** Six-argument constructor (2a T5.1b): LKS disabled, {@code features} as given. */
        CampaignSyncSink(String campaignsTable, String fweConfigBucket, String region,
                          String iotEndpoint, String redisEndpoint, AgentFeatures features) {
            this(campaignsTable, fweConfigBucket, region, iotEndpoint, redisEndpoint,
                 false, "", "", features);
        }

        /** Eight-argument constructor (LKS T3.2b): {@code features} CMS_BASELINE. */
        CampaignSyncSink(String campaignsTable, String fweConfigBucket, String region,
                          String iotEndpoint, String redisEndpoint,
                          boolean lksEnabled, String lksTemplatesTable,
                          String lksVehicleStateTable) {
            this(campaignsTable, fweConfigBucket, region, iotEndpoint, redisEndpoint,
                 lksEnabled, lksTemplatesTable, lksVehicleStateTable, AgentFeatures.CMS_BASELINE);
        }

        /**
         * Full constructor used by {@code main()}: LKS enabled when {@code lksEnabled=true}
         * ({@code lks.sync.enabled}, {@code lks.templates.table}, {@code lks.vehicle.state.table}),
         * agent features from ParameterTool (2a T5.1b).
         */
        CampaignSyncSink(String campaignsTable, String fweConfigBucket, String region,
                          String iotEndpoint, String redisEndpoint,
                          boolean lksEnabled, String lksTemplatesTable,
                          String lksVehicleStateTable, AgentFeatures features) {
            this.campaignsTable       = campaignsTable;
            this.fweConfigBucket      = fweConfigBucket;
            this.region               = region;
            this.iotEndpoint          = iotEndpoint;
            this.redisEndpoint        = redisEndpoint;
            this.lksEnabled           = lksEnabled;
            this.lksTemplatesTable    = lksTemplatesTable;
            this.lksVehicleStateTable = lksVehicleStateTable;
            this.features             = features;
        }

        /**
         * FG9.1: reads all four per-model-manifest params from {@code p} and applies them to
         * {@code sink}, then validates the config once at start-up.
         *
         * <p>Throws {@link IllegalStateException} when MODEL_MANIFEST_TABLE is set but the
         * decoder table (DECODER_MANIFEST_TABLE or decoder.table fallback) or campaigns table
         * is empty, so a misconfigured job fails immediately at {@code main()} rather than
         * silently swallowing errors on every check-in inside {@code invoke()}.
         */
        /**
         * Builds the sink from the job's properties and applies {@link #applyParams}; {@code main()} calls only this,
         * so the config a deployed job runs with is the one the tests exercise (review g4 cycle 3 S-1).
         */
        static CampaignSyncSink newSink(org.apache.flink.api.java.utils.ParameterTool params, AgentFeatures features) {
            CampaignSyncSink sink = new CampaignSyncSink(
                    params.get("campaigns.table", ""),
                    params.get("fwe.config.bucket", ""),
                    params.get("aws.region", "us-east-2"),
                    params.get("iot.endpoint", ""),
                    params.get("REDIS_ENDPOINT", ""),
                    Boolean.parseBoolean(params.get("lks.sync.enabled", "false")),  // LKS T3.2b
                    params.get("lks.templates.table", ""),
                    params.get("lks.vehicle.state.table", ""),
                    features  // T5.1b
            );
            applyParams(sink, params);
            return sink;
        }

        /**
         * The manifest the LKS block plans and publishes with: the car's own (2c spec D2) when the per-car resolver
         * is wired, else the legacy single binary. A SKIP (broken published build) returns null, so LKS skips this
         * check-in like the campaign path. The resolver caches pointers and parsed builds, so this second resolve per
         * check-in reads nothing new (architect, merge of main with LKS, 2026-12-05).
         */
        ManifestInfo manifestForLks(String vehicleVin) {
            if (perCarManifestResolver != null) {
                PerCarManifestResolver.Resolution r = perCarManifestResolver.resolve(vehicleVin);
                return r.skip ? null : r.manifest;
            }
            return getManifestInfo();
        }

        static void applyParams(CampaignSyncSink sink, org.apache.flink.api.java.utils.ParameterTool p) {
            sink.modelManifestTable        = p.get("MODEL_MANIFEST_TABLE", "");
            // C3: decoder table with fallback to the stage-1 property key name
            sink.decoderManifestTable      = p.get("DECODER_MANIFEST_TABLE", p.get("decoder.table", ""));
            sink.vehicleCampaignStatusTable = p.get("VEHICLE_CAMPAIGN_STATUS_TABLE", "");
            // S5: configurable baseline manifest name
            sink.baselineManifestName      = p.get("FWE_BASELINE_DECODER_MANIFEST", BASELINE_MANIFEST_NAME);
            // Start-up guard: fail the job now rather than on every check-in
            if (!sink.modelManifestTable.isEmpty()) {
                String vehiclesTable = sink.campaignsTable.replace("-campaigns", "-storage-vehicles");
                if (sink.decoderManifestTable.isEmpty() || vehiclesTable.isEmpty()) {
                    throw new IllegalStateException(
                            "MODEL_MANIFEST_TABLE requires DECODER_MANIFEST_TABLE (or decoder.table) and campaigns table to be non-empty");
                }
            }
        }

        private void ensureClients() {
            if (ddb != null) return;
            Region r = Region.of(region);
            ddb = DynamoDbClient.builder().region(r).build();
            s3 = S3Client.builder().region(r).build();
            if (iotEndpoint != null && !iotEndpoint.isEmpty()) {
                iotData = IotDataPlaneClient.builder().region(r)
                        .endpointOverride(URI.create("https://" + iotEndpoint)).build();
            } else {
                iotData = IotDataPlaneClient.builder().region(r).build();
            }
            manifestInfoCache = new HashMap<>();
            manifestDelivered = new HashSet<>();
            vinToVehicleId = new HashMap<>();
            lastCheckin = new HashMap<>();
            cacheTime = System.currentTimeMillis();
            lastStaleCheck = System.currentTimeMillis();
            allCampaignsCache = new ArrayList<>();
            campaignsCacheTime = 0;
            syncedVehicles = new HashSet<>();
            // ── T3.1a / T4.2b: status sink wiring ────────────────────────────
            lastPublishedPlanByVin = new HashMap<>();
            syncIdFirstPublishedFor = new HashMap<>();
            checkinsSinceSyncId = new HashMap<>();
            lastCarState = new HashMap<>();
            lastCarStatusWrite = new HashMap<>();
            lastWrittenRowSyncId = new HashMap<>();
            clock = System::currentTimeMillis;
            lastResolutionByVin = new HashMap<>();
            // T4.2b: build per-car resolver when MODEL_MANIFEST_TABLE is configured
            if (!modelManifestTable.isEmpty()) {
                String vehiclesTable = campaignsTable.replace("-campaigns", "-storage-vehicles");
                VehicleModelLoader loader = new VehicleModelLoader(ddb, s3, vehiclesTable,
                        modelManifestTable, decoderManifestTable, fweConfigBucket);
                perCarManifestResolver = new PerCarManifestResolver(loader, baselineManifestName, clock);
            } else {
                LOG.info("MODEL_MANIFEST_TABLE not set; using legacy single-binary manifest path (stage 1)");
            }
            // T4.2b/T4.3a: compose sinks when VEHICLE_CAMPAIGN_STATUS_TABLE is configured
            if (!vehicleCampaignStatusTable.isEmpty()) {
                final DynamoSyncStatusSink dynamo =
                        new DynamoSyncStatusSink(ddb, campaignsTable, baselineManifestName);
                final VehicleCampaignStatusSink vcs = new VehicleCampaignStatusSink(ddb,
                        vehicleCampaignStatusTable,
                        campaignId -> allCampaignsCache.stream()
                                .anyMatch(row2 -> campaignId.equals(getStr(row2, "campaignId", null))),
                        clock, 30L * 24 * 3600);
                // W3: delegate to factory so the composition is testable without real AWS clients
                syncStatusSink = buildStatusSink(dynamo, vcs);
            } else {
                // S4: without a status table, all-row per-car status is written nowhere
                LOG.warn("VEHICLE_CAMPAIGN_STATUS_TABLE not set; all-row per-car status will not be written");
                syncStatusSink = new DynamoSyncStatusSink(ddb, campaignsTable, baselineManifestName);
            }
            if (redisEndpoint != null && !redisEndpoint.isEmpty()) {
                JedisPoolConfig poolConfig = new JedisPoolConfig();
                poolConfig.setMaxTotal(4);
                boolean useSsl = !redisEndpoint.startsWith("localhost") && !redisEndpoint.contains(".ng.");
                int port = useSsl ? 6380 : 6379;
                jedisPool = new JedisPool(poolConfig, redisEndpoint, port, 5000, useSsl);
                LOG.info("Redis pool initialized: {}", redisEndpoint);
            }
            // ── T3.2b: LKS in-memory state ──────────────────────────────────────
            if (lksEnabled && lksTemplatesTable != null && !lksTemplatesTable.isEmpty()) {
                lksStore = new LksSyncStore(ddb, lksTemplatesTable, lksVehicleStateTable);
                lksSyncByVin        = new HashMap<>();
                lksSyncReadDone     = new HashSet<>();
                lksPrevStateByKey   = new HashMap<>();
                lksCheckinCountByKey = new HashMap<>();
                lksSyncIdForKey     = new HashMap<>();
                lksLastSyncWriteAt       = new HashMap<>();
                lksLastStatusWriteAt     = new HashMap<>();
                lksLastManifestPublishAt = new HashMap<>();
                lksNotSentWrittenByKey   = new HashSet<>();
                lksManifestPublishCountByVin = new HashMap<>();
            }
        }

        /**
         * W3: package-private factory for the composite status sink.
         * Returns {@code campaignRowSink} directly when {@code perCarSink} is null.
         * When both are present, the composite routes:
         * <ul>
         *   <li>6-arg {@code writeCarStatus} → both sinks (all-row per-car status)</li>
         *   <li>7-arg {@code writeCarStatus} → both sinks (per-vehicle row with manifest ctx)</li>
         *   <li>{@code writeRowSyncId} (3- and 4-arg) → campaign-row sink only</li>
         * </ul>
         */
        static SyncStatusSink buildStatusSink(SyncStatusSink campaignRowSink, SyncStatusSink perCarSink) {
            if (perCarSink == null) return campaignRowSink;
            return new SyncStatusSink() {
                @Override
                public boolean writeCarStatus(Map<String, AttributeValue> row, String vin,
                        CheckinReconciler.CarState state, long lastCheckinAt,
                        List<Integer> undecodable, List<Integer> duplicates) {
                    boolean r1 = campaignRowSink.writeCarStatus(row, vin, state, lastCheckinAt, undecodable, duplicates);
                    boolean r2 = perCarSink.writeCarStatus(row, vin, state, lastCheckinAt, undecodable, duplicates);
                    // Both must succeed: for an `all` row r1 is only lastCheckinAt, so a failed status-table write
                    // (incl. a failed readExisting) must not count as written (review g4 cycle 2 S-2). Retries are
                    // idempotent.
                    return r1 && r2;
                }
                @Override
                public boolean writeCarStatus(Map<String, AttributeValue> row, String vin,
                        CheckinReconciler.CarState state, long lastCheckinAt,
                        List<Integer> undecodable, List<Integer> duplicates,
                        CarManifestContext ctx) {
                    boolean r1 = campaignRowSink.writeCarStatus(row, vin, state, lastCheckinAt, undecodable, duplicates, ctx);
                    boolean r2 = perCarSink.writeCarStatus(row, vin, state, lastCheckinAt, undecodable, duplicates, ctx);
                    return r1 && r2; // see the 6-arg overload (S-2)
                }
                @Override
                public boolean writeRowSyncId(Map<String, AttributeValue> row, String newSyncId, long now) {
                    return campaignRowSink.writeRowSyncId(row, newSyncId, now);
                }
                @Override
                public boolean writeRowSyncId(Map<String, AttributeValue> row, String manifestBase,
                        String newSyncId, long now) {
                    return campaignRowSink.writeRowSyncId(row, manifestBase, newSyncId, now);
                }
            };
        }

        @Override
        public void invoke(String checkinJson, Context context) {
            try {
                ensureClients();
                LOG.info(">>> Received message ({} bytes): {}", checkinJson.length(),
                        CampaignSchemeValidator.sanitize(
                                checkinJson.length() > 200 ? checkinJson.substring(0, 200) + "..." : checkinJson));

                String vin = null;
                long checkinTs = 0;
                Set<String> existingDocs = new HashSet<>();
                boolean documentsParsed = false;

                // Try JSON first (from IoT rule wrapper), fall back to raw protobuf
                try {
                    JsonNode wrapper = MAPPER.readTree(checkinJson);
                    vin = wrapper.path("thingName").asText("");
                    checkinTs = wrapper.path("ts").asLong(0);
                    if (vin.isEmpty() || "N/A".equals(vin)) {
                        vin = wrapper.path("topic").asText("");
                    }
                    if (wrapper.has("data")) {
                        try {
                            byte[] bytes = Base64.getDecoder().decode(wrapper.get("data").asText());
                            com.cms.telemetry.proto.CheckinProto.Checkin checkin =
                                    com.cms.telemetry.proto.CheckinProto.Checkin.parseFrom(bytes);
                            existingDocs.addAll(checkin.getDocumentSyncIdsList());
                            documentsParsed = true;
                        } catch (Exception e) {
                            LOG.debug("Could not parse checkin protobuf data: {}", e.getMessage());
                        }
                    }
                } catch (com.fasterxml.jackson.core.JsonParseException e) {
                    // Raw protobuf — parse directly
                    try {
                        byte[] raw = checkinJson.getBytes(java.nio.charset.StandardCharsets.ISO_8859_1);
                        com.cms.telemetry.proto.CheckinProto.Checkin checkin =
                                com.cms.telemetry.proto.CheckinProto.Checkin.parseFrom(raw);
                        existingDocs.addAll(checkin.getDocumentSyncIdsList());
                        documentsParsed = true;
                        LOG.info("Parsed raw protobuf checkin, docs: {}", existingDocs);
                    } catch (Exception pe) {
                        LOG.warn("Cannot parse checkin as JSON or protobuf: {}", pe.getMessage());
                    }
                    // No VIN in raw protobuf — skip
                    if (vin == null || vin.isEmpty()) {
                        LOG.debug("Skipping raw protobuf checkin (no VIN)");
                        return;
                    }
                }

                if (vin == null || vin.isEmpty() || "N/A".equals(vin)) {
                    LOG.debug("No VIN in checkin, skipping");
                    return;
                }

                // Skip stale checkins — no point publishing manifests to vehicles
                // that checked in long ago. 30s threshold keeps backlog drain fast.
                long ageMs = checkinTs > 0 ? System.currentTimeMillis() - checkinTs : 0;
                if (ageMs > 30_000) {
                    return;
                }

                LOG.info("Vehicle checkin: {}", vin);

                // Strip provisioning timestamp suffix from thing name to get VIN
                // Thing name format: {VIN}-{epochSeconds}, e.g. 1HGBH41JXMN000048-1773352030
                String vehicleVin = vin.replaceAll("-\\d{10,}$", "");

                // Use cached campaigns (refreshed every 60s) instead of per-checkin DDB query
                List<Map<String, AttributeValue>> campaigns = getCachedCampaignsForVehicle(vehicleVin);
                boolean campaignPathPublishedManifest = false;

                // Only publish manifests/schemes on first checkin per vehicle per session,
                // or when campaigns change. FWE agent persists them locally.
                boolean needsSync = !syncedVehicles.contains(vehicleVin);
                if (needsSync) {
                    if (campaigns.isEmpty()) {
                        byte[] empty = CollectionSchemes.newBuilder()
                                .setTimestampMsEpoch(System.currentTimeMillis()).build().toByteArray();
                        iotData.publish(PublishRequest.builder()
                                .topic("cms/fleetwise/vehicles/" + vehicleVin + "/collection_schemes")
                                .payload(SdkBytes.fromByteArray(empty)).build());
                        // Drop the stored plan so check-ins are not reconciled against stale rows.
                        forgetRowsLeavingPlan(vehicleVin, lastPublishedPlanByVin.remove(vehicleVin), null);
                        syncedVehicles.add(vehicleVin);
                    } else {
                        // T4.2b: use per-car manifest resolver if available; else legacy single-binary
                        boolean skipSync = false;
                        ManifestInfo manifestInfo;
                        PerCarManifestResolver.Resolution resolution = null;
                        if (perCarManifestResolver != null) {
                            resolution = perCarManifestResolver.resolve(vehicleVin);
                            if (resolution.skip) {
                                // resolver already logged the skip reason (DecoderManifestFetchFailed)
                                skipSync = true;
                                manifestInfo = null;
                            } else {
                                manifestInfo = resolution.manifest;
                                // S6: record resolution only after both publishes succeed (see below)
                            }
                        } else {
                            manifestInfo = getManifestInfo();
                        }
                        if (!skipSync) {
                            if (manifestInfo == null) {
                                LOG.error("DecoderManifestFetchFailed vehicle={} — skipping sync, will retry on next checkin", vehicleVin);
                                return;
                            }
                            iotData.publish(PublishRequest.builder()
                                    .topic("cms/fleetwise/vehicles/" + vehicleVin + "/decoder_manifests")
                                    .payload(SdkBytes.fromByteArray(manifestInfo.bytes)).build());
                            campaignPathPublishedManifest = true;  // A-S2 (LKS): LKS block skips its own publish
                            CarSyncPlan plan = planForCar(vehicleVin, campaigns, manifestInfo);
                            iotData.publish(PublishRequest.builder()
                                    .topic("cms/fleetwise/vehicles/" + vehicleVin + "/collection_schemes")
                                    .payload(SdkBytes.fromByteArray(plan.schemesBytes)).build());
                            // S6: both publishes succeeded — record resolution now
                            if (resolution != null) {
                                if (lastResolutionByVin == null) lastResolutionByVin = new HashMap<>();
                                lastResolutionByVin.put(vehicleVin, resolution);
                            }
                            int sentCount = (int) plan.outcomes.stream()
                                    .filter(o -> o.notSentReason == null).count();
                            int notSentCount = plan.outcomes.size() - sentCount;
                            LOG.info("Synced {} of {} campaigns to {} ({} not sent)",
                                    sentCount, campaigns.size(), vehicleVin, notSentCount);
                            // Store the published plan for status reconciliation (T3.1a)
                            forgetRowsLeavingPlan(vehicleVin, lastPublishedPlanByVin.put(vehicleVin, plan), plan);
                            syncedVehicles.add(vehicleVin);
                        }
                        // On skip: don't add to syncedVehicles; processor will retry next check-in
                    }
                }

                // ── T3.1a: reconcile per-car sync status ──────────────────────────────
                if (documentsParsed) {
                    CarSyncPlan publishedPlan = lastPublishedPlanByVin.get(vehicleVin);
                    if (publishedPlan != null) {
                        reconcileCheckin(vehicleVin, existingDocs, publishedPlan);
                    }
                }

                // ── T3.2b: LKS state-template sync ──────────────────────────────────
                if (lksEnabled && documentsParsed) {
                    try {
                        ManifestInfo mInfo = manifestForLks(vehicleVin);
                        if (mInfo != null) {
                            long now = clock.getAsLong();
                            List<StateTemplateSync.Desired> desired =
                                    lksStore.desiredFor(vehicleVin, now);

                            // Seed per-VIN SyncRecord from DDB on first use only.
                            if (!lksSyncReadDone.contains(vehicleVin)) {
                                lksSyncByVin.put(vehicleVin, lksStore.readSync(vehicleVin));
                                lksSyncReadDone.add(vehicleVin);
                            }
                            StateTemplateSync.SyncRecord previous = lksSyncByVin.get(vehicleVin);

                            // A-W1: use the 6-arg overload with the car's decodable signal IDs so
                            // templates with no decodable signal are added to notSent, not sent.
                            StateTemplateSync.Plan plan = StateTemplateSync.plan(
                                    desired, existingDocs, mInfo.syncId,
                                    mInfo.signalIds, previous, now);

                            // A-S3: reset publish count when the car acknowledges the manifest.
                            if (existingDocs.contains(mInfo.syncId)) {
                                lksManifestPublishCountByVin.remove(vehicleVin);
                            }
                            // A-W3: publish the manifest before the config when the car has
                            // kept templates but hasn't acknowledged the current manifest.
                            // A-S2: skip when the campaign path published it in this invoke.
                            // A-S3: after 3 unconfirmed publishes, back off to once per 5 min.
                            if (!plan.kept.isEmpty() && !existingDocs.contains(mInfo.syncId)
                                    && !campaignPathPublishedManifest) {
                                Long lastMp = lksLastManifestPublishAt.get(vehicleVin);
                                int publishCount =
                                        lksManifestPublishCountByVin.getOrDefault(vehicleVin, 0);
                                long cooldownMs = publishCount >= 3
                                        ? 300_000L : StateTemplateSync.MIN_SEND_INTERVAL_MS;
                                if (lastMp == null || (now - lastMp) >= cooldownMs) {
                                    iotData.publish(PublishRequest.builder()
                                            .topic("cms/fleetwise/vehicles/" + vehicleVin
                                                    + "/decoder_manifests")
                                            .payload(SdkBytes.fromByteArray(mInfo.bytes)).build());
                                    lksLastManifestPublishAt.put(vehicleVin, now);
                                    lksManifestPublishCountByVin.put(vehicleVin, publishCount + 1);
                                }
                            }

                            // Build status inputs: per-(vin,name) previous state and counters.
                            Map<String, CheckinReconciler.CarState> prevStateByName = new LinkedHashMap<>();
                            Map<String, Integer> checkinsByName = new LinkedHashMap<>();
                            for (StateTemplateSync.Desired d : plan.kept) {
                                String key = vehicleVin + ":" + d.name;
                                String sid = plan.syncIdByName.get(d.name);
                                boolean firstObservation = !lksSyncIdForKey.containsKey(key);
                                if (firstObservation) {
                                    // A-W1: read stored status to restore carSyncSince and seed
                                    // the check-in counter.  StatusReadResult carries the item's
                                    // own syncId so we compare it directly (stage 1's rule,
                                    // spec § D7 reconcileCheckin/:1202-1207), avoiding the sent-map
                                    // lookup that could pick the stale ID after an edit (P10, P11,
                                    // P14, P16).
                                    LksSyncStore.StatusReadResult seededResult =
                                            lksStore.readStatus(vehicleVin, d.name);
                                    if (seededResult != null) {
                                        lksPrevStateByKey.put(key, seededResult.state);
                                    }
                                    // Seed counter at 3 only when: (a) stored MISSING, and
                                    // (b) stored item's syncId equals the current one.
                                    // Any other combination leaves the counter at 0 → PENDING.
                                    int seedCount = 0;
                                    if (seededResult != null
                                            && seededResult.state.status
                                                    == CheckinReconciler.Status.MISSING
                                            && seededResult.syncId != null
                                            && seededResult.syncId.equals(sid)) {
                                        seedCount = 3;
                                    }
                                    lksSyncIdForKey.put(key, sid);
                                    lksCheckinCountByKey.put(key, seedCount);
                                } else if (!sid.equals(lksSyncIdForKey.get(key))) {
                                    // Reset counter when the sync ID changes.
                                    lksSyncIdForKey.put(key, sid);
                                    lksCheckinCountByKey.put(key, 0);
                                }
                                lksCheckinCountByKey.merge(key, 1, Integer::sum);
                                checkinsByName.put(d.name, lksCheckinCountByKey.get(key));
                                CheckinReconciler.CarState prev = lksPrevStateByKey.get(key);
                                if (prev != null) prevStateByName.put(d.name, prev);
                            }
                            for (String name : plan.notSent.keySet()) {
                                String key = vehicleVin + ":" + name;
                                CheckinReconciler.CarState prev = lksPrevStateByKey.get(key);
                                if (prev != null) prevStateByName.put(name, prev);
                            }

                            Map<String, StateTemplateStatus.Result> statusResults =
                                    StateTemplateStatus.derive(
                                            plan, existingDocs, mInfo.syncId, mInfo.signalIds,
                                            prevStateByName, checkinsByName, now);

                            // Decide whether to write SYNC.
                            boolean syncChanged;
                            if (previous == null) {
                                syncChanged = !plan.next.heldIds.isEmpty()
                                        || !plan.next.sent.isEmpty();
                            } else {
                                syncChanged = !plan.next.heldIds.equals(previous.heldIds)
                                        || !plan.next.sent.keySet().equals(
                                                previous.sent.keySet());
                            }
                            Long lastSyncWrite = lksLastSyncWriteAt.get(vehicleVin);
                            boolean syncHeartbeat = lastSyncWrite == null
                                    || (now - lastSyncWrite) >= 60_000L;
                            boolean shouldWriteSync =
                                    plan.message != null || syncChanged || syncHeartbeat;

                            // Write SYNC BEFORE publishing — ingest trusts only the stored sent map.
                            if (shouldWriteSync) {
                                lksStore.writeSync(vehicleVin, plan.next, now, now);
                                lksLastSyncWriteAt.put(vehicleVin, now);
                            }

                            // Publish the state-templates message, if any.
                            if (plan.message != null) {
                                iotData.publish(PublishRequest.builder()
                                        .topic("cms/fleetwise/vehicles/" + vehicleVin
                                                + "/last_known_states/config")
                                        .payload(SdkBytes.fromByteArray(plan.message))
                                        .build());
                            }

                            // Update in-memory SYNC record.
                            lksSyncByVin.put(vehicleVin, plan.next);

                            // Write status items on change, plus a 5-minute heartbeat.
                            // Build name → periodMs for kept templates (strategy shape).
                            Map<String, Long> keptPeriodMs = new LinkedHashMap<>();
                            for (StateTemplateSync.Desired d : plan.kept) {
                                keptPeriodMs.put(d.name, d.periodMs);
                            }
                            for (Map.Entry<String, StateTemplateStatus.Result> e :
                                    statusResults.entrySet()) {
                                String name = e.getKey();
                                StateTemplateStatus.Result result = e.getValue();
                                String key = vehicleVin + ":" + name;
                                Long lastStatusWrite = lksLastStatusWriteAt.get(key);
                                boolean shouldWriteStatus = result.changed
                                        || lastStatusWrite == null
                                        || (now - lastStatusWrite) >= 300_000L;
                                String syncId = plan.syncIdByName.containsKey(name)
                                        ? plan.syncIdByName.get(name) : "";
                                if (shouldWriteStatus) {
                                    // periodMs is null for not-sent names (strategy will be REMOVEd)
                                    lksStore.writeStatus(vehicleVin, name, syncId,
                                            keptPeriodMs.get(name),
                                            result, now, now);
                                    lksLastStatusWriteAt.put(key, now);
                                }
                                lksPrevStateByKey.put(key, result.state);
                            }

                            // A-W2: write a final NOT_SENT for template names that left the car's
                            // desired set (not in kept, not in notSent).  Write once per (VIN, name)
                            // while the name stays absent; reset the guard when it re-enters desired.
                            Set<String> currentlyDesiredNames = new HashSet<>();
                            for (StateTemplateSync.Desired d : plan.kept)
                                currentlyDesiredNames.add(d.name);
                            currentlyDesiredNames.addAll(plan.notSent.keySet());

                            for (StateTemplateSync.SentEntry se : plan.next.sent.values()) {
                                String absentName = se.template;
                                String absentKey  = vehicleVin + ":" + absentName;
                                if (currentlyDesiredNames.contains(absentName)) {
                                    // Re-entered desired set → allow a fresh NOT_SENT if it leaves again.
                                    lksNotSentWrittenByKey.remove(absentKey);
                                    continue;
                                }
                                if (lksNotSentWrittenByKey.contains(absentKey)) continue;
                                CheckinReconciler.CarState notSentState =
                                        new CheckinReconciler.CarState(
                                                CheckinReconciler.Status.NOT_SENT,
                                                null, 0L, "not assigned to this car");
                                StateTemplateStatus.Result notSentResult =
                                        new StateTemplateStatus.Result(
                                                notSentState, true, Collections.emptyList());
                                lksStore.writeStatus(vehicleVin, absentName, "",
                                        null, notSentResult, now, now);
                                lksNotSentWrittenByKey.add(absentKey);
                                // A-S1: update in-memory state so a quick re-entry derives from
                                // NOT_SENT (not stale HEALTHY) and the heartbeat doesn't fire at
                                // the 5-min point with the wrong previous state.
                                lksPrevStateByKey.put(absentKey, notSentState);
                                lksLastStatusWriteAt.put(absentKey, now);
                            }
                        }
                    } catch (Exception lksEx) {
                        LOG.warn("LKS sync failed for {}: {} — continuing",
                                vehicleVin, lksEx.getMessage());
                    }
                }

                // Update Redis — only on first checkin or every 60s heartbeat per vehicle
                long nowMs = System.currentTimeMillis();
                lastCheckin.put(vin, nowMs);
                Long lastRedisWrite = lastCheckin.get("redis:" + vin);
                boolean firstCheckin = lastRedisWrite == null;
                boolean heartbeatDue = lastRedisWrite != null && (nowMs - lastRedisWrite) > 60_000;

                String vehicleId = vinToVehicleId.get(vin);
                if (vehicleId == null) {
                    vehicleId = resolveVehicleId(vin);
                }
                if (vehicleId != null && jedisPool != null && (firstCheckin || heartbeatDue || needsSync)) {
                    try (Jedis jedis = jedisPool.getResource()) {
                        var pipe = jedis.pipelined();
                        String metaKey = "vehicle:" + vehicleId + ":meta";
                        pipe.hset(metaKey, "connectionStatus", "connected");
                        pipe.hset(metaKey, "lastConnectedAt", String.valueOf(nowMs));
                        if (needsSync) {
                            pipe.hset(metaKey, "lastSyncedAt", String.valueOf(nowMs));
                        }
                        pipe.sync();
                        lastCheckin.put("redis:" + vin, nowMs);
                    } catch (Exception re) {
                        LOG.warn("Redis update failed for {}: {}", vin, re.getMessage());
                    }
                }

                // Mark stale vehicles as disconnected
                checkStaleVehicles();

            } catch (Exception e) {
                LOG.error("Campaign sync failed for checkin: {}", e.getMessage(), e);
            }
        }

        // ── ManifestInfo loading ──────────────────────────────────────────────

        /**
         * Loads and parses the decoder manifest binary from S3.  The result is
         * cached for 30 seconds.  Returns {@code null} on error or when the binary
         * is unusable; callers must skip the sync for this checkin (the vehicle will
         * retry on the next checkin).
         */
        private ManifestInfo getManifestInfo() {
            long now = System.currentTimeMillis();
            if ((now - cacheTime) > 30_000) {
                manifestInfoCache.clear();
                cacheTime = now;
            }
            return manifestInfoCache.computeIfAbsent("binary", key -> {
                try {
                    byte[] bytes = s3.getObjectAsBytes(GetObjectRequest.builder()
                            .bucket(fweConfigBucket).key("fwe-config/DecoderManifest.bin").build())
                            .asByteArray();
                    ManifestInfo info = parseManifest(bytes);
                    if (info == null) {
                        LOG.error("DecoderManifest is unusable (blank sync_id or no signals) — skipping sync");
                    }
                    return info;
                } catch (Exception e) {
                    LOG.error("Failed to fetch decoder manifest from S3: {}", e.getMessage());
                    return null;
                }
            });
        }

        // ── planForCar ────────────────────────────────────────────────────────

        /**
         * Builds a sync plan for one vehicle from its RUNNING campaign rows.
         *
         * <p>For each row (D5 rules, in order):
         * <ol>
         *   <li>Name: validates the campaign name (must not contain '@').</li>
         *   <li>Pin: if {@code restrictToDecoderManifest} is present and does not match the
         *       car's manifest base name, the row is RESTRICTED.</li>
         *   <li>Legacy ID: if no pin, and {@code decoderManifestId} is present and is not the
         *       baseline, the row is LEGACY_MANIFEST_ID.</li>
         *   <li>Content: validates schema, signals, and collection-scheme content against the
         *       car's manifest; rows with no decodable signals are NOT_SENT
         *       (NO_DECODABLE_SIGNALS).</li>
         *   <li>Dedup: rows with the same campaign name are deduplicated
         *       (per-vehicle target beats {@code all}; lower {@code campaignId} wins among
         *       ties). Losers are DUPLICATE.</li>
         *   <li>Build: surviving rows produce a {@link CollectionScheme} keyed by the car's
         *       manifest sync ID.</li>
         * </ol>
         *
         * @param vin  the vehicle VIN (used for target-priority dedup)
         * @param rows RUNNING campaign rows for this vehicle (vehicle + all targets)
         * @param m    parsed decoder-manifest binary (per-car via resolver, or legacy global binary)
         * @return plan with one {@link CarSyncPlan.RowOutcome} per input row
         */
        CarSyncPlan planForCar(String vin,
                               List<Map<String, AttributeValue>> rows,
                               ManifestInfo m) {

            // ── Phase 1: validate each row individually ───────────────────────
            List<RowResult> results = new ArrayList<>(rows.size());
            for (Map<String, AttributeValue> row : rows) {
                String name = getStr(row, "campaignName", getStr(row, "campaignId", ""));

                // Name check (must not contain '@')
                String nameError = CampaignSchemeValidator.validateName(name);
                if (nameError != null) {
                    results.add(new RowResult(row, name,
                            "INVALID: " + nameError, null,
                            Collections.emptyList(), Collections.emptyList()));
                    continue;
                }

                // D5 rule 1: pin present and != car's manifest → RESTRICTED (supersedes legacy check)
                // A blank pin or legacy value counts as absent (architect, after T4.2b-1: "" is no manifest name).
                String pin = getStr(row, "restrictToDecoderManifest", null);
                if (pin != null && pin.isBlank()) pin = null;
                if (pin != null && !pin.equals(m.baseName)) {
                    results.add(new RowResult(row, name,
                            "RESTRICTED: restricted to " + pin + "; this car uses " + m.baseName,
                            null, Collections.emptyList(), Collections.emptyList()));
                    continue;
                }

                // D5 rule 2: no pin, legacy non-baseline decoderManifestId present → LEGACY_MANIFEST_ID
                String legacyId = getStr(row, "decoderManifestId", null);
                if (legacyId != null && legacyId.isBlank()) legacyId = null;
                if (pin == null && legacyId != null && !legacyId.equals(baselineManifestName)) {
                    results.add(new RowResult(row, name,
                            "LEGACY_MANIFEST_ID: " + CampaignSchemeValidator.sanitize(legacyId)
                                    + "; remove it, or set restrictToDecoderManifest",
                            null, Collections.emptyList(), Collections.emptyList()));
                    continue;
                }

                // D5 rule 3: content validation against the car's manifest (now includes NO_DECODABLE_SIGNALS)
                CampaignSchemeValidator.ValidationResult vr =
                        CampaignSchemeValidator.validate(row, m.signalIds, m.stringSignalIds, features);
                if (!vr.isOk()) {
                    results.add(new RowResult(row, name,
                            "INVALID: " + vr.errorCodes.get(0) + " (" + vr.errorMessages.get(0) + ")", null,
                            vr.undecodableSignals, vr.duplicateSignals));
                    continue;
                }

                // D5 rule 4: build with car's manifest syncId (m.syncId — set in buildSchemeForPlan)
                results.add(new RowResult(row, name, null, vr,
                        vr.undecodableSignals, vr.duplicateSignals));
            }

            // ── Phase 2: deduplicate valid rows by campaign name ──────────────
            // Map: campaignName → winning RowResult (mutable for DUPLICATE assignment)
            Map<String, RowResult> winners = new LinkedHashMap<>();
            List<RowResult> pendingLosers = new ArrayList<>();
            for (RowResult rr : results) {
                if (rr.notSentReason != null) continue; // already refused
                RowResult existing = winners.get(rr.campaignName);
                if (existing == null) {
                    winners.put(rr.campaignName, rr);
                } else {
                    // vehicle:{vin} target beats all; then lower campaignId wins
                    String t1 = getStr(existing.row, "targetArn", "");
                    String t2 = getStr(rr.row, "targetArn", "");
                    boolean t1IsVehicle = t1.equals("vehicle:" + vin);
                    boolean t2IsVehicle = t2.equals("vehicle:" + vin);

                    RowResult winner, loser;
                    if (t1IsVehicle == t2IsVehicle) {
                        // Same target type — lower campaignId wins
                        String id1 = getStr(existing.row, "campaignId", "");
                        String id2 = getStr(rr.row, "campaignId", "");
                        if (id1.compareTo(id2) <= 0) {
                            winner = existing;
                            loser  = rr;
                        } else {
                            winner = rr;
                            loser  = existing;
                        }
                    } else if (t1IsVehicle) {
                        winner = existing;
                        loser  = rr;
                    } else {
                        winner = rr;
                        loser  = existing;
                    }
                    winners.put(rr.campaignName, winner);
                    // Collect the loser; set its reason after all winners are final
                    // so that with ≥3 rows of one name each loser names the final winner.
                    pendingLosers.add(loser);
                }
            }
            // Set DUPLICATE reasons now that the winners map is final.
            for (RowResult loser : pendingLosers) {
                RowResult finalWinner = winners.get(loser.campaignName);
                loser.notSentReason = "DUPLICATE: superseded by "
                        + getStr(finalWinner.row, "campaignId", "");
            }

            // ── Phase 3: build schemes for winners ────────────────────────────
            CollectionSchemes.Builder schemesBuilder = CollectionSchemes.newBuilder()
                    .setTimestampMsEpoch(System.currentTimeMillis());

            List<CarSyncPlan.RowOutcome> outcomes = new ArrayList<>(results.size());
            for (RowResult rr : results) {
                if (rr.notSentReason != null) {
                    outcomes.add(new CarSyncPlan.RowOutcome(rr.row, null, null,
                            rr.notSentReason, rr.undecodableSignals, rr.duplicateSignals));
                    continue;
                }

                CollectionScheme scheme;
                try {
                    scheme = buildSchemeForPlan(rr.row, rr.vr, m);
                } catch (RuntimeException e) {
                    // One bad row must not stop the car's other campaigns (D5); it is reported, not sent.
                    LOG.warn("Scheme build failed for campaign {} on {}: {}",
                            CampaignSchemeValidator.sanitize(rr.campaignName), CampaignSchemeValidator.sanitize(vin),
                            CampaignSchemeValidator.sanitize(String.valueOf(e.getMessage())));
                    scheme = null;
                }
                if (scheme == null) {
                    outcomes.add(new CarSyncPlan.RowOutcome(rr.row, null, null,
                            "INVALID: build_failed",
                            rr.undecodableSignals, rr.duplicateSignals));
                    continue;
                }
                String syncId = SyncIds.schemeSyncId(rr.campaignName, scheme);
                CollectionScheme finalScheme = scheme.toBuilder()
                        .setCampaignSyncId(syncId).build();
                schemesBuilder.addCollectionSchemes(finalScheme);
                outcomes.add(new CarSyncPlan.RowOutcome(rr.row, finalScheme, syncId, null,
                        rr.undecodableSignals, rr.duplicateSignals));
            }

            return new CarSyncPlan(outcomes, schemesBuilder.build().toByteArray(), m.syncId);
        }

        // ── Scheme builder ────────────────────────────────────────────────────

        /**
         * Builds a {@link CollectionScheme} from a validated row WITHOUT setting
         * {@code campaign_sync_id} (that is set by the caller after hashing).
         *
         * <p>T5.1a additions (spec D4, D11):
         * <ul>
         *   <li>Per-signal options from {@link CampaignSchemeValidator.ValidationResult#signalOptionsMap}:
         *       {@code sample_buffer_size}, {@code minimum_sample_period_ms}, {@code data_partition_id}.
         *   <li>Window function periods from the condition AST and upload condition ASTs:
         *       {@code fixed_window_period_ms} on the signal's {@link SignalInformation}.
         *   <li>Scheme-level options from {@link CampaignSchemeValidator.ValidationResult#schemeOptions}:
         *       {@code after_duration_ms} (CONDITION_BASED only), {@code persist_all_collected_data},
         *       {@code compress_collected_data}, {@code priority}.
         *   <li>Store-and-forward: one {@link PartitionConfiguration} per validated partition;
         *       {@code campaign_arn} set only on S&amp;F schemes.
         *   <li>Condition-only signals from upload conditions added after collection-condition-only
         *       signals, in ascending ID order, with {@code condition_only_signal=true} and
         *       {@code data_partition_id=0} (first partition, never stored).
         * </ul>
         * For stage-1 rows (no new options), all new fields are at their proto3 defaults and the
         * serialised bytes are identical to stage-1 output, preserving scheme sync IDs.
         */
        private CollectionScheme buildSchemeForPlan(Map<String, AttributeValue> row,
                CampaignSchemeValidator.ValidationResult vr, ManifestInfo m) {
            String campaignName = getStr(row, "campaignName", getStr(row, "campaignId", ""));
            CollectionScheme.Builder sb = CollectionScheme.newBuilder()
                    .setDecoderManifestSyncId(m.syncId)
                    .setStartTimeMsEpoch(0)
                    .setExpiryTimeMsEpoch(Long.MAX_VALUE);

            Map<String, AttributeValue> cs = row.containsKey("collectionScheme")
                    ? row.get("collectionScheme").m() : Collections.emptyMap();
            String type = cs.containsKey("type") && cs.get("type").s() != null
                    ? cs.get("type").s() : "TIME_BASED";

            if ("TIME_BASED".equals(type)) {
                // periodMs stored as N; cast to int via Long.parseLong for exact uint32
                int periodMs = (int) CampaignSchemeValidator.toLongSaturating(cs.get("periodMs").n());
                sb.setTimeBasedCollectionScheme(
                        TimeBasedCollectionScheme.newBuilder()
                                .setTimeBasedCollectionSchemePeriodMs(periodMs).build());

            } else if ("CONDITION_BASED".equals(type)) {
                // minimumIntervalMs as uint32 exactly (validated 0..4294967295; the int carries the same bits).
                // Absent -> 1000 ms, the default the API's validator fills in and the builder always used.
                AttributeValue miAv = cs.get("minimumIntervalMs");
                int minimumIntervalMs = 1000;
                if (miAv != null && miAv.n() != null) {
                    minimumIntervalMs = (int) CampaignSchemeValidator.toLongSaturating(miAv.n());
                }

                AttributeValue tmAv = cs.get("triggerMode");
                String tm = (tmAv != null && tmAv.s() != null) ? tmAv.s() : "RISING_EDGE";
                ConditionBasedCollectionScheme.ConditionTriggerMode triggerMode =
                        "RISING_EDGE".equals(tm)
                                ? ConditionBasedCollectionScheme.ConditionTriggerMode.TRIGGER_ONLY_ON_RISING_EDGE
                                : ConditionBasedCollectionScheme.ConditionTriggerMode.TRIGGER_ALWAYS;

                ConditionBasedCollectionScheme.Builder cond = ConditionBasedCollectionScheme.newBuilder()
                        .setConditionMinimumIntervalMs(minimumIntervalMs)
                        .setConditionTriggerMode(triggerMode);

                if (vr.conditionAst != null) {
                    // T4.1: build from ConditionAst (balanced AND/OR, arithmetic, functions)
                    cond.setConditionTree(ConditionTreeBuilder.build(vr.conditionAst));
                }

                sb.setConditionBasedCollectionScheme(cond.build());

                // D4: after_duration_ms (CONDITION_BASED only; TIME_BASED rejected by validator)
                if (vr.schemeOptions.postTriggerCollectionDurationMs > 0) {
                    sb.setAfterDurationMs((int) vr.schemeOptions.postTriggerCollectionDurationMs);
                }
            }

            // D4 scheme-level options (persist / compress / priority)
            if (vr.schemeOptions.persistAllCollectedData) {
                sb.setPersistAllCollectedData(true);
            }
            if (vr.schemeOptions.compressCollectedData) {
                sb.setCompressCollectedData(true);
            }
            if (vr.schemeOptions.priority > 0) {
                sb.setPriority(vr.schemeOptions.priority);
            }

            // ── Build window-period map (D4): signal → fixed_window_period_ms ─────────
            // Source 1: collection condition AST
            Map<Integer, Integer> windowPeriodMap = new HashMap<>();
            if (vr.conditionAst != null) {
                for (Map.Entry<Integer, Set<Integer>> e : vr.conditionAst.windowPeriods().entrySet()) {
                    windowPeriodMap.put(e.getKey(), e.getValue().iterator().next());
                }
            }
            // Source 2: upload condition ASTs (can't conflict — validator refuses same-signal multi-period)
            for (CampaignSchemeValidator.ValidatedPartition part : vr.partitions) {
                if (part.uploadConditionAst != null && !part.uploadConditionAst.isError()) {
                    for (Map.Entry<Integer, Set<Integer>> e :
                            part.uploadConditionAst.windowPeriods().entrySet()) {
                        windowPeriodMap.putIfAbsent(e.getKey(), e.getValue().iterator().next());
                    }
                }
            }
            // W4: Source 3: fetch condition ASTs (validator refuses same-signal period conflicts)
            // MUTANT-CHECK-W4-windows: without this, fetch condition signals get fixed_window_period_ms=0 ✓
            if (row.containsKey("signalsToFetch")) {
                for (AttributeValue fetchVal : row.get("signalsToFetch").l()) {
                    Map<String, AttributeValue> em = fetchVal.m();
                    AttributeValue cbAv = em != null ? em.get("conditionBased") : null;
                    if (cbAv != null && cbAv.hasM()) {
                        String condExpr = cbAv.m().containsKey("conditionExpression")
                                ? cbAv.m().get("conditionExpression").s() : null;
                        if (condExpr != null) {
                            ConditionAst fetchAst = ConditionParser.parse(
                                    condExpr, m.signalIds, m.stringSignalIds);
                            if (!fetchAst.isError()) {
                                for (Map.Entry<Integer, Set<Integer>> e :
                                        fetchAst.windowPeriods().entrySet()) {
                                    windowPeriodMap.putIfAbsent(
                                            e.getKey(), e.getValue().iterator().next());
                                }
                            }
                        }
                    }
                }
            }

            // ── Signals: collected ────────────────────────────────────────────────────
            for (int sigId : vr.normalizedSignals) {
                CampaignSchemeValidator.SignalOption opt = vr.signalOptionsMap.get(sigId);
                SignalInformation.Builder si = SignalInformation.newBuilder()
                        .setSignalId(sigId)
                        .setSampleBufferSize(opt != null ? opt.maxSampleCount : 1)
                        .setMinimumSamplePeriodMs(opt != null ? (int) opt.minimumSamplingIntervalMs : 0)
                        .setFixedWindowPeriodMs(windowPeriodMap.getOrDefault(sigId, 0));
                // data_partition_id: only set when non-zero (proto3 omits default-0 field, preserving stage-1 bytes)
                if (opt != null && opt.dataPartitionIndex > 0) {
                    si.setDataPartitionId(opt.dataPartitionIndex);
                }
                sb.addSignalInformation(si.build());
            }

            // ── Signals: condition-only (D3, D11) ─────────────────────────────────────
            // ONE ascending list: union of collection-condition-only, upload-condition-only,
            // and fetch-condition-only signals. D3/FD.2: one merged ascending list.
            // MUTANT-CHECK-JM-two-lists: must be ONE merged list, not two separate sorted blocks.
            Set<Integer> alreadyAdded = new HashSet<>(vr.normalizedSignals);
            {
                TreeSet<Integer> allCondOnly = new TreeSet<>();
                if (vr.conditionAst != null) {
                    for (int sigId : vr.conditionAst.signalIds()) {
                        if (!alreadyAdded.contains(sigId)) allCondOnly.add(sigId);
                    }
                }
                for (CampaignSchemeValidator.ValidatedPartition part : vr.partitions) {
                    if (part.uploadConditionAst != null && !part.uploadConditionAst.isError()) {
                        for (int sigId : part.uploadConditionAst.signalIds()) {
                            if (!alreadyAdded.contains(sigId)) allCondOnly.add(sigId);
                        }
                    }
                }
                // W4: fetch condition signals merged into the ONE ascending list (spec FD.2)
                // MUTANT-CHECK-W4-merge: without this, fetch condition signals appear out-of-order ✓
                if (row.containsKey("signalsToFetch")) {
                    for (AttributeValue fetchVal2 : row.get("signalsToFetch").l()) {
                        Map<String, AttributeValue> em2 = fetchVal2.m();
                        AttributeValue cbAv2 = em2 != null ? em2.get("conditionBased") : null;
                        if (cbAv2 != null && cbAv2.hasM()) {
                            String condExpr2 = cbAv2.m().containsKey("conditionExpression")
                                    ? cbAv2.m().get("conditionExpression").s() : null;
                            if (condExpr2 != null) {
                                ConditionAst fetchAst2 = ConditionParser.parse(
                                        condExpr2, m.signalIds, m.stringSignalIds);
                                if (!fetchAst2.isError()) {
                                    for (int sigId : fetchAst2.signalIds()) {
                                        if (!alreadyAdded.contains(sigId)) allCondOnly.add(sigId);
                                    }
                                }
                            }
                        }
                    }
                }
                for (int sigId : allCondOnly) {
                    sb.addSignalInformation(SignalInformation.newBuilder()
                            .setSignalId(sigId)
                            .setSampleBufferSize(1)
                            .setMinimumSamplePeriodMs(0)
                            .setFixedWindowPeriodMs(windowPeriodMap.getOrDefault(sigId, 0))
                            .setConditionOnlySignal(true).build());
                    alreadyAdded.add(sigId);
                }
            }

            // Fetch entries (validated by CampaignSchemeValidator). A failure here throws, so the whole row is
            // reported as not sent instead of going out with an entry silently dropped (D5).
            if (row.containsKey("signalsToFetch")) {
                for (AttributeValue fetchVal : row.get("signalsToFetch").l()) {
                    FetchInformation fi = buildFetchInformation(fetchVal.m(), m);
                    if (fi == null) {
                        throw new IllegalStateException("signalsToFetch entry could not be built for " + campaignName);
                    }
                    sb.addSignalFetchInformation(fi);
                }
            }

            // ── MUST #3: includeActiveDtcs from ValidationResult ─────────────────────
            if (vr.includeActiveDtcs) {
                sb.setIncludeActiveDtcs(true);
            }

            // ── D11 store-and-forward configuration ──────────────────────────────────
            if (!vr.partitions.isEmpty()) {
                StoreAndForwardConfiguration.Builder safb = StoreAndForwardConfiguration.newBuilder();
                for (CampaignSchemeValidator.ValidatedPartition part : vr.partitions) {
                    PartitionConfiguration.Builder pcb = PartitionConfiguration.newBuilder();
                    // StorageOptions: bytes (uint64) and TTL seconds (uint32 bit-cast)
                    pcb.setStorageOptions(StorageOptions.newBuilder()
                            .setMaximumSizeInBytes(part.maximumSizeBytes)
                            .setStorageLocation(part.storageLocation)
                            .setMinimumTimeToLiveInSeconds((int) part.minimumTimeLiveSeconds)
                            .build());
                    // UploadOptions: upload condition tree must be present — validator refuses absent;
                    // if null/error reaches here, throw so the row becomes INVALID: build_failed (FD.2).
                    // MUTANT-CHECK-JM-store-only: must NOT silently build a store-only partition.
                    if (part.uploadConditionAst == null || part.uploadConditionAst.isError()) {
                        throw new IllegalStateException(
                                "partition '" + part.id + "' has no valid upload condition AST");
                    }
                    pcb.setUploadOptions(UploadOptions.newBuilder()
                            .setConditionTree(ConditionTreeBuilder.build(part.uploadConditionAst))
                            .build());
                    safb.addPartitionConfiguration(pcb.build());
                }
                sb.setStoreAndForwardConfiguration(safb.build());
                // MUTANT-CHECK: campaign_arn only on S&F schemes (F23)
                sb.setCampaignArn("cms:campaign/" + campaignName);
            }

            return sb.build();
        }

        /**
         * Builds a {@link ConditionNode} tree from a {@link CampaignSchemeValidator.ParsedCondition}.
         */
        private static ConditionNode conditionNodeFromParsed(
                CampaignSchemeValidator.ParsedCondition pc) {
            ConditionNode.NodeOperator.Operator protoOp;
            switch (pc.op) {
                case ">":  protoOp = ConditionNode.NodeOperator.Operator.COMPARE_BIGGER;        break;
                case "<":  protoOp = ConditionNode.NodeOperator.Operator.COMPARE_SMALLER;       break;
                case ">=": protoOp = ConditionNode.NodeOperator.Operator.COMPARE_BIGGER_EQUAL;  break;
                case "<=": protoOp = ConditionNode.NodeOperator.Operator.COMPARE_SMALLER_EQUAL; break;
                case "==": protoOp = ConditionNode.NodeOperator.Operator.COMPARE_EQUAL;         break;
                case "!=": protoOp = ConditionNode.NodeOperator.Operator.COMPARE_NOT_EQUAL;     break;
                default:   protoOp = ConditionNode.NodeOperator.Operator.COMPARE_BIGGER;        break;
            }
            return ConditionNode.newBuilder()
                    .setNodeOperator(ConditionNode.NodeOperator.newBuilder()
                            .setOperator(protoOp)
                            .setLeftChild(ConditionNode.newBuilder().setNodeSignalId(pc.signalId))
                            .setRightChild(ConditionNode.newBuilder().setNodeDoubleValue(pc.value)))
                    .build();
        }

        // ── FetchInformation builder (stage-4 extended) ─────────────────────

        /**
         * Build a single FetchInformation proto message from a DDB map.
         * Supports both time-based (executionFrequencyMs) and condition-based
         * (conditionBased) triggers (spec 2026-12-02-fwe-edge-interfaces D4, D5).
         *
         * <p>Golden: for entries WITHOUT conditionBased the output is byte-identical
         * to the base commit 4fa517c2d (time-based path is unchanged).
         *
         * <p>C1/S2: condition is now parsed with the actual manifest's signal sets;
         * a parse failure throws so the row is reported as not-sent.
         */
        private FetchInformation buildFetchInformation(Map<String, AttributeValue> m,
                ManifestInfo manifest) {
            if (!m.containsKey("signalId") || !m.containsKey("functionName")
                    || !m.containsKey("params")) {
                LOG.warn("signalsToFetch entry missing required fields (signalId, functionName, params)");
                return null;
            }
            int signalId = (int) CampaignSchemeValidator.toLongSaturating(m.get("signalId").n());
            String functionName = m.get("functionName").s();

            long maxExecutionCount = 0L;
            if (m.containsKey("maxExecutionCount")) {
                maxExecutionCount = CampaignSchemeValidator.toLongSaturating(m.get("maxExecutionCount").n());
            }

            ConditionNode.NodeFunction.CustomFunction.Builder cfb =
                    ConditionNode.NodeFunction.CustomFunction.newBuilder()
                            .setFunctionName(functionName);
            for (AttributeValue p : m.get("params").l()) {
                ConditionNode leaf;
                if (p.n() != null) {
                    leaf = ConditionNode.newBuilder()
                            .setNodeDoubleValue(Double.parseDouble(p.n())).build();
                } else if (p.s() != null) {
                    leaf = ConditionNode.newBuilder().setNodeStringValue(p.s()).build();
                } else if (p.bool() != null) {
                    leaf = ConditionNode.newBuilder().setNodeBooleanValue(p.bool()).build();
                } else {
                    throw new IllegalStateException("unsupported param type in signalsToFetch for signal " + signalId);
                }
                cfb.addParams(leaf);
            }

            ConditionNode actionNode = ConditionNode.newBuilder()
                    .setNodeFunction(ConditionNode.NodeFunction.newBuilder()
                            .setCustomFunction(cfb.build()).build())
                    .build();

            FetchInformation.Builder fib = FetchInformation.newBuilder()
                    .setSignalId(signalId)
                    .setConditionLanguageVersion(0)
                    .addActions(actionNode);

            if (m.containsKey("conditionBased")) {
                // Condition-based fetch trigger (spec D5, MUST #2)
                // MUTANT-CHECK: conditionBased built as time-based was caught by testContentCasesS4 (s4-fetch-condition-ok)
                Map<String, AttributeValue> cb = m.get("conditionBased").m();
                String condExpr = cb.containsKey("conditionExpression")
                        ? cb.get("conditionExpression").s() : null;
                AttributeValue tmAv = cb.get("triggerMode");
                String trigMode = (tmAv != null && tmAv.s() != null) ? tmAv.s() : "RISING_EDGE";
                // MUTANT-CHECK-TRIGGERMODE: inverting trigger mode changes the proto output → golden test fails
                ConditionBasedFetchConfig.ConditionTriggerMode protoTrigger =
                        "ALWAYS".equals(trigMode)
                                ? ConditionBasedFetchConfig.ConditionTriggerMode.TRIGGER_ALWAYS
                                : ConditionBasedFetchConfig.ConditionTriggerMode.TRIGGER_ONLY_ON_RISING_EDGE;

                ConditionBasedFetchConfig.Builder cbfb = ConditionBasedFetchConfig.newBuilder()
                        .setConditionTriggerMode(protoTrigger);

                if (condExpr != null) {
                    // C1: parse with real manifest signal sets (not empty sets).
                    // S2: a parse failure throws so the row is reported as not-sent.
                    // MUTANT-CHECK-C1: parsing with wrong/empty sets builds the wrong tree ✓
                    ConditionAst ast = ConditionParser.parse(
                            condExpr, manifest.signalIds, manifest.stringSignalIds);
                    if (ast.isError()) {
                        throw new IllegalStateException(
                                "signalsToFetch conditionBased.conditionExpression failed to parse: "
                                + ast.errorCode() + ": " + condExpr);
                    }
                    cbfb.setConditionTree(ConditionTreeBuilder.build(ast));
                }
                fib.setConditionBased(cbfb.build());
            } else {
                // Time-based fetch trigger (unchanged from base commit 4fa517c2d — golden)
                long executionFrequencyMs = 30_000L;
                if (m.containsKey("executionFrequencyMs")) {
                    executionFrequencyMs = CampaignSchemeValidator.toLongSaturating(m.get("executionFrequencyMs").n());
                }
                TimeBasedFetchConfig tbf = TimeBasedFetchConfig.newBuilder()
                        .setExecutionFrequencyMs(executionFrequencyMs)
                        .setMaxExecutionCount(maxExecutionCount)
                        .setResetMaxExecutionCountIntervalMs(0L)
                        .build();
                fib.setTimeBased(tbf);
            }

            return fib.build();
        }

        // ── Campaign cache helpers ─────────────────────────────────────────────

        private List<Map<String, AttributeValue>> findCampaignsForVehicle(String vin) {
            List<Map<String, AttributeValue>> result = new ArrayList<>();
            try {
                result.addAll(queryCampaignsByTarget("vehicle:" + vin));
            } catch (Exception e) {
                LOG.warn("Error querying vehicle campaigns for {}: {}", vin, e.getMessage());
            }
            try {
                result.addAll(queryCampaignsByTarget("all"));
            } catch (Exception e) {
                LOG.warn("Error querying broadcast campaigns: {}", e.getMessage());
            }
            return result;
        }

        private List<Map<String, AttributeValue>> queryCampaignsByTarget(String targetArn) {
            QueryResponse resp = ddb.query(QueryRequest.builder()
                    .tableName(campaignsTable)
                    .indexName("targetArn-index")
                    .keyConditionExpression("targetArn = :target")
                    .filterExpression("#s = :active")
                    .expressionAttributeNames(Map.of("#s", "status"))
                    .expressionAttributeValues(Map.of(
                            ":target", AttributeValue.builder().s(targetArn).build(),
                            ":active", AttributeValue.builder().s("RUNNING").build()
                    )).build());
            return resp.items();
        }

        /** Cached campaign lookup — one DDB scan every 60s instead of per-checkin queries */
        private List<Map<String, AttributeValue>> getCachedCampaignsForVehicle(String vin) {
            long now = System.currentTimeMillis();
            if (allCampaignsCache.isEmpty() || (now - campaignsCacheTime) > CAMPAIGNS_CACHE_TTL_MS) {
                refreshCampaignsCache();
                campaignsCacheTime = now;
                syncedVehicles.clear();
            }
            List<Map<String, AttributeValue>> result = new ArrayList<>();
            for (Map<String, AttributeValue> c : allCampaignsCache) {
                String target = c.containsKey("targetArn") ? c.get("targetArn").s() : "";
                if ("all".equals(target) || ("vehicle:" + vin).equals(target)) {
                    result.add(c);
                }
            }
            return result;
        }

        private void refreshCampaignsCache() {
            try {
                List<Map<String, AttributeValue>> items = new ArrayList<>();
                Map<String, AttributeValue> exclusiveStartKey = null;
                int pages = 0;
                do {
                    software.amazon.awssdk.services.dynamodb.model.ScanRequest.Builder reqBuilder =
                            software.amazon.awssdk.services.dynamodb.model.ScanRequest.builder()
                                    .tableName(campaignsTable)
                                    .filterExpression("#s = :active")
                                    .expressionAttributeNames(Map.of("#s", "status"))
                                    .expressionAttributeValues(Map.of(
                                            ":active", AttributeValue.builder().s("RUNNING").build()));
                    if (exclusiveStartKey != null && !exclusiveStartKey.isEmpty()) {
                        reqBuilder.exclusiveStartKey(exclusiveStartKey);
                    }
                    ScanResponse resp = ddb.scan(reqBuilder.build());
                    items.addAll(resp.items());
                    exclusiveStartKey = resp.hasLastEvaluatedKey() ? resp.lastEvaluatedKey() : null;
                    pages++;
                } while (exclusiveStartKey != null && !exclusiveStartKey.isEmpty());
                allCampaignsCache = items;
                LOG.info("Refreshed campaigns cache: {} active campaigns across {} scan page(s)",
                        allCampaignsCache.size(), pages);
            } catch (Exception e) {
                LOG.error("Failed to refresh campaigns cache: {}", e.toString(), e);
            }
        }

        private void checkStaleVehicles() {
            long nowMs = System.currentTimeMillis();
            if (nowMs - lastStaleCheck < 30_000) return;
            lastStaleCheck = nowMs;
            if (jedisPool == null) return;
            Iterator<Map.Entry<String, Long>> it = lastCheckin.entrySet().iterator();
            while (it.hasNext()) {
                Map.Entry<String, Long> entry = it.next();
                if (nowMs - entry.getValue() > DISCONNECT_TIMEOUT_MS) {
                    String v = entry.getKey();
                    String vehicleId = vinToVehicleId.get(v);
                    if (vehicleId != null) {
                        try (Jedis jedis = jedisPool.getResource()) {
                            jedis.hset("vehicle:" + vehicleId + ":meta", "connectionStatus", "disconnected");
                            LOG.info("Marked {} ({}) as disconnected in Redis — no checkin for {}ms",
                                    v, vehicleId, DISCONNECT_TIMEOUT_MS);
                        } catch (Exception e) {
                            LOG.warn("Failed to mark {} disconnected in Redis: {}", v, e.getMessage());
                        }
                    }
                    it.remove();
                }
            }
        }

        // ── T3.1a: status reconciliation helpers ─────────────────────────────

        /**
         * Reconciles every outcome in {@code plan} against the latest check-in documents.
         * Called only when the check-in's document list parsed successfully.
         */
        private void reconcileCheckin(String vin, Set<String> docs, CarSyncPlan plan) {
            // Per-car manifest context for the 7-arg writeCarStatus (T4.2b)
            PerCarManifestResolver.Resolution resolution =
                    (lastResolutionByVin != null) ? lastResolutionByVin.get(vin) : null;
            String ctxModelName = (resolution != null) ? resolution.modelManifestName : null;
            String ctxManifestSyncId = (resolution != null && resolution.manifest != null)
                    ? resolution.manifest.syncId : plan.manifestSyncId;
            String ctxFallback = (resolution != null) ? resolution.fallbackReason : null;
            // Base name for per-manifest row sync ID cache (T4.2b decisions 16:00Z)
            String manifestBase = SyncIds.baseName(plan.manifestSyncId);
            long now = clock.getAsLong();
            for (CarSyncPlan.RowOutcome outcome : plan.outcomes) {
                String campaignId = outcome.row.get("campaignId").s();
                String campaignName = getStr(outcome.row, "campaignName", campaignId);
                String key = campaignId + ":" + vin;

                // ── Early seed: only on a first observation, one read per row ───
                // FG8.4b: seed once so both D7 and previous-state use the same read result;
                // if readStatusItem throws, log WARN and skip the row for this check-in
                // BEFORE any counter/state map is changed. A row already in memory (counter
                // and state) is not read again: an `all` row seed is a status-table GetItem.
                boolean needSeed = lastCarState.get(key) == null
                        || (syncIdFirstPublishedFor.get(key) == null && outcome.syncId != null);
                CheckinReconciler.CarState earlySeed = null;
                if (needSeed) {
                    try {
                        earlySeed = seedFromRow(outcome.row, vin);
                    } catch (Exception seedEx) {
                        LOG.warn("seedFromRow failed campaignId={} vin={}: {}; skipping row for this check-in",
                                CampaignSchemeValidator.sanitize(campaignId),
                                CampaignSchemeValidator.sanitize(vin),
                                CampaignSchemeValidator.sanitize(seedEx.getMessage()));
                        continue;
                    }
                }

                // ── Counter: reset only when outcome.syncId changes ──────────
                // The 60-s re-publish keeps the same outcome.syncId → counter keeps growing.
                String countedFor = syncIdFirstPublishedFor.get(key);
                if (!Objects.equals(countedFor, outcome.syncId)) {
                    syncIdFirstPublishedFor.put(key, outcome.syncId);
                    // D7 restart rule: a restart re-publish is not a first publish.
                    // If the stored row is MISSING and its per-manifest syncId equals the outcome
                    // syncId, seed the counter at 3 so the car stays MISSING instead of flipping
                    // to PENDING (FG8.4b: storedRowSyncIdFor handles per-model `all` rows).
                    int seedCount = 0;
                    if (countedFor == null && outcome.syncId != null) {
                        // first observation after a restart: check the stored row
                        String storedSyncId = storedRowSyncIdFor(outcome.row, manifestBase);
                        if (earlySeed != null && earlySeed.status == CheckinReconciler.Status.MISSING
                                && outcome.syncId.equals(storedSyncId)) {
                            seedCount = 3;
                        }
                    }
                    checkinsSinceSyncId.put(key, seedCount);
                }
                int checkins = checkinsSinceSyncId.merge(key, 1, Integer::sum);

                // ── Previous state: in-memory, then seeded from row ──────────
                CheckinReconciler.CarState previous = lastCarState.get(key);
                if (previous == null) {
                    previous = earlySeed;
                }

                // ── DUPLICATE loser: pass null currentSchemeSyncId ───────────
                // Per spec: a DUPLICATE loser records no carSyncId.
                String syncIdForReconcile = outcome.syncId;
                if (outcome.notSentReason != null
                        && outcome.notSentReason.startsWith("DUPLICATE:")) {
                    syncIdForReconcile = null;
                }

                CheckinReconciler.ReconcileResult result = CheckinReconciler.reconcile(
                        docs,
                        plan.manifestSyncId,
                        campaignName,
                        syncIdForReconcile,
                        outcome.notSentReason,
                        previous,
                        checkins,
                        now);

                // A DUPLICATE loser records no carSyncId: the held version belongs to the winning row.
                if (syncIdForReconcile == null && outcome.notSentReason != null
                        && outcome.notSentReason.startsWith("DUPLICATE:") && result.state.carSyncId != null) {
                    CheckinReconciler.CarState s0 = result.state;
                    CheckinReconciler.CarState cleared = new CheckinReconciler.CarState(
                            s0.status, null, s0.carSyncSince, s0.syncReason);
                    boolean changed = previous == null || previous.status != cleared.status
                            || previous.carSyncId != null
                            || !Objects.equals(previous.syncReason, cleared.syncReason);
                    result = new CheckinReconciler.ReconcileResult(cleared, changed);
                }
                // ── Write decision: on change or 60-s heartbeat ──────────────
                boolean shouldWrite = result.changed;
                if (!shouldWrite) {
                    Long lastWrite = lastCarStatusWrite.get(key);
                    if (lastWrite == null || (now - lastWrite) >= 60_000L) {
                        shouldWrite = true;
                    }
                }
                if (shouldWrite) {
                    // T4.2b: schemeSyncId = the scheme sync ID planned for this car for this row;
                    // null when NOT_SENT (outcome.notSentReason != null).
                    String schemeSyncId = (outcome.notSentReason == null) ? outcome.syncId : null;
                    CarManifestContext ctx = new CarManifestContext(ctxModelName, ctxManifestSyncId,
                            ctxFallback, schemeSyncId);
                    boolean written = syncStatusSink.writeCarStatus(outcome.row, vin, result.state,
                            now, outcome.undecodableSignals, outcome.duplicateSignals, ctx);
                    if (written) {
                        lastCarState.put(key, result.state);
                        lastCarStatusWrite.put(key, now);
                    }
                } else {
                    lastCarState.put(key, result.state);
                }

                // ── writeRowSyncId: once per new row-level syncId (per manifest base) ─
                if (outcome.syncId != null) {
                    String storedRowSyncId = storedRowSyncIdFor(outcome.row, manifestBase); // FG8.4b
                    // T4.2b: cache key includes manifest base so each base gets its own write
                    String cacheKey = campaignId + "|" + manifestBase;
                    String lastWritten = lastWrittenRowSyncId.getOrDefault(cacheKey, storedRowSyncId);
                    if (!outcome.syncId.equals(lastWritten)) {
                        boolean written = syncStatusSink.writeRowSyncId(outcome.row, manifestBase, outcome.syncId, now);
                        if (written) {
                            lastWrittenRowSyncId.put(cacheKey, outcome.syncId);
                        }
                    }
                }
            }
        }

        /** {@link #syncIdFirstPublishedFor} value for a row that left the car's plan (never equals a sync ID). */
        private static final String LEFT_PLAN = "";

        /**
         * A row that was in the car's previous plan and is not in the new one (suspended, unassigned) starts over:
         * when it comes back, its next publish is a first publish (D7), so its check-in counter and in-memory state
         * for this car are cleared (review G3 c2: a resumed row was reported MISSING on its first check-in).
         * For a row that targets only this car, the remembered row {@code syncId} is cleared too: a reassign writes a
         * fresh row under the same {@code {name}-{vin}} campaignId with no {@code syncId}, and the row only comes back
         * through a cache refresh, so its stored value is current (review G3 c3). An {@code all} row keeps it: other
         * cars may still hold it in their stored plans.
         */
        private void forgetRowsLeavingPlan(String vin, CarSyncPlan oldPlan, CarSyncPlan newPlan) {
            if (oldPlan == null) return;
            Set<String> stillThere = new HashSet<>();
            if (newPlan != null) {
                for (CarSyncPlan.RowOutcome o : newPlan.outcomes) stillThere.add(o.row.get("campaignId").s());
            }
            for (CarSyncPlan.RowOutcome o : oldPlan.outcomes) {
                String campaignId = o.row.get("campaignId").s();
                if (stillThere.contains(campaignId)) continue;
                String key = campaignId + ":" + vin;
                // Not removed: a missing entry means "first observation after a restart", which would seed a
                // stored MISSING back to MISSING. The marker makes the next publish a plain first publish.
                syncIdFirstPublishedFor.put(key, LEFT_PLAN);
                checkinsSinceSyncId.remove(key);
                lastCarState.remove(key);
                lastCarStatusWrite.remove(key);
                if (("vehicle:" + vin).equals(getStr(o.row, "targetArn", null))) {
                    // T4.2b: cache keys are now campaignId + "|" + base; remove all entries for this campaign
                    String prefix = campaignId + "|";
                    lastWrittenRowSyncId.entrySet().removeIf(e -> e.getKey().startsWith(prefix));
                }
            }
        }

        /**
         * Seeds a {@link CheckinReconciler.CarState} from a row's stored status fields.
         * Returns {@code null} when the row has no stored status (first observation).
         *
         * <p>For a {@code vehicle:{vin}} row the fields are at the top level.
         * For an {@code all} row the fields are read from the per-car status table item
         * (vehicleId=VIN, sk={@code CAMPAIGN#<campaignId>}) when the status table is configured
         * (W2: 2c no longer writes {@code carSync.{vin}}). Falls back to {@code carSync.{vin}}
         * when the status table is not configured (stage-1 compatibility).
         */
        private CheckinReconciler.CarState seedFromRow(
                Map<String, AttributeValue> row, String vin) {
            Map<String, AttributeValue> src;
            String targetArn = getStr(row, "targetArn", "");
            if ("all".equals(targetArn)) {
                if (!vehicleCampaignStatusTable.isEmpty()) {
                    // W2: read from status table; 2c no longer writes carSync.{vin}
                    String campaignId = getStr(row, "campaignId", null);
                    if (campaignId == null) return null;
                    src = VehicleCampaignStatusSink.readStatusItem(ddb, vehicleCampaignStatusTable,
                            vin, "CAMPAIGN#" + campaignId);
                    if (src.isEmpty()) return null;
                } else {
                    // Stage-1 fallback: read from carSync.{vin} on the row
                    AttributeValue carSyncAv = row.get("carSync");
                    if (carSyncAv == null || carSyncAv.m() == null) return null;
                    AttributeValue vinEntry = carSyncAv.m().get(vin);
                    if (vinEntry == null || vinEntry.m() == null) return null;
                    src = vinEntry.m();
                }
            } else {
                src = row;
            }
            String statusStr = getStr(src, "syncStatus", null);
            if (statusStr == null) return null;
            CheckinReconciler.Status status;
            try { status = CheckinReconciler.Status.valueOf(statusStr); }
            catch (IllegalArgumentException e) { return null; }
            String carSyncId = getStr(src, "carSyncId", null);
            long carSyncSince = 0;
            if (src.containsKey("carSyncSince") && src.get("carSyncSince").n() != null) {
                try { carSyncSince = Long.parseLong(src.get("carSyncSince").n()); }
                catch (NumberFormatException ignored) {}
            }
            String syncReason = getStr(src, "syncReason", null);
            return new CheckinReconciler.CarState(status, carSyncId, carSyncSince, syncReason);
        }

        /**
         * Returns the stored row sync ID for the given manifest base (FG8.4b).
         * <ul>
         *   <li>If {@code syncIdByManifest.{manifestBase}.syncId} is present in the row → returns it.</li>
         *   <li>Else if the row targets a specific vehicle ({@code vehicle:} targetArn) or
         *       {@code manifestBase} equals the baseline manifest name → returns the top-level
         *       {@code syncId}.</li>
         *   <li>Else → returns {@code null} (non-baseline {@code all} row with no per-model entry yet).</li>
         * </ul>
         * Used by the D7 restart rule and as the initial {@code lastWrittenRowSyncId} value
         * so non-baseline {@code all} rows do not inherit the baseline scheme sync ID.
         */
        private String storedRowSyncIdFor(Map<String, AttributeValue> row, String manifestBase) {
            AttributeValue sbm = row.get("syncIdByManifest");
            if (sbm != null && sbm.m() != null) {
                AttributeValue baseEntry = sbm.m().get(manifestBase);
                if (baseEntry != null && baseEntry.m() != null) {
                    AttributeValue sid = baseEntry.m().get("syncId");
                    if (sid != null && sid.s() != null) {
                        return sid.s();
                    }
                }
            }
            String targetArn = getStr(row, "targetArn", "");
            if (targetArn.startsWith("vehicle:") || manifestBase.equals(baselineManifestName)) {
                return getStr(row, "syncId", null);
            }
            return null;
        }

        private String resolveVehicleId(String vin) {
            String vehiclesTable = campaignsTable.replace("-campaigns", "-storage-vehicles");
            String vid = VehicleIdByVin.lookup(ddb, vehiclesTable, vin);
            if (vid != null) vinToVehicleId.put(vin, vid);
            return vid;
        }

        // ── Misc helpers ──────────────────────────────────────────────────────

        private static String getStr(Map<String, AttributeValue> m, String key, String def) {
            return m.containsKey(key) && m.get(key).s() != null ? m.get(key).s() : def;
        }

        // ── Internal mutable result for planForCar's two-phase algorithm ─────

        private static final class RowResult {
            final Map<String, AttributeValue> row;
            final String campaignName;
            /** Mutable: set to "DUPLICATE: ..." by the dedup phase. */
            String notSentReason;
            /** null when validation failed (notSentReason is INVALID/MANIFEST_MISMATCH). */
            final CampaignSchemeValidator.ValidationResult vr;
            final List<Integer> undecodableSignals;
            final List<Integer> duplicateSignals;

            RowResult(Map<String, AttributeValue> row, String campaignName,
                      String notSentReason, CampaignSchemeValidator.ValidationResult vr,
                      List<Integer> undecodableSignals, List<Integer> duplicateSignals) {
                this.row               = row;
                this.campaignName      = campaignName;
                this.notSentReason     = notSentReason;
                this.vr                = vr;
                this.undecodableSignals = undecodableSignals;
                this.duplicateSignals  = duplicateSignals;
            }
        }
    }

    private static ParameterTool loadParams(String[] args, StreamExecutionEnvironment env) throws IOException {
        if (env instanceof LocalStreamEnvironment) return ParameterTool.fromArgs(args);
        Map<String, Properties> props = KinesisAnalyticsRuntime.getApplicationProperties();
        Properties p = props.get("consumer.config.0");
        if (p == null) throw new RuntimeException("consumer.config.0 not found");
        Map<String, String> map = new HashMap<>();
        p.forEach((k, v) -> map.put((String) k, (String) v));
        return ParameterTool.fromMap(map);
    }
}
