package com.cms.telemetry;

import com.amazonaws.services.kinesisanalytics.runtime.KinesisAnalyticsRuntime;
// Proto classes come from the fwe-decode module dependency (spec T5.1: generated once, not twice).
// com.amazonaws.iot.autobahn.schemas classes remain on the classpath via fwe-decode.
import com.cms.fwedecode.DdbSignalNameResolver;
import com.cms.fwedecode.DdbVehicleIdResolver;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.apache.flink.api.common.eventtime.WatermarkStrategy;
import org.apache.flink.api.common.serialization.SimpleStringSchema;
import org.apache.flink.api.java.utils.ParameterTool;
import org.apache.flink.connector.kafka.sink.KafkaRecordSerializationSchema;
import org.apache.flink.connector.kafka.sink.KafkaSink;
import org.apache.flink.connector.kafka.source.KafkaSource;
import org.apache.flink.connector.kafka.source.enumerator.initializer.OffsetsInitializer;
import org.apache.kafka.clients.consumer.OffsetResetStrategy;
import org.apache.flink.api.common.functions.RichFlatMapFunction;
import org.apache.flink.configuration.Configuration;
import org.apache.flink.metrics.Counter;
import org.apache.flink.metrics.MetricGroup;
import org.apache.flink.streaming.api.datastream.DataStream;
import org.apache.flink.streaming.api.environment.LocalStreamEnvironment;
import org.apache.flink.streaming.api.environment.StreamExecutionEnvironment;
import org.apache.flink.util.Collector;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.io.IOException;
import java.io.InputStream;
import java.util.*;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicLong;

/**
 * FWTelemetryProcessor - Decodes FleetWise Edge protobuf telemetry to CMS JSON.
 * Output: cms-telemetry-preprocessed (same as SimulatorPreprocessor)
 *
 * <p>Signal names and vehicle IDs are delegated to {@link DdbSignalNameResolver} and
 * {@link DdbVehicleIdResolver} from fwe-decode (spec F7.1b W3: delegates; own caches removed).
 * Failure detection uses {@link com.cms.fwedecode.DecodedUpload#failureReason} (W1 fix).
 * Campaign sync ID is stripped AFTER the null check, restoring pre-T4.1 output (W1 fix).
 *
 * DDB lookups are cached in the resolvers and use queries (not scans) where possible.
 * Failed decodes are dropped (not passed through as poison messages).
 */
public class FWTelemetryProcessor {

    private static final Logger LOG = LoggerFactory.getLogger(FWTelemetryProcessor.class);
    private static final ObjectMapper MAPPER = new ObjectMapper();
    private static final com.cms.telemetry.sink.CloudWatchLogger CW =
            com.cms.telemetry.sink.CloudWatchLogger.forProcessor("FWTelemetryProcessor");

    /**
     * Car-trigger campaigns (critical events stage 2b, spec 2026-12-10-critical-events-stage-2 D6). Only a record
     * whose (base-name) {@code campaignSyncId} starts with this prefix carries {@code samples}. It is one of
     * {@link TelemetryDataProcessor#ROUTED_CAMPAIGN_PREFIXES} (pinned by FWTelemetryProcessorFullSampleTest).
     */
    static final String CRITICAL_CAMPAIGN_PREFIX = "cms-critical-";

    /**
     * Most samples per input signal a {@code samples} entry carries. The upload doesn't name its campaign's
     * {@code maxSampleCount}, so the bound is the largest one any campaign may request
     * ({@link AgentFeatures#DEFAULT_SAMPLE_BUFFER_CAP}, enforced by CampaignSchemeValidator); every compiled
     * car campaign's buffer fits under it. Over the bound the newest samples are kept.
     */
    static final int FULL_SAMPLE_CAP_PER_SIGNAL = AgentFeatures.DEFAULT_SAMPLE_BUFFER_CAP;

    /**
     * Most samples a record's {@code samples} carries, summed across all its signals. The per-signal cap alone
     * doesn't bound {@code samples}: an upload can name any number of signals. This bounds {@code samples} only,
     * not the record: {@code signals} and {@code signalTimes} grow with the number of distinct signal names and
     * with string length. The whole-record bound is {@link #MAX_RECORD_BYTES}. Over the bound the oldest samples
     * across signals are dropped, so the newest are kept overall.
     */
    static final int FULL_SAMPLE_TOTAL_CAP = 4000;

    /**
     * Most bytes the serialized {@code samples} object may take (UTF-8, as written by {@code MAPPER}). Only
     * double-valued samples enter {@code samples} (review g6-t64 cycle 1 S1), and {@link #FULL_SAMPLE_TOTAL_CAP}
     * of the longest double items is about 230 KB, so with today's caps this is a backstop that binds only if a
     * cap is raised. Over the budget the oldest samples across signals are dropped, as for the count bound. Like
     * the count cap it bounds {@code samples}, not the record ({@link #MAX_RECORD_BYTES}).
     */
    static final int FULL_SAMPLE_BYTE_BUDGET = 256 * 1024;

    /**
     * Largest record (UTF-8 bytes) {@code decodeFWTelemetry} returns, telemetry and {@code uds_dtc} alike. A
     * larger one is dropped, counted in {@code RECORDS_OVERSIZE} and logged. The Kafka producer's
     * {@code max.request.size} defaults to 1,048,576 bytes (MSK's message limit is the same; the sink sets
     * neither). A record over it fails the KafkaSink writer, and the job restarts onto the same input offset and
     * fails again, stalling decoding for every FWE car (security review g6-t64 cycle 1 W1: a forged upload under
     * 128 KB can expand to a multi-MB record through distinct signal IDs or one long string). 900 KiB leaves
     * room for the producer's record overhead; FWTelemetryProcessorRecordSizeTest pins it below the default.
     */
    static final int MAX_RECORD_BYTES = 900 * 1024;

    private static volatile DynamoDbClient ddb;
    private static final AtomicLong RECORDS_DECODED = new AtomicLong();
    private static final AtomicLong RECORDS_FAILED = new AtomicLong();
    /** Records dropped for exceeding {@link #MAX_RECORD_BYTES}. A dropped telemetry record still counts as decoded. */
    private static final AtomicLong RECORDS_OVERSIZE = new AtomicLong();

    // ── Decoder field (T7.0, security-review Groups 4-6 Suggestion 4) ─────────
    // A single volatile FweUploadDecoder field. Resolvers are reached through it.
    // The null check on this field is the publication point: a thread that sees
    // fweDecoder != null is guaranteed to see a fully-constructed decoder with both
    // resolvers wired (they were set before this field was written).
    // This removes the multi-field ordering dependency (vIR → fweDec → snR) that
    // cycle-3's stress probe caught: a reversal of the two volatile writes is now
    // impossible because there is only one write.
    static volatile com.cms.fwedecode.FweUploadDecoder fweDecoder;

    // Non-volatile resolver references; exposed package-private for test introspection
    // (resolver-caching and resolver-delegation tests in FWTelemetryProcessorSyncIdTest).
    // These are set inside the same synchronized block BEFORE the volatile write to
    // fweDecoder, so the volatile write establishes happens-before for them as well:
    // any thread that reads fweDecoder != null sees the correct non-null resolvers too.
    static DdbSignalNameResolver signalNameResolver;
    static DdbVehicleIdResolver  vehicleIdResolver;

    // CMS-field mapping (signal name → JSON field, e.g. Vehicle.Speed → "speed").
    static final Map<String, String> CMS_FIELDS = new ConcurrentHashMap<>(); // package-private for tests
    private static volatile boolean cmsFieldsLoaded = false;

    private static final Map<String, String> CMS_FIELDS_DEFAULTS = Map.ofEntries(
        Map.entry("Vehicle.Speed", "speed"),
        // VSS 6.1 paths (renames-6.1.json); the old names are re-added as aliases by
        // addOldNameAliases. CoolantTemp and Odometer are the canonicals 257 and 243 of the
        // retired IDs 50 and 61, so their old paths resolve to the canonicals' fields.
        Map.entry("Vehicle.Powertrain.CombustionEngine.Speed", "engineRPM"),
        Map.entry("Vehicle.CMS.Powertrain.Engine.Temperature", "engineTemp"),
        Map.entry("Vehicle.Powertrain.CombustionEngine.EngineCoolant.Temperature", "coolant_temp"),
        Map.entry("Vehicle.Powertrain.FuelSystem.RelativeLevel", "fuelLevel"),
        Map.entry("Vehicle.CMS.Powertrain.IgnitionOn", "ignitionOn"),
        Map.entry("Vehicle.TraveledDistance", "odometer"),
        Map.entry("Vehicle.CurrentLocation.Latitude", "lat"),
        Map.entry("Vehicle.CurrentLocation.Longitude", "lng")
    );

    // ── D8: ID-keyed CMS field mapping ────────────────────────────────────────
    // CMS_FIELDS_BY_ID is the primary lookup (signal_id → json_field).
    // CMS_FIELDS (string-keyed) is kept as a fallback for signalId == 0 uploads
    // (complex-typed signals or old-name-snapshot probes).
    // Package-private for test introspection (FWTelemetryProcessorIdKeyingTest).
    static final Map<Integer, String> CMS_FIELDS_BY_ID = new ConcurrentHashMap<>();

    // Keyed by canonical IDs: the record loop remaps a retired ID (retired-ids-6.1.json)
    // before the lookup, so a retired key here is never reached (review g3br S1).
    // CoolantTemp (retired 50) is canonical 257 and Odometer (retired 61) is canonical 243;
    // their values are the canonicals' emit_json_field (cleanup-6.1.json). 57 is a kept,
    // separate signal (engine temperature), so 257 does not share its "engineTemp".
    // Package-private for test introspection (FWTelemetryProcessorEmitFieldTest).
    static final Map<Integer, String> CMS_FIELDS_DEFAULTS_BY_ID = Map.of(
            66, "speed",
            56, "engineRPM",
            57, "engineTemp",
            257, "coolant_temp",
            59, "fuelLevel",
            60, "ignitionOn",
            243, "odometer",
            219, "lat",
            220, "lng"
    );

    /**
     * Retired signal ID → canonical ID, loaded from classpath resource
     * {@code /vss/retired-ids-6.1.json} at class-init time (spec D10).
     * Package-private for test introspection.
     * On load failure an empty map is used and a WARN is logged; callers
     * fall through to a canonical-ID miss (null → no CMS field).
     */
    static final Map<Integer, Integer> RETIRED_TO_CANONICAL;
    static {
        Map<Integer, Integer> m = new HashMap<>();
        try (InputStream is =
                     FWTelemetryProcessor.class.getResourceAsStream("/vss/retired-ids-6.1.json")) {
            if (is != null) {
                com.fasterxml.jackson.databind.JsonNode root = MAPPER.readTree(is);
                com.fasterxml.jackson.databind.JsonNode retired = root.path("retired");
                retired.fields().forEachRemaining(e ->
                        m.put(Integer.parseInt(e.getKey()), e.getValue().asInt()));
                LOG.warn("Retired-ID map loaded: {} entries", m.size());
            } else {
                LOG.warn("retired-ids-6.1.json not found on classpath; retired-ID remap disabled");
            }
        } catch (Exception ex) {
            LOG.warn("Failed to load retired-ids-6.1.json: {}; retired-ID remap disabled",
                    CampaignSchemeValidator.sanitize(ex.getMessage() != null ? ex.getMessage() : ""));
        }
        RETIRED_TO_CANONICAL = Collections.unmodifiableMap(m);
    }

    /**
     * Canonical ID → the retired ID whose DBC signal the new decoder seed decodes for it
     * ({@code decoder_from} in {@code deployment/config/vss/cleanup-6.1.json}; pinned by
     * {@code FWTelemetryProcessorRetiredGateTest}). For every other canonical the kept signal is
     * the canonical's own. Package-private for tests.
     */
    static final Map<Integer, Integer> DECODER_FROM = Map.of(243, 61, 257, 50);

    /**
     * IDs that have a primary row (no {@code alias_of_signal_id}) in the loaded catalog. A retired
     * ID with its own primary row is a catalog before VSS 6.1 D7 step 3, so the retired-ID remap
     * is inert for it (spec D10; review g3d2 W1). Cleared by {@link #setDdbForTest}.
     */
    static final Set<Integer> CATALOG_PRIMARY_IDS = ConcurrentHashMap.newKeySet();

    /** True when the catalog scan failed and the defaults are in use; the remap then applies. */
    private static volatile boolean catalogDegraded = false;

    /**
     * The ID whose CMS field a sample with wire ID {@code id} emits: the canonical ID for a retired
     * ID once the catalog no longer has a primary row for it (after D7 step 3, or in degraded
     * mode), else {@code id} itself. Call after {@link #ensureCmsFieldsLoaded}.
     */
    static int emitIdFor(int id) {
        Integer canonical = RETIRED_TO_CANONICAL.get(id);
        if (canonical == null) return id;
        // MUTANT target (gate off): dropping this check remaps on a pre-step-3 catalog.
        if (!catalogDegraded && CATALOG_PRIMARY_IDS.contains(id)) return id;
        return canonical;
    }

    /**
     * The wire ID kept when one record carries more than one wire ID for {@code canonical} at the
     * same sample time: {@code decoder_from[canonical]} (243 ← 61, 257 ← 50), else the canonical.
     */
    static int preferredWireId(int canonical) {
        return DECODER_FROM.getOrDefault(canonical, canonical);
    }

    /** Tie-break rank among wire IDs emitting {@code emitId} at one sample time: lower is kept. */
    private static int wireRank(int wireId, int emitId) {
        // MUTANT target (wrong sample): ranking the canonical above preferredWireId keeps 243 over 61.
        if (wireId == preferredWireId(emitId)) return 0;
        if (wireId == emitId) return 1;
        return 2;
    }

    /**
     * VSS 6.1 renames (old path → new path), loaded from classpath resource
     * {@code /vss/renames-6.1.json} at class-init time (spec D8: old names are aliases
     * for name-only inputs). On load failure an empty map is used and a WARN is logged.
     * Package-private for test introspection.
     */
    static final Map<String, String> OLD_TO_NEW_PATH;
    static {
        Map<String, String> m = new LinkedHashMap<>();
        try (InputStream is =
                     FWTelemetryProcessor.class.getResourceAsStream("/vss/renames-6.1.json")) {
            if (is != null) {
                MAPPER.readTree(is).fields().forEachRemaining(e -> {
                    if (e.getValue().isTextual()) m.put(e.getKey(), e.getValue().asText());
                });
                LOG.info("VSS rename map loaded: {} entries", m.size());
            } else {
                LOG.warn("renames-6.1.json not found on classpath; old-name aliases disabled");
            }
        } catch (Exception ex) {
            LOG.warn("Failed to load renames-6.1.json: {}; old-name aliases disabled",
                    CampaignSchemeValidator.sanitize(ex.getMessage() != null ? ex.getMessage() : ""));
        }
        OLD_TO_NEW_PATH = Collections.unmodifiableMap(m);
    }

    /**
     * For each rename {@code old → new} where {@code fields} has {@code new} and lacks
     * {@code old}, map {@code old} to the same JSON field. Never overwrites an existing key.
     */
    static void addOldNameAliases(Map<String, String> fields) {
        for (Map.Entry<String, String> r : OLD_TO_NEW_PATH.entrySet()) {
            String jsonField = fields.get(r.getValue());
            if (jsonField != null && !fields.containsKey(r.getKey())) {
                fields.put(r.getKey(), jsonField);
            }
        }
    }

    /**
     * {@code upload}'s samples in VSS 6.1 units (spec 2026-12-07-vss-6-1-signal-alignment D11 "In readers"): when
     * the upload's decoder snapshot predates the switch ({@link DdbSignalNameResolver#vssUnits} OLD: no
     * {@code vssUnits = "6.1"} on its MANIFEST, or a bare-base sync ID), each numeric sample whose canonical
     * ID ({@link #RETIRED_TO_CANONICAL}, D10: a retired ID takes its canonical's entry) has a
     * {@code conversions-6.1.json} entry becomes {@code factor·x + offset}. A new snapshot's samples are unchanged.
     * When the units are UNKNOWN (failed or empty load, base-name fallback; review R1, R2) those samples are dropped
     * and the rest kept, with a WARN: the record still emits its other fields, and the next upload after the
     * resolver's cooldown carries the dropped signals again. Then, on every upload whatever its units, the
     * {@code value-maps-6.1.json} IDs' CMS integers take their VSS values (U3, {@link com.cms.fwedecode.VssValueMaps});
     * a value with no map entry is dropped with a WARN. Call after {@link #ensureResolvers}.
     */
    static List<com.cms.fwedecode.Sample> toVssUnits(com.cms.fwedecode.DecodedUpload upload) {
        // Review g3d4a S2: read the units through the volatile fweDecoder (the publication point), not the
        // non-volatile signalNameResolver. No decoder (not reachable after ensureResolvers): unknown, never a guess.
        com.cms.fwedecode.FweUploadDecoder dec = fweDecoder;
        com.cms.fwedecode.SignalNameResolver.VssUnits units = dec != null
                ? dec.vssUnits(upload.decoderSyncId) : com.cms.fwedecode.SignalNameResolver.VssUnits.UNKNOWN;
        java.util.function.IntUnaryOperator canonicalOf = id -> RETIRED_TO_CANONICAL.getOrDefault(id, id);
        // MUTANT target (reader conversion off): returning upload.samples here.
        List<com.cms.fwedecode.Sample> converted = com.cms.fwedecode.VssUnitConversions.BUNDLED.toVssUnits(
                upload.samples, units, canonicalOf, upload.decoderSyncId);
        // U3 (D2/D11 VALUE_MAP): the value-map IDs' CMS integers map to their VSS values on every upload, whatever
        // the snapshot's units (no snapshot's decoder emits them); a value with no map entry is dropped.
        return com.cms.fwedecode.VssValueMaps.BUNDLED.toVssValues(converted, canonicalOf, upload.decoderSyncId);
    }

    /**
     * {@code true} for a string sample that carries a value-map ID's VSS string (140's OFF/AUTO/BEAM, 271's
     * START/STOP; U3): it emits its CMS field like a number does. Other string samples (DTC_INFO etc.) never do.
     */
    static boolean isVssStringSample(com.cms.fwedecode.Sample s) {
        return s.isString() && !s.complexType && s.signalId > 0
                && com.cms.fwedecode.VssValueMaps.BUNDLED.mapsToString(RETIRED_TO_CANONICAL.getOrDefault(s.signalId, s.signalId));
    }

    /** Package-private: inject a DynamoDB client for unit tests and clear per-call caches. */
    /** Test hook: {@code [recordsDecoded, recordsFailed, recordsOversize]} so far. */
    static long[] recordCountersForTest() {
        return new long[] {RECORDS_DECODED.get(), RECORDS_FAILED.get(), RECORDS_OVERSIZE.get()};
    }

    static void setDdbForTest(DynamoDbClient client) {
        ddb = client;
        // Clear the decoder so it is re-created on the next decodeFWTelemetry call
        // with the test client. The resolvers are reached through the decoder field.
        // Clear the non-volatile resolver accessors too (test introspection).
        signalNameResolver = null;
        vehicleIdResolver  = null;
        fweDecoder         = null;
        TRIP_CACHE.clear();
        cmsFieldsLoaded = false;
        CMS_FIELDS.clear();
        CMS_FIELDS_BY_ID.clear();
        CATALOG_PRIMARY_IDS.clear();
        catalogDegraded = false;
    }

    // Trip cache with per-entry TTL instead of full clear
    private static final Map<String, TripCacheEntry> TRIP_CACHE = new ConcurrentHashMap<>();
    private static final long TRIP_CACHE_TTL_MS = 60_000;

    private static DynamoDbClient getDdb(String region) {
        if (ddb == null) {
            synchronized (FWTelemetryProcessor.class) {
                if (ddb == null) {
                    ddb = DynamoDbClient.builder()
                            .region(software.amazon.awssdk.regions.Region.of(region)).build();
                }
            }
        }
        return ddb;
    }

    /**
     * Review g3d4a S1: loads the bundled VSS 6.1 conversion and value-map tables (class init) before the decoder is
     * published. Both throw on a bad or missing resource; this is deliberately NOT caught, and every caller of
     * {@link #ensureResolvers} calls it outside its per-record {@code catch (Throwable)}, so a packaging fault fails
     * the operator on its first record (Flink restarts it, offsets are not committed) instead of every record being
     * dropped as a decode failure while the job runs. {@code fweDecoder} stays null on failure, so the next attempt
     * fails the same way.
     */
    static void loadVssTables() {
        java.util.Objects.requireNonNull(com.cms.fwedecode.VssUnitConversions.BUNDLED, "VssUnitConversions.BUNDLED");
        java.util.Objects.requireNonNull(com.cms.fwedecode.VssValueMaps.BUNDLED, "VssValueMaps.BUNDLED");
    }

    /** Lazily create resolvers on the first call with the app's table names (spec F7.1b W3).
     *
     * <p>T7.0 (security-review Groups 4-6 Suggestion 4): one {@code static volatile
     * FweUploadDecoder} field.  The resolvers are built first, then passed to the decoder
     * constructor, and the decoder is written last.  Any thread that sees
     * {@code fweDecoder != null} is guaranteed to see a fully-constructed decoder:
     * the volatile write to {@code fweDecoder} happens-before any read that sees it
     * non-null, so there is no way to see the resolver or decoder fields in a
     * partially-constructed state.  This removes the three-field publication-order
     * dependency that the cycle-3 stress probe caught: there is now only one field to
     * write, so there is nothing to reverse.
     *
     * <p>{@code signalNameResolver} and {@code vehicleIdResolver} are non-volatile and are
     * set inside the same synchronized block before the volatile write.  They are exposed
     * package-private for resolver-caching tests in {@code FWTelemetryProcessorSyncIdTest};
     * production code uses the decoder only.
     *
     * <p>S6 fix: one {@link com.cms.fwedecode.FweUploadDecoder} is built here, shared for
     * all subsequent records until the next {@link #setDdbForTest} reset.
     */
    private static void ensureResolvers(String decoderTable, String vehiclesTable, String region) {
        if (fweDecoder == null) {
            synchronized (FWTelemetryProcessor.class) {
                if (fweDecoder == null) {
                    loadVssTables();
                    DynamoDbClient client = getDdb(region);
                    // Build resolvers first. They are set before the volatile write to
                    // fweDecoder so that the volatile happens-before chain makes them
                    // visible to any thread that reads fweDecoder != null.
                    DdbVehicleIdResolver vir = new DdbVehicleIdResolver(client, vehiclesTable);
                    DdbSignalNameResolver snr = new DdbSignalNameResolver(client, decoderTable);
                    vehicleIdResolver = vir;  // non-volatile; visible via fweDecoder's volatile write
                    signalNameResolver = snr; // non-volatile; set before fweDecoder
                    // fweDecoder is written last (the SOLE volatile publication point, T7.0).
                    // A thread that sees fweDecoder != null is guaranteed to see the
                    // fully-constructed decoder and both resolvers (volatile happens-before).
                    fweDecoder = new com.cms.fwedecode.FweUploadDecoder(snr, vir);
                }
            }
        }
    }

    public static void execute(String[] args) throws Exception {
        LOG.warn("=== FW TELEMETRY PROCESSOR STARTING ===");
        CW.info("FW Telemetry Processor starting");
        CW.flush();

        StreamExecutionEnvironment env = StreamExecutionEnvironment.getExecutionEnvironment();
        ParameterTool params = loadApplicationParameters(args, env);

        String bootstrapServers = params.get("bootstrap.servers", "localhost:9092");
        String saslJaasConfig = params.get("sasl.jaas.config", "");
        String groupId = params.get("group.id", "fw-telemetry-processor");

        Properties kafkaProps = new Properties();
        kafkaProps.setProperty("bootstrap.servers", bootstrapServers);
        kafkaProps.setProperty("security.protocol", "SASL_SSL");
        kafkaProps.setProperty("sasl.mechanism", "AWS_MSK_IAM");
        kafkaProps.setProperty("sasl.jaas.config", saslJaasConfig);
        kafkaProps.setProperty("sasl.client.callback.handler.class",
                "software.amazon.msk.auth.iam.IAMClientCallbackHandler");

        KafkaSource<String> source = KafkaSource.<String>builder()
                .setBootstrapServers(bootstrapServers)
                .setTopics("fw-telemetry-raw")
                .setGroupId(groupId)
                .setStartingOffsets(fwStartingOffsets())
                .setValueOnlyDeserializer(new SimpleStringSchema())
                .setProperties(KafkaConfig.withReconnect(kafkaProps))
                .build();

        KafkaSink<String> sink = KafkaSink.<String>builder()
                .setBootstrapServers(bootstrapServers)
                .setRecordSerializer(KafkaRecordSerializationSchema.builder()
                        .setTopic("cms-telemetry-preprocessed")
                        .setValueSerializationSchema(new SimpleStringSchema())
                        .build())
                .setKafkaProducerConfig(kafkaProps)
                .build();

        DataStream<String> stream = env.fromSource(source, WatermarkStrategy.noWatermarks(), "FW Telemetry Source");

        // Fail fast on missing table config rather than silently defaulting to the
        // cms-prod-* tables. A missing DECODER_TABLE previously made staging's
        // fw-telemetry label signals via the PROD decoder map (divergent signal_id
        // scheme), zeroing speed/ignition and breaking all trip creation.
        // See issues/2026-06-11-fw-telemetry-decoder-table-prod-default.
        String vehiclesTable = requireParam(params, "TABLE_NAME");
        String decoderTable = requireParam(params, "DECODER_TABLE");
        String region = params.get("aws.region", "us-east-2");

        // D6a: late-upload threshold (spec D6a).  Read from app property
        // "late.upload.threshold.seconds" (set by flink_stack.py from
        // deployment/config/fwe_lake.yaml key late_upload_threshold_seconds).
        long lateThresholdMs = Long.parseLong(
                params.get("late.upload.threshold.seconds",
                        String.valueOf(LATE_UPLOAD_THRESHOLD_DEFAULT_SECONDS))) * 1_000L;

        // D6 / D6a: Drop failed decodes; divert late uploads (see FWDecodeFunction).
        // flatMap emits 1 regular telemetry record + N uds_dtc records per FWE message.
        stream.flatMap(new FWDecodeFunction(vehiclesTable, decoderTable, region, lateThresholdMs))
              .returns(String.class).sinkTo(sink).name("Kafka Preprocessed Sink");

        env.execute("FW Telemetry Processor");
    }

    /**
     * Decode a raw FWE IoT-rule JSON into a list of CMS JSON records.
     * Returns one regular telemetry record + N "uds_dtc" records (one per DTC entry
     * across all DTC_INFO signals). MaintenanceProcessor consumes the uds_dtc records;
     * all other downstream processors ignore them via a top-of-handler record_kind guard.
     *
     * <p>spec 2026-12-01-fwe-every-sample-stored T5.1: JSON/Snappy/proto parsing is
     * delegated to {@link com.cms.fwedecode.FweUploadDecoder}.  Signal names and vehicle
     * IDs are delegated to {@link DdbSignalNameResolver}/{@link DdbVehicleIdResolver}
     * (F7.1b W3: own caches removed).
     * Output is byte-identical to the pre-T4.1 version (parity test passes).
     */
    static List<String> decodeFWTelemetry(String iotRuleJson, String vehiclesTable, String decoderTable, String region) {
        ensureResolvers(decoderTable, vehiclesTable, region);
        try {
            com.cms.fwedecode.DecodedUpload upload = fweDecoder.decode(iotRuleJson);
            return decodeFWTelemetry(upload, iotRuleJson, vehiclesTable, decoderTable, region);
        } catch (Throwable e) {
            RECORDS_FAILED.incrementAndGet();
            String preview = iotRuleJson != null && iotRuleJson.length() > 200
                    ? iotRuleJson.substring(0, 200) + "..." : iotRuleJson;
            LOG.warn("FW decode failed: {} - {} | input: {}", e.getClass().getSimpleName(), CampaignSchemeValidator.sanitize(e.getMessage() != null ? e.getMessage() : ""), CampaignSchemeValidator.sanitize(preview != null ? preview : ""));
            return new ArrayList<>();
        }
    }

    /**
     * Overload that accepts an already-decoded {@link com.cms.fwedecode.DecodedUpload} to
     * avoid a second {@code fweDecoder.decode} call when the caller (e.g. {@link FWDecodeFunction})
     * has already decoded the record for the late-upload check.
     *
     * @param upload    pre-decoded upload from {@code fweDecoder.decode(iotRuleJson)}
     * @param iotRuleJson original raw string (used only for failure-log previews)
     */
    static List<String> decodeFWTelemetry(com.cms.fwedecode.DecodedUpload upload, String iotRuleJson,
                                           String vehiclesTable, String decoderTable, String region) {
        return dropOversizeRecords(
                decodeRecords(upload, iotRuleJson, vehiclesTable, decoderTable, region), upload);
    }

    /**
     * Final guard on every record {@code decodeFWTelemetry} returns (review g6-t64 cycle 1 W1): a record whose
     * UTF-8 length is over {@link #MAX_RECORD_BYTES} is dropped, counted in {@code RECORDS_OVERSIZE}, and logged
     * at WARN with the vehicle ID, campaign base name and size only (no values). Never throws.
     */
    private static List<String> dropOversizeRecords(List<String> records, com.cms.fwedecode.DecodedUpload upload) {
        for (Iterator<String> it = records.iterator(); it.hasNext(); ) {
            String rec = it.next();
            if (rec == null) continue;
            int bytes = rec.getBytes(java.nio.charset.StandardCharsets.UTF_8).length;
            if (bytes > MAX_RECORD_BYTES) {
                it.remove();
                long total = RECORDS_OVERSIZE.incrementAndGet();
                String vehicleId = upload != null && upload.vehicleId != null ? upload.vehicleId : "";
                String campaign = upload != null && upload.campaignSyncId != null
                        ? SyncIds.baseName(upload.campaignSyncId) : "";
                LOG.warn("FW record dropped, over {} bytes: vehicle={} campaign={} bytes={} (total={})",
                        MAX_RECORD_BYTES, CampaignSchemeValidator.sanitize(vehicleId),
                        CampaignSchemeValidator.sanitize(campaign), bytes, total);
            }
        }
        return records;
    }

    private static List<String> decodeRecords(com.cms.fwedecode.DecodedUpload upload, String iotRuleJson,
                                              String vehiclesTable, String decoderTable, String region) {
        List<String> results = new ArrayList<>();
        try {
            // Log every 50th raw input to see what's arriving
            long rawCount = RECORDS_DECODED.get() + RECORDS_FAILED.get();
            if (rawCount % 50 == 0) {
                String preview = iotRuleJson != null && iotRuleJson.length() > 150
                        ? iotRuleJson.substring(0, 150) + "..." : iotRuleJson;
                CW.info("Raw input #%d (len=%d): %s", rawCount,
                        iotRuleJson != null ? iotRuleJson.length() : 0, CampaignSchemeValidator.sanitize(preview != null ? preview : ""));
            }

            // ── F7.1b: delegate signal names and VIN lookups to fwe-decode resolvers ──
            // ensureResolvers is a no-op when already called by the overload above.
            ensureResolvers(decoderTable, vehiclesTable, region);

            // F7.1b W1: use failureReason (not empty decoderSyncId) to detect decode failures.
            // This restores pre-T4.1 behaviour: a proto with no decoder_sync_id is NOT a
            // failure (it emits a record with decoderManifest: "").
            // Empty or missing "data" was a silent skip before T4.1: no counter, no WARN.
            if (com.cms.fwedecode.DecodedUpload.FAILURE_NO_DATA.equals(upload.failureReason)) {
                return results;
            }
            if (upload.failureReason != null) {
                RECORDS_FAILED.incrementAndGet();
                String preview = iotRuleJson != null && iotRuleJson.length() > 200
                        ? iotRuleJson.substring(0, 200) + "..." : iotRuleJson;
                LOG.warn("FW decode failed ({}) | input: {}", CampaignSchemeValidator.sanitize(upload.failureReason != null ? upload.failureReason : ""), CampaignSchemeValidator.sanitize(preview != null ? preview : ""));
                CW.warn("FW decode failed (total=%d) reason=%s | input: %s",
                        RECORDS_FAILED.get(), CampaignSchemeValidator.sanitize(upload.failureReason != null ? upload.failureReason : ""), CampaignSchemeValidator.sanitize(preview != null ? preview : ""));
                return results;
            }

            String vin        = upload.vin;
            long   ts         = upload.receivedTimeMs;
            String vehicleId  = upload.vehicleId;
            String decoderSyncId   = upload.decoderSyncId;

            ObjectNode out = MAPPER.createObjectNode();
            out.put("vehicleId", vehicleId);
            out.put("vin", vin);
            out.put("timestamp", ts);
            out.put("source", "fleetwise");
            out.put("messageType", "TELEMETRY");
            out.put("decoderManifest", SyncIds.baseName(decoderSyncId));

            // F7.1b W1: strip the campaign sync ID AFTER the null check, not before.
            // FweUploadDecoder stores the full name@h (non-null means non-empty).
            // Pre-T4.1 behaviour: if the raw value was present, add the stripped value
            // (even if stripping yields "") to the output.
            // campaignSyncId is also used for DTC records below.
            String campaignSyncId = null;
            if (upload.campaignSyncId != null) {
                // MUTANT target: stripping before the null check causes case-15 ("@abc")
                // to omit the key instead of emitting "campaignSyncId":"".
                campaignSyncId = SyncIds.baseName(upload.campaignSyncId);
                out.put("campaignSyncId", campaignSyncId);
            }

            String tripsTable = vehiclesTable.replace("-vehicles", "-trips");
            String tripId = resolveActiveTrip(vehicleId, tripsTable, region);
            if (tripId != null) out.put("tripId", tripId);

            // D6: collect the best sample per signal name (largest sampleTimeMs wins).
            // A complex-typed sample (primitive_type_in_signal set) is keyed "signal_0"
            // (the pre-T4.1 legacy path; the lake writer counts but does not write them).
            // MUTANT-LARGEST-SAMPLE-TIME: change '>' to always-overwrite (last-in-list wins)
            // → case-18 (Vehicle.Speed) changes from 2.0 to 3.0 → golden test fails ✓
            //
            // D6 / spec uds_dtc: DTC_INFO samples are emitted for EVERY sample in the upload
            // (pre-T7.2 behaviour), not only the newest one.  Buffers > 1 can carry multiple
            // DTC snapshots representing different ECU read points; MaintenanceProcessor's
            // dtc-history must see all of them.  The newest-by-car-time rule applies only to
            // current-value signals (sigNode / signalTimes / vehicleTime).
            Map<String, com.cms.fwedecode.Sample> bestSamples = new LinkedHashMap<>();
            // D11 (spec 2026-12-07-vss-6-1-signal-alignment): an old snapshot's conversions-6.1.json IDs convert
            // to the VSS 6.1 unit before anything below reads them, so every field this record emits is in one unit.
            // The full-sample path (addFullSamples) reads this same list (VSS p243 c1 W1).
            List<com.cms.fwedecode.Sample> vssSamples = toVssUnits(upload);
            for (com.cms.fwedecode.Sample sample : vssSamples) {
                String name = sample.complexType ? "signal_0" : sample.signalName;
                int sigIdForDtc = sample.complexType ? 0 : sample.signalId;
                // Emit DTC records for every DTC_INFO sample (not just the best).
                if (sample.isString()
                        && (name.endsWith(".DTC_INFO") || (sigIdForDtc >= 901 && sigIdForDtc <= 909))) {
                    results.addAll(parseDtcInfoToEvents(sample.stringValue, name, vehicleId, vin, ts,
                            campaignSyncId, tripId));
                }
                com.cms.fwedecode.Sample prev = bestSamples.get(name);
                if (prev == null || sample.sampleTimeMs > prev.sampleTimeMs) {
                    bestSamples.put(name, sample);
                }
            }

            ObjectNode sigNode = MAPPER.createObjectNode();
            Map<String, Double> namedSignals = new LinkedHashMap<>();
            // D6: signalTimes maps every emitted value field → its sample time (epoch ms).
            ObjectNode signalTimesNode = MAPPER.createObjectNode();
            long vehicleTime = 0L;
            for (Map.Entry<String, com.cms.fwedecode.Sample> entry : bestSamples.entrySet()) {
                String name = entry.getKey();
                com.cms.fwedecode.Sample sample = entry.getValue();
                int sigId = sample.complexType ? 0 : sample.signalId;
                if (sample.sampleTimeMs > vehicleTime) vehicleTime = sample.sampleTimeMs;
                signalTimesNode.put(name, sample.sampleTimeMs);
                if (sample.isString()) {
                    String sv = sample.stringValue;
                    sigNode.put(name, sv);
                    // DTC records are emitted for every sample in the pre-loop above.
                } else {
                    sigNode.put(name, sample.doubleValue);
                    namedSignals.put(name, sample.doubleValue);
                }
            }
            out.set("signals", sigNode);

            ensureCmsFieldsLoaded(vehiclesTable, region);
            // D10 / review g3d2 W1: while the remap is on, more than one wire ID can emit one canonical's
            // field (old manifests decode the retired and the canonical DBC signals separately). Keep one
            // sample per canonical: the newer one; at equal sample times the one whose wire ID the new
            // decoder seed decodes (preferredWireId), else the canonical's own, else the first in order.
            Map<Integer, com.cms.fwedecode.Sample> keptByEmitId = new HashMap<>();
            for (com.cms.fwedecode.Sample s : bestSamples.values()) {
                if ((s.isString() && !isVssStringSample(s)) || s.complexType || s.signalId <= 0) continue;
                int emitId = emitIdFor(s.signalId);
                com.cms.fwedecode.Sample kept = keptByEmitId.get(emitId);
                if (kept == null || s.sampleTimeMs > kept.sampleTimeMs
                        || (s.sampleTimeMs == kept.sampleTimeMs
                            && wireRank(s.signalId, emitId) < wireRank(kept.signalId, emitId))) {
                    keptByEmitId.put(emitId, s);
                }
            }
            // D8: CMS-field lookup by signal_id (ID-keying). Falls back to vss_path name for
            // signalId <= 0 (complex-type or old-name-snapshot uploads without a signal_id).
            for (Map.Entry<String, com.cms.fwedecode.Sample> cmse : bestSamples.entrySet()) {
                com.cms.fwedecode.Sample cSample = cmse.getValue();
                // String signals (DTC_INFO etc.) never map to CMS fields; a value-map ID's VSS string does (U3).
                boolean vssString = isVssStringSample(cSample);
                if (cSample.isString() && !vssString) continue;
                int sigId = cSample.complexType ? 0 : cSample.signalId;
                String cmsField;
                if (sigId > 0) {
                    // ID-keyed lookup with the gated retired-ID remap (spec D8 / D10).
                    int canonicalId = emitIdFor(sigId);
                    if (keptByEmitId.get(canonicalId) != cSample) continue; // another wire ID won
                    cmsField = CMS_FIELDS_BY_ID.get(canonicalId);
                } else {
                    // Name-snapshot fallback: signalId == 0 (complex-type or old-upload path).
                    cmsField = CMS_FIELDS.get(cSample.signalName);
                }
                if (cmsField != null) {
                    if (vssString) out.put(cmsField, cSample.stringValue);
                    else if ("ignitionOn".equals(cmsField)) out.put(cmsField, cSample.doubleValue > 0.5);
                    else out.put(cmsField, cSample.doubleValue);
                    // D6: CMS-field alias carries the same sample time as its source signal.
                    signalTimesNode.put(cmsField, cSample.sampleTimeMs);
                }
            }

            // D6: vehicleTime = largest sample time in this record.
            // Omit vehicleTime / signalTimes when the record has no samples (!bestSamples.isEmpty()):
            // T8.3's main_api fallback uses vehicleTime absence as a sentinel for "no samples".
            // Golden cases 14 and 24 (empty VehicleData) must not carry these fields.
            if (!bestSamples.isEmpty()) {
                out.put("vehicleTime", vehicleTime);
                out.set("signalTimes", signalTimesNode);
                // Stage 2b D6: a car-trigger upload also carries every sample, for the engine's re-check.
                // Other campaigns' records are unchanged (FWTelemetryProcessorFullSampleTest golden).
                if (campaignSyncId != null && campaignSyncId.startsWith(CRITICAL_CAMPAIGN_PREFIX)) {
                    // VSS p243 c1 W1: the converted list (D11 units, U3 value maps, UNKNOWN-units drop), not
                    // upload.samples, so samples.<field> and the scalar <field> are in one unit.
                    addFullSamples(out, vssSamples);
                }
            }

            long count = RECORDS_DECODED.incrementAndGet();
            if (count % 10 == 1) {
                CW.info("Decoded record #%d: vehicle=%s signals=%d trip=%s",
                        count, CampaignSchemeValidator.sanitize(vehicleId != null ? vehicleId : ""), namedSignals.size(), tripId);
            }

            results.add(0, MAPPER.writeValueAsString(out)); // regular telemetry record is first
            return results;
        } catch (Throwable e) {
            RECORDS_FAILED.incrementAndGet();
            String preview = iotRuleJson != null && iotRuleJson.length() > 200
                    ? iotRuleJson.substring(0, 200) + "..." : iotRuleJson;
            LOG.warn("FW decode failed: {} - {} | input: {}", e.getClass().getSimpleName(), CampaignSchemeValidator.sanitize(e.getMessage() != null ? e.getMessage() : ""), CampaignSchemeValidator.sanitize(preview != null ? preview : ""));
            CW.warn("FW decode failed (total=%d): %s - %s | input: %s",
                    RECORDS_FAILED.get(), e.getClass().getSimpleName(), CampaignSchemeValidator.sanitize(e.getMessage() != null ? e.getMessage() : ""), CampaignSchemeValidator.sanitize(preview != null ? preview : ""));
            return results; // return whatever was collected before the failure (usually empty)
        }
    }

    /** One upload sample bound for {@code samples}: its CMS field, its upload position, and its JSON item. */
    private static final class FullSample {
        final String field;
        final com.cms.fwedecode.Sample sample;
        final int uploadIndex;
        ObjectNode item;
        int itemBytes;
        boolean kept = true;

        FullSample(String field, com.cms.fwedecode.Sample sample, int uploadIndex) {
            this.field = field;
            this.sample = sample;
            this.uploadIndex = uploadIndex;
        }
    }

    /**
     * Adds {@code samples} to a car-trigger record: per CMS field (the catalog's {@code json_field}, named as the
     * scalar path names it: by ID through {@code emitIdFor} and {@code CMS_FIELDS_BY_ID}, by name only for a sample
     * with no ID), every sample as {@code {"t": sampleTimeMs,
     * "v": value}} in car-time order (ties keep upload order). {@code uploadSamples} is the upload's
     * {@link #toVssUnits} list, so a value is in the same unit as the record's scalar field (VSS p243 c1 W1).
     * The engine reads values only by
     * {@code json_field}, never by VSS path (review g6-t64 cycle 1 W2), so samples of a signal with no mapping
     * (including {@code signal_<id>} fallbacks and complex-typed {@code signal_0}) are left out and counted in
     * {@code samplesUnmapped}, written only when above zero. String-typed samples are left out and counted the
     * same way even when their name maps, because the scalar path writes only doubles to a {@code json_field}
     * (security review g6-t64 cycle 1 S1). Two paths mapping to one field share its entry.
     *
     * <p>Bounds, each keeping the newest: at most {@link #FULL_SAMPLE_CAP_PER_SIGNAL} per field; then at most
     * {@link #FULL_SAMPLE_TOTAL_CAP} in total and at most {@link #FULL_SAMPLE_BYTE_BUDGET} serialized bytes,
     * dropping the oldest across fields (car time, then upload order). A field left with no samples is omitted.
     * When any are dropped, {@code samplesDropped} carries the total, so the engine's evidence can show the
     * burst was cut. Both counts precede {@code samples}, which stays the record's last key.
     */
    static void addFullSamples(ObjectNode out, List<com.cms.fwedecode.Sample> uploadSamples) throws IOException {
        addFullSamples(out, uploadSamples, FULL_SAMPLE_BYTE_BUDGET);
    }

    /** As {@link #addFullSamples(ObjectNode, List)} with an explicit byte budget (tests reach the budget with doubles). */
    static void addFullSamples(ObjectNode out, List<com.cms.fwedecode.Sample> uploadSamples, int byteBudget)
            throws IOException {
        Map<String, List<FullSample>> byField = new LinkedHashMap<>();
        long unmapped = 0;
        for (int i = 0; i < uploadSamples.size(); i++) {
            com.cms.fwedecode.Sample s = uploadSamples.get(i);
            String field = fullSampleField(s);
            // S1: a string sample never feeds a json_field, mirroring the scalar path (namedSignals holds doubles
            // only), so the engine's re-check sees the same data as the cloud path.
            if (field == null || s.isString()) {
                unmapped++;
                continue;
            }
            byField.computeIfAbsent(field, k -> new ArrayList<>()).add(new FullSample(field, s, i));
        }

        // Per field: car-time order (List.sort is stable, so ties keep upload order), one wire ID per canonical and
        // car time (review t71 c1 S1), newest cap kept.
        long dropped = 0;
        List<FullSample> all = new ArrayList<>();
        for (Map.Entry<String, List<FullSample>> e : byField.entrySet()) {
            List<FullSample> list = e.getValue();
            list.sort(Comparator.comparingLong(f -> f.sample.sampleTimeMs));
            list = keepWireRankWinners(list);
            e.setValue(list);
            int from = Math.max(0, list.size() - FULL_SAMPLE_CAP_PER_SIGNAL);
            dropped += from;
            for (int i = 0; i < from; i++) list.get(i).kept = false;
            all.addAll(list.subList(from, list.size()));
        }

        // Across fields, oldest first: car time, then upload order (a total order).
        all.sort(Comparator.<FullSample>comparingLong(f -> f.sample.sampleTimeMs)
                .thenComparingInt(f -> f.uploadIndex));
        int over = Math.max(0, all.size() - FULL_SAMPLE_TOTAL_CAP);
        for (int i = 0; i < over; i++) all.get(i).kept = false;
        dropped += over;
        List<FullSample> survivors = all.subList(over, all.size());

        // Byte budget. Serialized {"k1":[i1,i2],"k2":[i3]} is 1 + sum over fields (quoted key + 3)
        // + sum over items (item + 1), exact for one field or more ("{}" is 2).
        Map<String, Integer> keptPerField = new HashMap<>();
        long bytes = 1;
        for (FullSample f : survivors) {
            ObjectNode item = MAPPER.createObjectNode();
            item.put("t", f.sample.sampleTimeMs);
            item.put("v", f.sample.doubleValue);
            f.item = item;
            f.itemBytes = MAPPER.writeValueAsBytes(item).length;
            bytes += f.itemBytes + 1;
            if (keptPerField.merge(f.field, 1, Integer::sum) == 1) bytes += quotedKeyBytes(f.field) + 3;
        }
        for (int i = 0; i < survivors.size() && bytes > byteBudget; i++) {
            FullSample f = survivors.get(i);
            f.kept = false;
            dropped++;
            bytes -= f.itemBytes + 1;
            if (keptPerField.merge(f.field, -1, Integer::sum) == 0) bytes -= quotedKeyBytes(f.field) + 3;
        }

        ObjectNode samplesNode = MAPPER.createObjectNode();
        for (Map.Entry<String, List<FullSample>> e : byField.entrySet()) {
            com.fasterxml.jackson.databind.node.ArrayNode arr = null;
            for (FullSample f : e.getValue()) {
                if (!f.kept) continue;
                if (arr == null) arr = samplesNode.putArray(e.getKey());
                arr.add(f.item);
            }
        }
        if (dropped > 0) out.put("samplesDropped", dropped);
        if (unmapped > 0) out.put("samplesUnmapped", unmapped);
        out.set("samples", samplesNode);
    }

    /**
     * Review t71 c1 S1: two wire IDs emitting one canonical (the D10 remap, e.g. 67 and 196) at one car time keep
     * the scalar path's winner ({@link #wireRank}, then upload order), as {@code keptByEmitId} does; the loser is
     * left out, not counted in {@code samplesDropped} (that count is for cut bursts). Samples of one wire ID at one
     * car time all stay, in upload order. {@code sorted} is in car-time order.
     */
    private static List<FullSample> keepWireRankWinners(List<FullSample> sorted) {
        List<FullSample> out = new ArrayList<>(sorted.size());
        for (FullSample f : sorted) {
            int id = f.sample.signalId;
            int rival = -1;
            for (int j = out.size() - 1; id > 0 && j >= 0
                    && out.get(j).sample.sampleTimeMs == f.sample.sampleTimeMs; j--) {
                int other = out.get(j).sample.signalId;
                if (other > 0 && other != id && emitIdFor(other) == emitIdFor(id)) {
                    rival = j;
                    break;
                }
            }
            if (rival < 0) {
                out.add(f);
            } else {
                int emitId = emitIdFor(id);
                if (wireRank(id, emitId) < wireRank(out.get(rival).sample.signalId, emitId)) out.set(rival, f);
            }
        }
        return out;
    }

    private static int quotedKeyBytes(String key) throws IOException {
        return MAPPER.writeValueAsBytes(key).length;
    }

    /**
     * The CMS field a full sample goes under, as the scalar path names it: by ID through {@link #emitIdFor} and
     * {@link #CMS_FIELDS_BY_ID} (the D10 retired-ID remap), by name through {@link #CMS_FIELDS} only for a sample
     * with no signal ID. A complex-typed sample has none. Call after {@link #ensureCmsFieldsLoaded}.
     */
    private static String fullSampleField(com.cms.fwedecode.Sample s) {
        if (s.complexType) return null;
        if (s.signalId > 0) return CMS_FIELDS_BY_ID.get(emitIdFor(s.signalId));
        return CMS_FIELDS.get(s.signalName);
    }

    // ── UDS-DTC handling (CP5) ──────────────────────────────────────────
    //
    // FWE's ExampleUDSInterface sends UDS 0x19 subfunction 0x02
    // (reportDTCByStatusMask) responses back as a JSON envelope in a
    // STRING CapturedSignal. We parse the envelope and emit one synthetic
    // "uds_dtc" record per DTC code into the preprocessed stream.
    // MaintenanceProcessor picks these up via a new top-of-handler branch
    // and writes maintenance-alerts + dtc-history. This processor is now
    // purely a parser/normalizer — no DDB writes here.

    /**
     * Parse a DTC_INFO signal value into a list of synthetic "uds_dtc" JSON records —
     * one per DTC entry. Each record carries enough context for MaintenanceProcessor
     * to do the catalog reverse-lookup, dedup, and write both maintenance-alerts and
     * dtc-history without any additional signal parsing.
     *
     * Severity is intentionally NOT carried on the wire — MaintenanceProcessor looks it
     * up from its own catalog cache to avoid duplicating state and risking staleness.
     *
     * @param json       FWE envelope: {"DetectedDTCs":[{"DTCAndSnapshot":{"dtcCodes":[...]}}]}
     * @param signalName e.g. "Vehicle.ECU1.DTC_INFO"
     * @param tripId     may be null when no active trip is found
     * @return list of JSON strings; empty on parse error or empty envelope
     */
    private static List<String> parseDtcInfoToEvents(
            String json, String signalName, String vehicleId, String vin,
            long tsMs, String campaignSyncId, String tripId) {
        List<String> out = new ArrayList<>();
        if (json == null || json.isEmpty()) return out;
        try {
            JsonNode root = MAPPER.readTree(json);
            JsonNode detectedArr = root.path("DetectedDTCs");
            if (!detectedArr.isArray() || detectedArr.isEmpty()) {
                LOG.debug("DTC_INFO for {} had no DetectedDTCs array", CampaignSchemeValidator.sanitize(vehicleId != null ? vehicleId : ""));
                return out;
            }
            for (JsonNode dtcGroup : detectedArr) {
                JsonNode codesArr = dtcGroup.path("DTCAndSnapshot").path("dtcCodes");
                if (!codesArr.isArray()) continue;
                for (JsonNode codeNode : codesArr) {
                    String rawDtc = codeNode.path("DTC").asText("");
                    if (rawDtc.isEmpty()) continue;
                    String code = decodeDtcFromHex(rawDtc);
                    if (code == null) {
                        LOG.warn("DTC decode failed for raw={} signal={}", CampaignSchemeValidator.sanitize(rawDtc != null ? rawDtc : ""), signalName);
                        code = rawDtc; // keep raw form rather than drop
                    }
                    // system tag from DTC prefix
                    String system;
                    switch (code.charAt(0)) {
                        case 'P': system = "POWERTRAIN"; break;
                        case 'C': system = "CHASSIS"; break;
                        case 'B': system = "BODY"; break;
                        case 'U': system = "COMMUNICATION"; break;
                        default:  system = "UNKNOWN"; break;
                    }
                    ObjectNode rec = MAPPER.createObjectNode();
                    rec.put("record_kind",  "uds_dtc");
                    rec.put("source",       "fleetwise");
                    rec.put("vehicleId",    vehicleId != null ? vehicleId : "unknown");
                    rec.put("vin",          vin != null ? vin : "");
                    rec.put("timestamp",    tsMs);
                    if (tripId != null) rec.put("tripId", tripId);
                    rec.put("dtc_code",     code);
                    rec.put("system",       system);
                    rec.put("signal_name",  signalName);
                    if (campaignSyncId != null && !campaignSyncId.isEmpty()) {
                        rec.put("campaignSyncId", campaignSyncId);
                    }
                    out.add(MAPPER.writeValueAsString(rec));
                }
            }
        } catch (Exception e) {
            LOG.warn("parseDtcInfoToEvents failed for {} (json len={}): {}",
                    CampaignSchemeValidator.sanitize(vehicleId != null ? vehicleId : ""), json == null ? 0 : json.length(), CampaignSchemeValidator.sanitize(e.getMessage() != null ? e.getMessage() : ""));
        }
        return out;
    }

    /** Convert FWE's hex-string DTC representation ("523400") to the human-readable
     * SAE J2012 form ("C1234"). Inverse of the encoding in uds_dtc_responder.py.
     *
     * Encoding (ISO 14229-1 Annex D):
     *   byte0 bits 7-6 = category (00=P, 01=C, 10=B, 11=U)
     *   byte0 bits 5-4 = 2nd char (0-3 for standard DTCs)
     *   byte0 bits 3-0 = 3rd hex digit
     *   byte1 bits 7-4 = 4th hex digit
     *   byte1 bits 3-0 = 5th hex digit
     *   byte2 = 0 (reserved in 5-char form)
     *
     * Input: 6 hex chars like "523400" (or case variants).
     * Output: 5-char SAE code like "C1234", or null if input is malformed.
     */
    private static String decodeDtcFromHex(String hexDtc) {
        if (hexDtc == null || hexDtc.length() != 6) return null;
        try {
            int b0 = Integer.parseInt(hexDtc.substring(0, 2), 16);
            int b1 = Integer.parseInt(hexDtc.substring(2, 4), 16);
            // byte2 (hexDtc[4:6]) is ignored — always 0 for 5-char codes
            char category;
            switch ((b0 >> 6) & 0x3) {
                case 0: category = 'P'; break;
                case 1: category = 'C'; break;
                case 2: category = 'B'; break;
                case 3: category = 'U'; break;
                default: return null; // unreachable but keeps compiler happy
            }
            int c2 = (b0 >> 4) & 0x3;
            int c3 = b0 & 0xF;
            int c4 = (b1 >> 4) & 0xF;
            int c5 = b1 & 0xF;
            return String.format("%c%X%X%X%X", category, c2, c3, c4, c5);
        } catch (NumberFormatException e) {
            return null;
        }
    }

    // ── DDB lookups — CMS field mapping and trip resolution ──────────────────
    // Signal name and vehicle ID lookups are delegated to DdbSignalNameResolver and
    // DdbVehicleIdResolver (spec F7.1b W3). The old loadSignalNames / VIN cache
    // are removed; the five old static maps (MANIFEST_SIGNALS, VIN_CACHE,
    // EMPTY_LOAD_ATTEMPT, FALLBACK_AT, CMS_FIELDS) are replaced by the two resolver
    // instances plus CMS_FIELDS above.

    private static void ensureCmsFieldsLoaded(String vehiclesTable, String region) {
        if (cmsFieldsLoaded) return;
        synchronized (CMS_FIELDS) {
            if (cmsFieldsLoaded) return;
            try {
                String catalogTable = vehiclesTable.replace("-storage-vehicles", "-signal-catalog");
                Map<String, AttributeValue> lastKey = null;
                // Track IDs that have an alias-row entry (alias row wins over non-alias for same ID).
                // Explicit rather than relying on scan order ("last put wins").
                Set<Integer> aliasRowIds = new HashSet<>();
                // D10: the field emitted for an ID is its row's emit_json_field when any row of
                // the ID carries one (the canonical primary of a merged ID); it overrides the
                // alias rule above after the scan, so the result does not depend on scan order.
                Map<Integer, String> emitFieldById = new HashMap<>();
                // The same for the name-keyed map: alias rows share their canonical's vss_path, so the
                // emit row's path → emit field overrides whichever row the scan stored last.
                Map<String, String> emitFieldByPath = new HashMap<>();
                do {
                    ScanRequest.Builder req = ScanRequest.builder()
                            .tableName(catalogTable)
                            .filterExpression("attribute_exists(json_field) AND attribute_exists(signal_id)")
                            .projectionExpression("signal_id, vss_path, json_field, alias_of_signal_id, emit_json_field");
                    if (lastKey != null) req.exclusiveStartKey(lastKey);
                    ScanResponse resp = getDdb(region).scan(req.build());
                    for (Map<String, AttributeValue> item : resp.items()) {
                        AttributeValue sigIdAttr = item.get("signal_id");
                        if (sigIdAttr == null) continue; // defensive: DDB filter not applied by test fakes
                        int signalId = Integer.parseInt(sigIdAttr.n());
                        String jsonField = item.get("json_field").s();
                        boolean hasAlias = item.containsKey("alias_of_signal_id");
                        if (!hasAlias) CATALOG_PRIMARY_IDS.add(signalId);
                        // Alias-row precedence rule (spec D8): alias rows always win;
                        // non-alias rows only win if no alias row has been stored yet for this ID.
                        if (hasAlias) {
                            CMS_FIELDS_BY_ID.put(signalId, jsonField);
                            aliasRowIds.add(signalId);
                        } else if (!aliasRowIds.contains(signalId)) {
                            CMS_FIELDS_BY_ID.put(signalId, jsonField);
                        }
                        AttributeValue emitAttr = item.get("emit_json_field");
                        if (emitAttr != null && emitAttr.s() != null && !emitAttr.s().isEmpty()) {
                            emitFieldById.put(signalId, emitAttr.s());
                            AttributeValue emitPath = item.get("vss_path");
                            if (emitPath != null && emitPath.s() != null) {
                                emitFieldByPath.put(emitPath.s(), emitAttr.s());
                            }
                        }
                        // Keep string-keyed fallback map for name-snapshot (signalId == 0) path.
                        AttributeValue vssPathAttr = item.get("vss_path");
                        if (vssPathAttr != null) {
                            CMS_FIELDS.put(vssPathAttr.s(), jsonField);
                        }
                    }
                    lastKey = resp.hasLastEvaluatedKey() ? resp.lastEvaluatedKey() : null;
                } while (lastKey != null);
                CMS_FIELDS_BY_ID.putAll(emitFieldById);
                CMS_FIELDS.putAll(emitFieldByPath);
                addOldNameAliases(CMS_FIELDS);
                LOG.warn("CMS field mapping loaded: {} ID entries, {} name entries",
                        CMS_FIELDS_BY_ID.size(), CMS_FIELDS.size());
            } catch (Exception e) {
                LOG.warn("CMS field mapping failed, using defaults: {}",
                        CampaignSchemeValidator.sanitize(e.getMessage() != null ? e.getMessage() : ""));
                CMS_FIELDS.putAll(CMS_FIELDS_DEFAULTS);
                addOldNameAliases(CMS_FIELDS);
                CMS_FIELDS_BY_ID.putAll(CMS_FIELDS_DEFAULTS_BY_ID);
                // Degraded mode: the defaults are keyed by canonicals, so retired IDs remap.
                catalogDegraded = true;
            }
            cmsFieldsLoaded = true;
        }
    }

    private static String resolveActiveTrip(String vehicleId, String tripsTable, String region) {
        TripCacheEntry entry = TRIP_CACHE.get(vehicleId);
        if (entry != null && !entry.isExpired()) return entry.tripId;

        try {
            ScanResponse resp = getDdb(region).scan(ScanRequest.builder()
                    .tableName(tripsTable)
                    .filterExpression("vehicleId = :v AND #s = :s")
                    .expressionAttributeNames(Map.of("#s", "status"))
                    .expressionAttributeValues(Map.of(
                            ":v", AttributeValue.builder().s(vehicleId).build(),
                            ":s", AttributeValue.builder().s("ACTIVE").build()))
                    .projectionExpression("tripId").build());
            String tripId = resp.items().isEmpty() ? null : resp.items().get(0).get("tripId").s();
            TRIP_CACHE.put(vehicleId, new TripCacheEntry(tripId));
            return tripId;
        } catch (Exception e) {
            LOG.warn("Trip lookup failed for {}: {}", CampaignSchemeValidator.sanitize(vehicleId != null ? vehicleId : ""), CampaignSchemeValidator.sanitize(e.getMessage() != null ? e.getMessage() : ""));
            return entry != null ? entry.tripId : null;
        }
    }

    /**
     * Committed offsets, latest when the group has none (CMS issue
     * 2026-10-05-flink-replay-resurrects-remote-clears). With earliest(), every restart (all
     * starts use SKIP_RESTORE_FROM_SNAPSHOT) re-emitted the whole retained fw-telemetry-raw
     * topic downstream as new records: old UDS polls re-raised cleared DTCs and re-fired
     * maintenance alerts. The source commits its offsets on each completed checkpoint.
     */
    static OffsetsInitializer fwStartingOffsets() {
        return OffsetsInitializer.committedOffsets(OffsetResetStrategy.LATEST);
    }

    private static ParameterTool loadApplicationParameters(String[] args, StreamExecutionEnvironment env) throws IOException {
        if (env instanceof LocalStreamEnvironment) return ParameterTool.fromArgs(args);
        Map<String, Properties> props = KinesisAnalyticsRuntime.getApplicationProperties();
        Properties p = props.get("consumer.config.0");
        if (p == null) throw new RuntimeException("consumer.config.0 not found");
        Map<String, String> map = new HashMap<>();
        p.forEach((k, v) -> map.put((String) k, (String) v));
        return ParameterTool.fromMap(map);
    }

    /**
     * Return a required Flink app property, throwing if it is missing or blank.
     * Used for table-name properties where a silent cms-prod-* fallback would
     * cross environments and corrupt output (see issues/2026-06-11-fw-telemetry-
     * decoder-table-prod-default).
     */
    private static String requireParam(ParameterTool params, String key) {
        String v = params.get(key);
        if (v == null || v.trim().isEmpty()) {
            throw new IllegalStateException("Required Flink app property '" + key
                + "' is missing/empty. Refusing to start rather than fall back to a "
                + "cms-prod-* default. Set it in deployment/stacks/flink_stack.py.");
        }
        return v;
    }

    // ── D6a: late-upload detection ────────────────────────────────────────────
    //
    // 2a's postTriggerCollectionDuration cap (CampaignSchemeValidator on
    // wip/fwe-campaign-expressiveness): 600,000 ms. The late-upload threshold
    // must stay above this cap plus 5 minutes (300,000 ms) so a live condition-
    // campaign upload is never wrongly diverted (spec D6a parity assertion in
    // FWTelemetryProcessorLateUploadTest).
    static final long POST_TRIGGER_COLLECTION_DURATION_MAX_MS = 600_000L;

    /**
     * Default late-upload threshold in seconds.  Used as the default for the
     * {@code late.upload.threshold.seconds} app property in {@code main()}.  Named so
     * that the parity test can read it and verify it is ≥
     * {@link #POST_TRIGGER_COLLECTION_DURATION_MAX_MS} / 1000 + 300.  Mutant F-M4:
     * change to 60 → parity test fails.
     */
    static final int LATE_UPLOAD_THRESHOLD_DEFAULT_SECONDS = 900;

    /**
     * Register the per-stage {@code LateUploadsDiverted} counter under the
     * {@code kinesisanalytics} metric group, matching the pattern used by
     * {@link TelemetryDataProcessor#registerUnknownCampaignCounter}. Managed Flink exports
     * only metrics under that group to CloudWatch.
     */
    static Counter registerLateUploadsCounter(MetricGroup root) {
        return root.addGroup("kinesisanalytics").counter("LateUploadsDiverted");
    }

    /**
     * Flink operator that decodes FWE telemetry and routes late uploads (spec D6a).
     *
     * <p>An upload is <em>late</em> when
     * {@code receivedTimeMs − collectionEventTimeMs > lateUploadThresholdMs}. Late
     * uploads are dropped from {@code cms-telemetry-preprocessed} (no telemetry record,
     * no {@code uds_dtc} records), counted in {@link #lateUploadsDiverted}, and logged
     * at WARN with a sanitised VIN, campaign, event time and lag.
     *
     * <p>The threshold comes from app property {@code late.upload.threshold.seconds}
     * (set by {@code flink_stack.py} from {@code deployment/config/fwe_lake.yaml}
     * key {@code late_upload_threshold_seconds}). Default 900 s. Parity:
     * threshold ≥ {@link FWTelemetryProcessor#POST_TRIGGER_COLLECTION_DURATION_MAX_MS} + 300 000 ms
     * so a live condition-campaign upload is never wrongly diverted.
     *
     * <p>spec: 2026-12-01-fwe-every-sample-stored T7.2 D6a
     */
    static final class FWDecodeFunction extends RichFlatMapFunction<String, String> {
        private static final long serialVersionUID = 1L;

        private final String vehiclesTable;
        private final String decoderTable;
        private final String region;
        final long lateUploadThresholdMs;  // package-private for test injection

        /** Registered in {@link #open}; package-private so tests can inject a {@link org.apache.flink.metrics.SimpleCounter}. */
        transient Counter lateUploadsDiverted;

        FWDecodeFunction(String vehiclesTable, String decoderTable, String region,
                         long lateUploadThresholdMs) {
            this.vehiclesTable       = vehiclesTable;
            this.decoderTable        = decoderTable;
            this.region              = region;
            this.lateUploadThresholdMs = lateUploadThresholdMs;
        }

        @Override
        public void open(Configuration parameters) {
            lateUploadsDiverted = registerLateUploadsCounter(getRuntimeContext().getMetricGroup());
        }

        @Override
        public void flatMap(String raw, Collector<String> out) throws Exception {
            // Decode first to read collectionEventTimeMs for the late check.
            // ensureResolvers is a cheap no-op after the first call.
            ensureResolvers(decoderTable, vehiclesTable, region);
            com.cms.fwedecode.DecodedUpload upload;
            try {
                upload = fweDecoder.decode(raw);
            } catch (Throwable e) {
                RECORDS_FAILED.incrementAndGet();
                String preview = raw != null && raw.length() > 200 ? raw.substring(0, 200) + "..." : raw;
                LOG.warn("FW decode failed: {} - {} | input: {}", e.getClass().getSimpleName(), CampaignSchemeValidator.sanitize(e.getMessage() != null ? e.getMessage() : ""), CampaignSchemeValidator.sanitize(preview != null ? preview : ""));
                return; // emit nothing
            }

            // D6a: check only on successful decodes (failures are dropped by decodeFWTelemetry).
            // An unset collectionEventTimeMs (0) means the proto carried no event time
            // (empty VehicleData such as golden cases 14 and 24); treat as not late so
            // these records are always forwarded to the preprocessed topic.
            if (upload.failureReason == null && upload.collectionEventTimeMs != 0) {
                long lag = upload.receivedTimeMs - upload.collectionEventTimeMs;
                if (lag > lateUploadThresholdMs) {
                    if (lateUploadsDiverted != null) lateUploadsDiverted.inc();
                    LOG.warn("Late upload diverted: vin={} campaign={} eventTime={} lagMs={}",
                            CampaignSchemeValidator.sanitize(upload.vin != null ? upload.vin : ""),
                            CampaignSchemeValidator.sanitize(
                                    SyncIds.baseName(upload.campaignSyncId)),
                            upload.collectionEventTimeMs, lag);
                    return; // emit nothing — no telemetry record, no uds_dtc records
                }
            }

            // Not late (or decode failure): pass the already-decoded upload into the
            // decode path to avoid a second fweDecoder.decode call and duplicate WARNs.
            for (String s : decodeFWTelemetry(upload, raw, vehiclesTable, decoderTable, region)) {
                if (s != null) out.collect(s);
            }
        }
    }

    private static class TripCacheEntry {
        final String tripId;
        final long createdAt;
        TripCacheEntry(String tripId) { this.tripId = tripId; this.createdAt = System.currentTimeMillis(); }
        boolean isExpired() { return System.currentTimeMillis() - createdAt > TRIP_CACHE_TTL_MS; }
    }
}
