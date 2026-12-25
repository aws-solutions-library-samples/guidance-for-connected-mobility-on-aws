package com.cms.fwelakewriter;

import com.amazonaws.services.kinesisanalytics.runtime.KinesisAnalyticsRuntime;
import com.cms.fwedecode.DecodedUpload;
import com.cms.fwedecode.DdbSignalNameResolver;
import com.cms.fwedecode.DdbVehicleIdResolver;
import com.cms.fwedecode.FweUploadDecoder;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.util.HashSet;
import java.util.Set;
import org.apache.flink.api.common.eventtime.WatermarkStrategy;
import org.apache.flink.api.common.functions.RichMapFunction;
import org.apache.flink.metrics.Counter;
import org.apache.flink.api.common.serialization.SimpleStringSchema;
import org.apache.flink.api.common.typeinfo.TypeInformation;
import org.apache.flink.configuration.Configuration;
import org.apache.flink.connector.kafka.source.KafkaSource;
import org.apache.flink.connector.kafka.source.enumerator.initializer.OffsetsInitializer;
import org.apache.flink.streaming.api.datastream.DataStream;
import org.apache.flink.streaming.api.datastream.SingleOutputStreamOperator;
import org.apache.flink.streaming.api.environment.StreamExecutionEnvironment;
import org.apache.flink.streaming.api.functions.ProcessFunction;
import org.apache.flink.table.data.GenericRowData;
import org.apache.flink.table.data.RowData;
import org.apache.flink.util.Collector;
import org.apache.flink.util.OutputTag;
import org.apache.iceberg.catalog.TableIdentifier;
import org.apache.iceberg.flink.CatalogLoader;
import org.apache.iceberg.flink.TableLoader;
import org.apache.iceberg.flink.sink.FlinkSink;
import org.apache.kafka.clients.consumer.OffsetResetStrategy;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import java.io.IOException;
import java.io.Serializable;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Properties;
import java.util.stream.Collectors;

/**
 * Flink 1.20 lake-writer job: decodes {@code fw-telemetry-raw} Kafka messages, deduplicates
 * uploads by VIN+content-hash, routes samples to three Iceberg tables, and counts
 * complex-typed skips via a {@code kinesisanalytics} metric.
 *
 * <h3>Pipeline topology</h3>
 * <pre>
 *   KafkaSource (fw-telemetry-raw)
 *     → [fwe-decode]        MapFunction: JSON → DecodedUpload (catch Throwable → failed upload)
 *     → [upload-deduplicator] KeyedProcessFunction keyed by VIN, 2-h TTL content-hash dedup
 *     → [sample-rows]       ProcessFunction: DecodedUpload → signal_rows + side(location, errors)
 *     → [iceberg-signal*]   FlinkSink → signal_samples
 *     → [iceberg-location*] FlinkSink → location_samples  (side output)
 *     → [iceberg-errors*]   FlinkSink → sample_errors      (side output)
 * </pre>
 *
 * <p>All stateful operators and sinks carry explicit UIDs for stable state restore (spec D2).
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T7.1c / F10.1
 *
 * <p>Mutation log (testing.md § "Mutation testing at the green boundary"):
 * <pre>
 * M-DECODE-CATCH (W-M5: catch (Throwable) replaced by catch (Exception)):
 *   Change: "catch (Throwable t)" → "catch (Exception t)" in DecodeFunction.map()
 *   → test_decode_throwable_produces_error_row FAIL ✓ caught
 *     (OutOfMemoryError is not an Exception; the mutant re-throws it, test fails)
 *   Mutation tried and confirmed: reverted before commit (F11.2).
 *
 * M-SOURCE-UID (W-M2 / W-M2b: Kafka source uid removed or starting offsets changed):
 *   W-M2a: committedOffsets(EARLIEST) → OffsetsInitializer.latest()
 *   → test_kafka_source_starts_from_committed_offsets_fallback_earliest FAIL ✓ caught
 *     (init.getAutoOffsetResetStrategy() returns LATEST, not EARLIEST)
 *   W-M2b: .uid("kafka-fw-telemetry-raw") removed from sourceStream()
 *   → test_every_pipeline_operator_has_user_uid FAIL ✓ caught
 *     (source Transformation.getUid() is null; added to missingUid list)
 *   Note: before F12.2 (refactor to sourceStream()), W-M2b survived because main()
 *   built its own source inline; the UID test built a separate source and had its
 *   own .uid() call. After the refactor both call sourceStream(), so removing the
 *   .uid() there fails the UID test.
 *   Mutations tried and confirmed: reverted before commit (F11.2 / F12.2).
 *
 * M-DEDUP-MISSING (UploadDeduplicator removed from pipeline):
 *   Change: dedupStream = decoded (skip keyBy + UploadDeduplicator)
 *   → test_fixture_twice_still_11727_rows FAIL ✓ caught
 *     (second batch adds 11727 more rows; total 23454 ≠ 11727)
 *
 * M-TABLE-CHECK (TableCheck removed from buildPipeline):
 *   Change: removed the three checkTable() calls
 *   → test_table_check_runs_at_startup FAIL ✓ caught
 *     (the test creates a table with wrong schema; without the check, job starts instead of failing fast)
 *
 * M-UID (uid("upload-deduplicator") removed):
 *   Change: remove .uid("upload-deduplicator") from the dedup operator
 *   → test_every_pipeline_operator_has_user_uid FAIL ✓ caught
 *     (UploadDeduplicator StreamNode.getUserHash() is null; assertNotNull fails)
 * </pre>
 */
public final class FweSampleLakeWriter {

    private static final Logger LOG = LoggerFactory.getLogger(FweSampleLakeWriter.class);

    // ── Side-output tags ──────────────────────────────────────────────────────

    /** Side output for location_samples rows from {@link SampleRowsFunction}. */
    static final OutputTag<RowData> LOCATION_TAG =
            new OutputTag<RowData>("location-rows", TypeInformation.of(RowData.class)) {};

    /** Side output for sample_errors rows from {@link SampleRowsFunction}. */
    static final OutputTag<RowData> ERROR_TAG =
            new OutputTag<RowData>("error-rows", TypeInformation.of(RowData.class)) {};

    /** Side output for active_dtc_snapshots rows from {@link SampleRowsFunction} (T5.2). */
    static final OutputTag<RowData> DTC_TAG =
            new OutputTag<RowData>("dtc-rows", TypeInformation.of(RowData.class)) {};

    // ── Schema constants (spec D3 / handler.py _SAMPLE_COLUMNS / _ERROR_COLUMNS) ──

    /**
     * Expected column specs for {@code signal_samples} and {@code location_samples}.
     * Column order matches {@code _SAMPLE_COLUMNS} in
     * {@code services/fwe_lake/table_creator/handler.py} exactly (position-sensitive).
     */
    static final List<TableCheck.ColumnSpec> SIGNAL_COLS = Collections.unmodifiableList(
            Arrays.asList(
                    new TableCheck.ColumnSpec("vehicle_id",            "string",      false),
                    new TableCheck.ColumnSpec("vin",                   "string",      false),
                    new TableCheck.ColumnSpec("signal_id",             "int",         false),
                    new TableCheck.ColumnSpec("signal_name",           "string",      false),
                    new TableCheck.ColumnSpec("value_double",          "double",      false),
                    new TableCheck.ColumnSpec("value_string",          "string",      false),
                    new TableCheck.ColumnSpec("sample_time",           "timestamptz", false),
                    new TableCheck.ColumnSpec("collection_event_time", "timestamptz", false),
                    new TableCheck.ColumnSpec("received_time",         "timestamptz", false),
                    new TableCheck.ColumnSpec("collection_event_id",   "long",        false),
                    new TableCheck.ColumnSpec("campaign_sync_id",      "string",      false),
                    new TableCheck.ColumnSpec("campaign_name",         "string",      false),
                    new TableCheck.ColumnSpec("decoder_sync_id",       "string",      false),
                    new TableCheck.ColumnSpec("writer_version",        "string",      false)
            )
    );

    /**
     * Expected column specs for {@code sample_errors}: same 14 as {@link #SIGNAL_COLS}
     * plus {@code error_reason}.
     */
    static final List<TableCheck.ColumnSpec> ERROR_COLS;
    static {
        List<TableCheck.ColumnSpec> err = new ArrayList<>(SIGNAL_COLS);
        err.add(new TableCheck.ColumnSpec("error_reason", "string", false));
        ERROR_COLS = Collections.unmodifiableList(err);
    }

    /** Partition spec for signal_samples / location_samples: day(sample_time). */
    static final List<TableCheck.PartitionFieldSpec> SIGNAL_PART = Collections.singletonList(
            new TableCheck.PartitionFieldSpec("sample_time", "day")
    );

    /** Partition spec for sample_errors: day(received_time). */
    static final List<TableCheck.PartitionFieldSpec> ERROR_PART = Collections.singletonList(
            new TableCheck.PartitionFieldSpec("received_time", "day")
    );

    /**
     * Expected column specs for {@code active_dtc_snapshots} (9 columns, T5.2).
     * Column order matches {@code _DTC_COLUMNS} in
     * {@code services/fwe_lake/table_creator/handler.py} exactly (position-sensitive).
     */
    static final List<TableCheck.ColumnSpec> DTC_COLS = Collections.unmodifiableList(
            Arrays.asList(
                    new TableCheck.ColumnSpec("vehicle_id",        "string",      false),
                    new TableCheck.ColumnSpec("vin",               "string",      false),
                    new TableCheck.ColumnSpec("snapshot_time",     "timestamptz", false),
                    new TableCheck.ColumnSpec("received_time",     "timestamptz", false),
                    new TableCheck.ColumnSpec("active_dtc_codes",  "list<string>", false),
                    new TableCheck.ColumnSpec("campaign_sync_id",  "string",      false),
                    new TableCheck.ColumnSpec("campaign_name",     "string",      false),
                    new TableCheck.ColumnSpec("decoder_sync_id",   "string",      false),
                    new TableCheck.ColumnSpec("writer_version",    "string",      false)
            )
    );

    /** Partition spec for active_dtc_snapshots: day(snapshot_time). */
    static final List<TableCheck.PartitionFieldSpec> DTC_PART = Collections.singletonList(
            new TableCheck.PartitionFieldSpec("snapshot_time", "day")
    );

    // ══════════════════════════════════════════════════════════════════════════
    // ── Settings ──────────────────────────────────────────────────────────────
    // ══════════════════════════════════════════════════════════════════════════

    /**
     * Application settings read from Kinesis Analytics application properties
     * group {@code "FweLakeWriter"}.
     *
     * <p>Fails fast ({@link IllegalArgumentException}) on any missing or invalid key.
     * All validation happens in the constructor so the job halts at startup, not mid-stream.
     *
     * <h3>Keys</h3>
     * <ul>
     *   <li>{@code bootstrap.servers}  — Kafka broker list</li>
     *   <li>{@code sasl.*}, {@code security.*} — SASL/TLS properties forwarded to Kafka source</li>
     *   <li>{@code input.topic}        — Kafka topic to consume</li>
     *   <li>{@code group.id}           — Kafka consumer group</li>
     *   <li>{@code glue.database}      — Glue/Iceberg database name</li>
     *   <li>{@code warehouse}          — Iceberg warehouse S3 URI</li>
     *   <li>{@code decoder.table}      — DynamoDB table for signal-name lookups</li>
     *   <li>{@code vehicles.table}     — DynamoDB table for VIN→vehicleId lookups</li>
     *   <li>{@code location.prefixes}  — comma-separated signal-name prefixes → location_samples</li>
     *   <li>{@code plausibility.max.age.seconds}   — max sample age in seconds (1–730 days)</li>
     *   <li>{@code plausibility.max.ahead.seconds} — max sample lead in seconds (1–3600)</li>
     *   <li>{@code retired.ids.remap}  — optional {@code true}/{@code false} (default false): map retired
     *       signal IDs to canonicals (spec D10), on from the restart after VSS 6.1 D7 step 3</li>
     * </ul>
     */
    public static final class Settings implements java.io.Serializable {

        private static final long serialVersionUID = 1L;

        public final String bootstrapServers;
        /** Full Kafka properties: bootstrap.servers + SASL/security keys forwarded from props. */
        public final Properties kafkaProperties;
        public final String inputTopic;
        public final String groupId;
        public final String glueDatabase;
        public final String warehouse;
        public final String decoderTable;
        public final String vehiclesTable;
        public final List<String> locationPrefixes;
        /**
         * Integer signal IDs whose samples are always routed to location_samples,
         * regardless of the resolved signal name (spec D8 fail-safe for renamed signals).
         * Empty Set is allowed; it disables ID-based routing and falls back to prefix-only.
         * Read from optional property {@code location.signal.ids} (comma-separated integers).
         */
        public final Set<Integer> locationSignalIds;
        public final long plausibilityMaxAgeSec;
        public final long plausibilityMaxAheadSec;
        /**
         * Retired-ID remap (spec D10; review g3d2 W1), optional property {@code retired.ids.remap}: {@code true}
         * or {@code false}, default false. Turned on at the restart after VSS 6.1 D7 step 3.
         */
        public final boolean retiredIdsRemap;

        public Settings(Properties props) {
            this.bootstrapServers       = req(props, "bootstrap.servers");
            // F11.2: require SASL/security keys — without them the source connects in
            // plaintext and fails at Kafka authentication runtime (review suggestion §Settings).
            req(props, "security.protocol");
            req(props, "sasl.mechanism");
            req(props, "sasl.jaas.config");
            req(props, "sasl.client.callback.handler.class");
            this.inputTopic             = req(props, "input.topic");
            this.groupId                = req(props, "group.id");
            this.glueDatabase           = req(props, "glue.database");
            this.warehouse              = req(props, "warehouse");
            this.decoderTable           = req(props, "decoder.table");
            this.vehiclesTable          = req(props, "vehicles.table");
            this.plausibilityMaxAgeSec  = reqLong(props, "plausibility.max.age.seconds",
                    1L, Plausibility.MAX_AGE_SECONDS_LIMIT);
            this.plausibilityMaxAheadSec = reqLong(props, "plausibility.max.ahead.seconds",
                    1L, Plausibility.MAX_AHEAD_SECONDS_LIMIT);

            String prefixStr = req(props, "location.prefixes");
            List<String> prefixes = Arrays.stream(prefixStr.split(","))
                    .map(String::trim)
                    .filter(s -> !s.isEmpty())
                    .collect(Collectors.toList());
            if (prefixes.isEmpty()) {
                throw new IllegalArgumentException(
                        "Required property 'location.prefixes' is empty after splitting on ','");
            }
            this.locationPrefixes = Collections.unmodifiableList(prefixes);

            // ── location.signal.ids (optional, spec D8 fail-safe) ──────────────
            // Empty/absent → empty Set; ID routing is disabled; prefix-only remains.
            this.locationSignalIds = optCsvIntSet(props, "location.signal.ids");

            // ── retired.ids.remap (optional, default false) ────────────────────
            this.retiredIdsRemap = optBool(props, "retired.ids.remap");

            // Build Kafka properties: bootstrap.servers + all sasl.* and security.* keys.
            Properties kafka = new Properties();
            kafka.setProperty("bootstrap.servers", this.bootstrapServers);
            for (String key : props.stringPropertyNames()) {
                if (key.startsWith("sasl.") || key.startsWith("security.")) {
                    kafka.setProperty(key, props.getProperty(key));
                }
            }
            this.kafkaProperties = kafka;
        }

        private static String req(Properties p, String key) {
            String v = p.getProperty(key);
            if (v == null || v.isBlank()) {
                throw new IllegalArgumentException(
                        "FweLakeWriter: missing or blank required property '" + key + "'");
            }
            return v.trim();
        }

        private static long reqLong(Properties p, String key, long min, long max) {
            String s = req(p, key);
            long v;
            try {
                v = Long.parseLong(s.trim());
            } catch (NumberFormatException e) {
                throw new IllegalArgumentException(
                        "FweLakeWriter: property '" + key + "' is not a valid long: '" + s + "'");
            }
            if (v < min || v > max) {
                throw new IllegalArgumentException(
                        "FweLakeWriter: property '" + key + "' value " + v
                        + " out of range [" + min + ", " + max + "]");
            }
            return v;
        }

        /**
         * Reads an optional boolean ({@code true}/{@code false}, case-insensitive); absent or blank → false.
         *
         * @throws IllegalArgumentException for any other value (a typo must not silently mean false)
         */
        private static boolean optBool(Properties p, String key) {
            String v = p.getProperty(key, "").trim();
            if (v.isEmpty() || v.equalsIgnoreCase("false")) return false;
            if (v.equalsIgnoreCase("true")) return true;
            throw new IllegalArgumentException(
                    "FweLakeWriter: property '" + key + "' must be 'true' or 'false', got '" + v + "'");
        }

        /**
         * Reads an optional comma-separated list of integers from {@code props}.
         * Returns an empty immutable Set when the property is absent or blank.
         *
         * @throws IllegalArgumentException if any token in the value cannot be parsed
         *                                  as an integer (mis-configuration guard).
         */
        private static Set<Integer> optCsvIntSet(Properties p, String key) {
            String v = p.getProperty(key, "").trim();
            if (v.isEmpty()) {
                return Set.of();
            }
            Set<Integer> result = new HashSet<>();
            for (String token : v.split(",")) {
                String t = token.trim();
                if (t.isEmpty()) continue;
                try {
                    result.add(Integer.parseInt(t));
                } catch (NumberFormatException e) {
                    throw new IllegalArgumentException(
                            "FweLakeWriter: property '" + key
                            + "' contains non-integer token '" + t + "'");
                }
            }
            return Collections.unmodifiableSet(result);
        }
    }

    // ══════════════════════════════════════════════════════════════════════════
    // ── Decoder factory ───────────────────────────────────────────────────────
    // ══════════════════════════════════════════════════════════════════════════

    /**
     * Creates an {@link FweUploadDecoder} from application settings.
     * Provided as a parameter to {@link #buildPipeline} so tests can inject a noop resolver
     * without DDB connectivity.
     */
    @FunctionalInterface
    public interface DecoderFactory extends Serializable {
        FweUploadDecoder create(Settings settings);
    }

    // ══════════════════════════════════════════════════════════════════════════
    // ── Flink operators ───────────────────────────────────────────────────────
    // ══════════════════════════════════════════════════════════════════════════

    /**
     * Review g3d4a S1: touches {@link com.cms.fwedecode.VssUnitConversions#BUNDLED} and
     * {@link com.cms.fwedecode.VssValueMaps#BUNDLED} so their class init (which throws on a bad or missing resource)
     * runs now. Package-private for tests.
     */
    static void loadVssTables() {
        java.util.Objects.requireNonNull(com.cms.fwedecode.VssUnitConversions.BUNDLED, "VssUnitConversions.BUNDLED");
        java.util.Objects.requireNonNull(com.cms.fwedecode.VssValueMaps.BUNDLED, "VssValueMaps.BUNDLED");
    }

    /**
     * Map function: JSON string → {@link DecodedUpload}.
     * Any {@link Throwable} is caught and routed to {@code sample_errors} as a failed upload
     * rather than failing the job (spec T7.1c MUST #2 "catch (Throwable)").
     *
     * <p>On the Throwable path the function attempts a best-effort parse of {@code vehicleId}
     * and {@code ts} from the raw JSON (null-safe), so the error row lands in the right
     * day-partition and carries a usable identifier (review §FweSampleLakeWriter.java:307-313).
     *
     * <p>Counts Throwables in a {@code kinesisanalytics} metric group counter named
     * {@code decodeThrowable} (like {@link SampleRowsFunction}'s {@code complexTypedSampleSkipped}).
     *
     * <p>Mutation M-DECODE-CATCH (W-M5): changing to {@code catch (Exception)} allows
     * non-Exception throwables (e.g. {@code OutOfMemoryError}) to propagate;
     * test_decode_throwable_produces_error_row catches this.
     */
    private static final class DecodeFunction extends RichMapFunction<String, DecodedUpload> {

        /** Used on the Throwable error path to extract vehicleId and ts from raw JSON. */
        private static final ObjectMapper ERROR_MAPPER = new ObjectMapper();

        private final Settings settings;
        private final DecoderFactory decoderFactory;
        private transient FweUploadDecoder decoder;
        private transient Counter decodeThrowableCounter;

        DecodeFunction(Settings settings, DecoderFactory decoderFactory) {
            this.settings       = settings;
            this.decoderFactory = decoderFactory;
        }

        @Override
        public void open(Configuration parameters) {
            // Review g3d4a S1: load the VSS 6.1 tables (class init) here, not on the first record. Deliberately not
            // caught: a bad or missing bundled resource fails the operator start, instead of map()'s
            // catch (Throwable) turning every upload into an error row while the job runs and commits offsets.
            loadVssTables();
            this.decoder = decoderFactory.create(settings);
            // F11.2: count Throwable errors under kinesisanalytics (like complexTypedSampleSkipped).
            this.decodeThrowableCounter = getRuntimeContext()
                    .getMetricGroup()
                    .addGroup("kinesisanalytics")
                    .counter("decodeThrowable");
        }

        @Override
        public DecodedUpload map(String value) {
            // Mutation M-DECODE-CATCH (W-M5): catch (Throwable) must be used here, not catch (Exception).
            try {
                return withVssUnits(decoder.decode(value), decoder);
            } catch (Throwable t) {
                decodeThrowableCounter.inc();
                LOG.error("FweSampleLakeWriter.DecodeFunction: unexpected decode error: {} — {}",
                        t.getClass().getSimpleName(), t.getMessage(), t);
                String reason = t.getClass().getSimpleName()
                        + (t.getMessage() != null ? ": " + t.getMessage() : "");
                // F11.2 W-FIX §307-313: best-effort parse vehicleId and ts from raw JSON so the
                // error row is not stranded in the 1970 partition (received_time=0) and carries
                // a usable vehicleId. null-safe: on parse failure both default to empty/"".
                String parsedVehicleId = "";
                long parsedTs = 0L;
                try {
                    JsonNode n = ERROR_MAPPER.readTree(value);
                    parsedVehicleId = n.path("vehicleId").asText("");
                    parsedTs = n.path("ts").asLong(0L);
                } catch (Exception e2) { /* unparseable JSON — leave defaults */ }
                // Use plain ArrayList (not Collections.emptyList) so Kryo serializer works;
                // see the same comment on the successful decode path above.
                return new DecodedUpload(parsedVehicleId, parsedVehicleId, parsedTs, 0L, 0L,
                        "", null, null, reason, new java.util.ArrayList<>());
            }
        }
    }

    /**
     * Process function: {@link DecodedUpload} → signal rows (main stream) +
     * location rows (side output {@link #LOCATION_TAG}) +
     * error rows (side output {@link #ERROR_TAG}).
     *
     * <p>Counts complex-typed samples skipped in a {@code kinesisanalytics} metric group
     * counter named {@code complexTypedSampleSkipped} (spec T7.1c MUST #2).
     */
    private static final class SampleRowsFunction extends ProcessFunction<DecodedUpload, RowData> {

        private final Settings settings;
        private transient SampleRows sampleRows;
        private transient Counter complexSkipCounter;

        SampleRowsFunction(Settings settings) {
            this.settings = settings;
        }

        @Override
        public void open(Configuration parameters) {
            SampleRouter router    = new SampleRouter(settings.locationPrefixes, settings.locationSignalIds);
            Plausibility plausibility = new Plausibility(
                    settings.plausibilityMaxAgeSec, settings.plausibilityMaxAheadSec);
            sampleRows = new SampleRows(router, plausibility, settings.retiredIdsRemap);
            complexSkipCounter = getRuntimeContext()
                    .getMetricGroup()
                    .addGroup("kinesisanalytics")
                    .counter("complexTypedSampleSkipped");
        }

        @Override
        public void processElement(DecodedUpload upload, Context ctx, Collector<RowData> out) {
            SampleRows.Result result = sampleRows.convert(upload, complexSkipCounter::inc);
            for (GenericRowData row : result.signalRows)   out.collect(row);
            for (GenericRowData row : result.locationRows) ctx.output(LOCATION_TAG, row);
            for (GenericRowData row : result.errorRows)    ctx.output(ERROR_TAG,    row);
            for (GenericRowData row : result.dtcRows)      ctx.output(DTC_TAG,      row);
        }
    }

    // ══════════════════════════════════════════════════════════════════════════
    // ── buildPipeline ─────────────────────────────────────────────────────────
    // ══════════════════════════════════════════════════════════════════════════

    /**
     * Wires the full pipeline onto the given {@link StreamExecutionEnvironment}.
     *
     * <p>Steps:
     * <ol>
     *   <li>Runs {@link TableCheck} against all four tables via the provided loaders (fails fast
     *       if a table is missing or its schema differs).</li>
     *   <li>Decode: {@code raw} → {@link DecodeFunction} (catch Throwable) → {@link DecodedUpload}</li>
     *   <li>Dedup: keyBy VIN → {@link UploadDeduplicator}</li>
     *   <li>DTC clear inference: keyBy VIN → {@link DtcClearInference} — injects a synthetic
     *       empty-DTC upload when two consecutive null-DTC events confirm a DTC clear; originals
     *       pass through unchanged.</li>
     *   <li>Row conversion: {@link SampleRowsFunction} → main stream (signal) + three side outputs</li>
     *   <li>Four Iceberg append sinks; each with a stable {@code uidPrefix}.</li>
     * </ol>
     *
     * <p>All stateful operators carry explicit UIDs for stable restore (spec D2).
     *
     * @param env                 Flink execution environment
     * @param rawStream           unbounded or bounded stream of raw IoT-rule JSON strings
     * @param settings            validated application settings
     * @param decoderFactory      creates the {@link FweUploadDecoder}; inject a noop in tests
     * @param signalTableLoader   Iceberg table loader for {@code signal_samples}
     * @param locationTableLoader Iceberg table loader for {@code location_samples}
     * @param errorTableLoader    Iceberg table loader for {@code sample_errors}
     * @param dtcTableLoader      Iceberg table loader for {@code active_dtc_snapshots} (T5.2)
     */
    public static void buildPipeline(
            StreamExecutionEnvironment env,
            DataStream<String> rawStream,
            Settings settings,
            DecoderFactory decoderFactory,
            TableLoader signalTableLoader,
            TableLoader locationTableLoader,
            TableLoader errorTableLoader,
            TableLoader dtcTableLoader) {

        // ── Register Kryo serializers for cross-operator network transfer ─────
        // DecodedUpload and Sample have final fields + no default constructor, so Kryo's
        // default FieldSerializer fails. These custom serializers reconstruct objects via
        // their canonical constructors.
        env.getConfig().registerTypeWithKryoSerializer(
                DecodedUpload.class, DecodedUploadKryoSerializer.class);
        env.getConfig().registerTypeWithKryoSerializer(
                com.cms.fwedecode.Sample.class, SampleKryoSerializer.class);

        // ── TableCheck at startup (spec D2 / T7.1c MUST #2) ──────────────────
        // Mutation M-TABLE-CHECK: removing these calls skips schema validation;
        // test_table_check_runs_at_startup catches it.
        checkTable(signalTableLoader,   settings.glueDatabase, "signal_samples",        SIGNAL_COLS, SIGNAL_PART);
        checkTable(locationTableLoader, settings.glueDatabase, "location_samples",       SIGNAL_COLS, SIGNAL_PART);
        checkTable(errorTableLoader,    settings.glueDatabase, "sample_errors",          ERROR_COLS,  ERROR_PART);
        checkTable(dtcTableLoader,      settings.glueDatabase, "active_dtc_snapshots",   DTC_COLS,    DTC_PART);

        // ── 1. Decode (catch Throwable) ───────────────────────────────────────
        DataStream<DecodedUpload> decoded = rawStream
                .map(new DecodeFunction(settings, decoderFactory))
                .uid("fwe-decode")
                .name("fwe-decode");

        // ── 2. Dedup: keyBy VIN → UploadDeduplicator ─────────────────────────
        DataStream<DecodedUpload> deduped = decoded
                .keyBy(u -> u.vin)
                .process(new UploadDeduplicator())
                .uid("upload-deduplicator")
                .name("upload-deduplicator");

        // ── 2b. DTC clear inference: infer one empty snapshot after a DTC clears ─
        DataStream<DecodedUpload> dtcInferred = deduped
                .keyBy(u -> u.vin)
                .process(new DtcClearInference())
                .uid("dtc-clear-inference")
                .name("dtc-clear-inference");

        // ── 3. SampleRows → four output streams ──────────────────────────────
        SingleOutputStreamOperator<RowData> signalStream = dtcInferred
                .process(new SampleRowsFunction(settings))
                .returns(TypeInformation.of(RowData.class))
                .uid("sample-rows")
                .name("sample-rows");

        DataStream<RowData> locationStream = signalStream.getSideOutput(LOCATION_TAG);
        DataStream<RowData> errorStream    = signalStream.getSideOutput(ERROR_TAG);
        DataStream<RowData> dtcStream      = signalStream.getSideOutput(DTC_TAG);

        // ── 4. Four Iceberg append sinks ──────────────────────────────────────
        // F10.1: FlinkSink (stable Iceberg 1.10 API; IcebergSink is marked experimental).
        // FlinkSink.forRowData().uidPrefix() sets UIDs for both the IcebergStreamWriter
        // and IcebergFilesCommitter sub-operators, satisfying spec D2 state-restore safety.
        // flink-table-runtime:1.20.1:provided is required by FlinkSink (SortedMapTypeInfo,
        // InternalTypeInfo in IcebergFilesCommitter); Managed Flink supplies it at runtime.
        //
        // Mutation M-UID: removing .uid("upload-deduplicator") above sets that operator's
        // StreamNode.getUserHash() to null; test_every_pipeline_operator_has_user_uid catches it.
        FlinkSink.forRowData(signalStream)
                .tableLoader(signalTableLoader)
                .uidPrefix("iceberg-signal")
                .append();

        FlinkSink.forRowData(locationStream)
                .tableLoader(locationTableLoader)
                .uidPrefix("iceberg-location")
                .append();

        FlinkSink.forRowData(errorStream)
                .tableLoader(errorTableLoader)
                .uidPrefix("iceberg-errors")
                .append();

        FlinkSink.forRowData(dtcStream)
                .tableLoader(dtcTableLoader)
                .uidPrefix("iceberg-dtc")
                .append();
    }

    // ── TableCheck helper ─────────────────────────────────────────────────────

    /**
     * Opens a clone of the given loader, runs {@link TableCheck}, and closes.
     * Called at startup before the pipeline is wired; throws on schema mismatch.
     */
    private static void checkTable(
            TableLoader loader,
            String databaseName,
            String tableName,
            List<TableCheck.ColumnSpec> expectedCols,
            List<TableCheck.PartitionFieldSpec> expectedPart) {

        TableLoader cloned = loader.clone();
        cloned.open();
        try {
            org.apache.iceberg.Table table = cloned.loadTable();
            // TableProvider: ignore databaseName/tableName args; table already loaded.
            TableCheck check = new TableCheck((db, name) -> table, databaseName);
            check.verify(tableName, expectedCols, expectedPart);
        } finally {
            try { cloned.close(); } catch (IOException e) {
                LOG.warn("Failed to close TableLoader clone for '{}': {}", tableName, e.getMessage());
            }
        }
    }

    /**
     * The decoder's name resolver: {@code base} wrapped in {@link RetiredIdNameResolver} (a retired ID gets its
     * canonical's name, spec D10) only when {@link Settings#retiredIdsRemap} is on; else {@code base}, so names
     * stay the wire ID's own as they do today.
     */
    static com.cms.fwedecode.SignalNameResolver nameResolver(
            Settings settings, com.cms.fwedecode.SignalNameResolver base) {
        return settings.retiredIdsRemap ? new RetiredIdNameResolver(base) : base;
    }

    /**
     * {@code u} as the decode step emits it: samples in a plain ArrayList (Kryo serializes it across the keyBy()
     * network channel) and, when {@code u}'s snapshot predates the VSS 6.1 unit switch
     * ({@link FweUploadDecoder#vssUnits} OLD), the {@code conversions-6.1.json} IDs converted (spec
     * 2026-12-07-vss-6-1-signal-alignment D11), so {@code value_double} is in one unit per ID. A retired ID is
     * converted with its canonical's entry ({@link RetiredIds#canonical}, D10), whether or not
     * {@code retired.ids.remap} later re-IDs it. Not gated: it ships with the migration (D7 step 4).
     *
     * <p>When the snapshot's units are UNKNOWN (failed or empty decoder load, base-name fallback; review R1, R2)
     * those IDs' samples are dropped and the rest kept, with a WARN. Dropping, not failing the record: this job's
     * decode errors never fail the job (they become {@code sample_errors} rows via {@link DecodeFunction}), so a
     * thrown error would lose every sample of the upload and Kafka would not redeliver it.
     */
    static DecodedUpload withVssUnits(DecodedUpload u, FweUploadDecoder decoder) {
        // MUTANT target (reader conversion off): returning u.samples unconverted.
        java.util.List<com.cms.fwedecode.Sample> samples = u.failureReason != null ? u.samples
                : com.cms.fwedecode.VssUnitConversions.BUNDLED.toVssUnits(
                        u.samples, decoder.vssUnits(u.decoderSyncId), RetiredIds::canonical, u.decoderSyncId);
        // U3 (spec D2/D11 VALUE_MAP): on every upload, whatever its units, the value-map IDs' CMS integers take
        // their VSS values (140/271 strings go to value_string, 181/189/192/194 percent to value_double); a value
        // with no map entry is dropped with a WARN, never stored raw. Dropping, not failing, as for UNKNOWN above.
        if (u.failureReason == null) {
            samples = com.cms.fwedecode.VssValueMaps.BUNDLED.toVssValues(
                    samples, RetiredIds::canonical, u.decoderSyncId);
        }
        return new DecodedUpload(
                u.vehicleId, u.vin, u.receivedTimeMs, u.collectionEventTimeMs,
                u.collectionEventId, u.decoderSyncId, u.campaignSyncId,
                u.contentSha256, u.failureReason,
                new java.util.ArrayList<>(samples),
                u.activeDtcs  /* T5.2: preserve DTC snapshot */);
    }

    // ══════════════════════════════════════════════════════════════════════════
    // ── kafkaSource ───────────────────────────────────────────────────────────
    // ══════════════════════════════════════════════════════════════════════════

    /**
     * Builds the {@link KafkaSource} for the {@code fw-telemetry-raw} Kafka topic.
     *
     * <p>Package-private so tests can build and inspect the source (offsets initializer,
     * topic, group id) without a broker.
     *
     * <p>Offset strategy: {@code committedOffsets(EARLIEST)} — resume from committed offsets
     * when available, start from the beginning of the retained topic on first start.
     * This prevents the replay-on-restart defect (issue cms/2026-10-05-flink-replay).
     *
     * <p>Mutation W-M2: changing to {@code OffsetsInitializer.latest()} skips retained topic
     * history on first start. Test {@code test_kafka_source_starts_from_committed_offsets_fallback_earliest}
     * catches this by asserting fallback strategy is EARLIEST, not LATEST.
     */
    static KafkaSource<String> kafkaSource(Settings settings) {
        return KafkaSource.<String>builder()
                .setBootstrapServers(settings.bootstrapServers)
                .setTopics(settings.inputTopic)
                .setGroupId(settings.groupId)
                .setStartingOffsets(OffsetsInitializer.committedOffsets(OffsetResetStrategy.EARLIEST))
                .setValueOnlyDeserializer(new SimpleStringSchema())
                .setProperties(settings.kafkaProperties)
                .build();
    }

    /**
     * Builds the Kafka source stream with a stable UID for state restore.
     *
     * <p>Both {@link #main(String[])} and
     * {@code test_every_pipeline_operator_has_user_uid} call this method so that
     * removing {@code .uid(SOURCE_UID)} from one place fails the UID test.
     *
     * <p>Mutation W-M2b: removing {@code .uid(SOURCE_UID)} from this method →
     * {@code test_every_pipeline_operator_has_user_uid} FAIL ✓ caught
     * (source Transformation.getUid() is null; added to missingUid list).
     */
    static DataStream<String> sourceStream(
            StreamExecutionEnvironment env, Settings settings) {
        return env.fromSource(
                kafkaSource(settings), WatermarkStrategy.noWatermarks(), "kafka-fw-telemetry-raw")
                .uid("kafka-fw-telemetry-raw");
    }

    // ══════════════════════════════════════════════════════════════════════════
    // ── main ──────────────────────────────────────════════════════════════════
    // ══════════════════════════════════════════════════════════════════════════

    /**
     * Entry point for the Managed Flink application.
     *
     * <p>Reads settings from Kinesis Analytics application properties group
     * {@code "FweLakeWriter"}, builds a Glue-catalog Iceberg {@link TableLoader} for
     * each of the three lake tables, then calls {@link #buildPipeline}.
     */
    public static void main(String[] args) throws Exception {
        StreamExecutionEnvironment env = StreamExecutionEnvironment.getExecutionEnvironment();

        // ── Settings ──────────────────────────────────────────────────────────
        Map<String, Properties> allProps = KinesisAnalyticsRuntime.getApplicationProperties();
        Properties props = allProps.getOrDefault("FweLakeWriter", new Properties());
        Settings settings = new Settings(props);

        // ── Kafka source: committed offsets falling back to earliest (spec D2) ──
        // F12.2: build via sourceStream() so the UID is covered by the UID test.
        DataStream<String> rawStream = sourceStream(env, settings);

        // ── Glue catalog + TableLoaders ───────────────────────────────────────
        Map<String, String> catalogProps = new HashMap<>();
        catalogProps.put("warehouse", settings.warehouse);
        catalogProps.put("io-impl",   "org.apache.iceberg.aws.s3.S3FileIO");

        CatalogLoader glueLoader = CatalogLoader.custom(
                "glue-cms",
                catalogProps,
                new org.apache.hadoop.conf.Configuration(),
                "org.apache.iceberg.aws.glue.GlueCatalog");

        TableLoader signalTableLoader   = TableLoader.fromCatalog(glueLoader,
                TableIdentifier.of(settings.glueDatabase, "signal_samples"));
        TableLoader locationTableLoader = TableLoader.fromCatalog(glueLoader,
                TableIdentifier.of(settings.glueDatabase, "location_samples"));
        TableLoader errorTableLoader    = TableLoader.fromCatalog(glueLoader,
                TableIdentifier.of(settings.glueDatabase, "sample_errors"));
        TableLoader dtcTableLoader      = TableLoader.fromCatalog(glueLoader,
                TableIdentifier.of(settings.glueDatabase, "active_dtc_snapshots"));

        // ── Prod decoder factory: DDB signal names + VIN lookup ───────────────
        // nameResolver: with retired.ids.remap a retired ID resolves to its canonical's name (spec D10).
        DecoderFactory prodDecoder = s -> {
            software.amazon.awssdk.services.dynamodb.DynamoDbClient ddb =
                    software.amazon.awssdk.services.dynamodb.DynamoDbClient.create();
            return new FweUploadDecoder(
                    nameResolver(s, new DdbSignalNameResolver(ddb, s.decoderTable)),
                    new DdbVehicleIdResolver(ddb, s.vehiclesTable));
        };

        buildPipeline(env, rawStream, settings, prodDecoder,
                signalTableLoader, locationTableLoader, errorTableLoader, dtcTableLoader);

        // Job name matches the CDK app name pattern cms-{stage}-fwe-lake-writer (spec D2).
        // Derive stage from glueDatabase: "cms_staging_fwe_lake" → "staging".
        String stage = settings.glueDatabase
                .replaceFirst("^cms_", "")
                .replaceFirst("_fwe_lake$", "");
        env.execute("cms-" + stage + "-fwe-lake-writer");
    }
}
