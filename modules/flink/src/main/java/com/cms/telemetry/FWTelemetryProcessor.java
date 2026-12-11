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

    private static volatile DynamoDbClient ddb;
    private static final AtomicLong RECORDS_DECODED = new AtomicLong();
    private static final AtomicLong RECORDS_FAILED = new AtomicLong();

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
    private static final Map<String, String> CMS_FIELDS = new ConcurrentHashMap<>();
    private static volatile boolean cmsFieldsLoaded = false;

    private static final Map<String, String> CMS_FIELDS_DEFAULTS = Map.ofEntries(
        Map.entry("Vehicle.Speed", "speed"),
        Map.entry("Vehicle.Powertrain.Engine.RPM", "engineRPM"),
        Map.entry("Vehicle.Powertrain.Engine.Temperature", "engineTemp"),
        Map.entry("Vehicle.Powertrain.Engine.CoolantTemp", "engineTemp"),
        Map.entry("Vehicle.Powertrain.FuelLevel", "fuelLevel"),
        Map.entry("Vehicle.Powertrain.IgnitionOn", "ignitionOn"),
        Map.entry("Vehicle.Powertrain.Odometer", "odometer"),
        Map.entry("Vehicle.CurrentLocation.Latitude", "lat"),
        Map.entry("Vehicle.CurrentLocation.Longitude", "lng")
    );

    /** Package-private: inject a DynamoDB client for unit tests and clear per-call caches. */
    /** Test hook: {@code [recordsDecoded, recordsFailed]} so far. */
    static long[] recordCountersForTest() {
        return new long[] {RECORDS_DECODED.get(), RECORDS_FAILED.get()};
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
            for (com.cms.fwedecode.Sample sample : upload.samples) {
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
            for (Map.Entry<String, Double> e : namedSignals.entrySet()) {
                String cmsField = CMS_FIELDS.get(e.getKey());
                if (cmsField != null) {
                    if ("ignitionOn".equals(cmsField)) out.put(cmsField, e.getValue() > 0.5);
                    else out.put(cmsField, e.getValue());
                    // D6: CMS-field alias carries the same sample time as its source signal.
                    signalTimesNode.put(cmsField, bestSamples.get(e.getKey()).sampleTimeMs);
                }
            }

            // D6: vehicleTime = largest sample time in this record.
            // Omit vehicleTime / signalTimes when the record has no samples (!bestSamples.isEmpty()):
            // T8.3's main_api fallback uses vehicleTime absence as a sentinel for "no samples".
            // Golden cases 14 and 24 (empty VehicleData) must not carry these fields.
            if (!bestSamples.isEmpty()) {
                out.put("vehicleTime", vehicleTime);
                out.set("signalTimes", signalTimesNode);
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
                do {
                    ScanRequest.Builder req = ScanRequest.builder()
                            .tableName(catalogTable)
                            .filterExpression("attribute_exists(json_field) AND attribute_exists(vss_path)")
                            .projectionExpression("vss_path, json_field");
                    if (lastKey != null) req.exclusiveStartKey(lastKey);
                    ScanResponse resp = getDdb(region).scan(req.build());
                    for (Map<String, AttributeValue> item : resp.items())
                        CMS_FIELDS.put(item.get("vss_path").s(), item.get("json_field").s());
                    lastKey = resp.hasLastEvaluatedKey() ? resp.lastEvaluatedKey() : null;
                } while (lastKey != null);
                LOG.warn("CMS field mapping loaded: {} entries", CMS_FIELDS.size());
            } catch (Exception e) {
                LOG.warn("CMS field mapping failed, using defaults: {}", CampaignSchemeValidator.sanitize(e.getMessage() != null ? e.getMessage() : ""));
                CMS_FIELDS.putAll(CMS_FIELDS_DEFAULTS);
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
