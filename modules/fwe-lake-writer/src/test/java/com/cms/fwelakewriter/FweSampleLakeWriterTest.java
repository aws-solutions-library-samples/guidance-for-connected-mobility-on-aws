package com.cms.fwelakewriter;

import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.DtcData;
import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.VehicleData;
import com.cms.fwedecode.FweUploadDecoder;
import com.cms.fwedecode.NoopSignalNameResolver;
import org.apache.flink.api.common.eventtime.WatermarkStrategy;
import org.apache.flink.api.dag.Transformation;
import org.apache.flink.runtime.testutils.MiniClusterResourceConfiguration;
import org.apache.flink.streaming.api.datastream.DataStream;
import org.apache.flink.streaming.api.environment.StreamExecutionEnvironment;
import org.apache.flink.streaming.api.transformations.PartitionTransformation;
import org.apache.flink.test.junit5.MiniClusterExtension;
import org.apache.hadoop.conf.Configuration;
import org.apache.iceberg.data.IcebergGenerics;
import org.apache.iceberg.PartitionSpec;
import org.apache.iceberg.Schema;
import org.apache.iceberg.Table;
import org.apache.iceberg.catalog.Namespace;
import org.apache.iceberg.catalog.TableIdentifier;
import org.apache.iceberg.data.Record;
import org.apache.iceberg.flink.CatalogLoader;
import org.apache.iceberg.flink.TableLoader;
import org.apache.iceberg.hadoop.HadoopCatalog;
import org.apache.iceberg.io.CloseableIterable;
import org.apache.iceberg.types.Types;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.RegisterExtension;
import org.junit.jupiter.api.io.TempDir;

import java.io.BufferedReader;
import java.io.File;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.time.OffsetDateTime;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Properties;
import java.util.stream.Collectors;

import static org.junit.jupiter.api.Assertions.*;

/**
 * MiniCluster integration test for {@link FweSampleLakeWriter#buildPipeline}.
 *
 * <p>Creates three Iceberg tables in a {@link HadoopCatalog} on a temp directory,
 * runs the pipeline over the 505-upload JSONL fixture with a noop signal-name resolver,
 * and reads back via {@link IcebergGenerics#read} to verify row counts and content.
 *
 * <p><strong>Row-count contract</strong> (with manifest signal names from
 * {@code cms-fleet-v3-signal-names.json}, wide plausibility window, 505 unique uploads):
 * <ul>
 *   <li>signal_samples: 10,717</li>
 *   <li>location_samples: 1,010</li>
 *   <li>sample_errors: 0</li>
 *   <li>Total: 11,727</li>
 * </ul>
 *
 * <p><strong>Content contract</strong> (F10.1 MUSTs 3 and 4):
 * <ul>
 *   <li>Every {@code location_samples} row's {@code signal_name} starts with
 *       {@code "Vehicle.CurrentLocation."} or {@code "Vehicle.Fleet.Geofence.Center."}.</li>
 *   <li>No {@code signal_samples} row has a signal_name with those prefixes.</li>
 *   <li>One known fixture sample's {@code sample_time} equals
 *       {@code collection_event_time + relative_time_ms}:
 *       collectionEventTimeMs=1796152390383, relativeTimeMs=-2014
 *       → sampleTimeMs=1796152388369 (from {@code FweUploadDecoderTest.EXPECTED_FIRST_SAMPLE_TIME}).</li>
 * </ul>
 *
 * <p><strong>Dedup contract</strong>: feeding the same 505 uploads twice (1,010 inputs)
 * still produces 11,727 rows, because {@link UploadDeduplicator} suppresses the second
 * batch within its 2-hour TTL.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T7.1c / F10.1
 *
 * <p>Mutation log (testing.md § "Mutation testing at the green boundary"):
 * <pre>
 * M-DEDUP-MISSING (UploadDeduplicator removed from buildPipeline):
 *   Change: dedupStream = decoded (keyBy + UploadDeduplicator bypassed)
 *   → test_fixture_twice_still_11727_rows FAIL ✓ caught
 *     (without dedup, second batch adds more rows; total > 11727)
 *
 * M-TABLE-CHECK (TableCheck removed from buildPipeline):
 *   Change: removed the three checkTable() calls
 *   → test_table_check_runs_at_startup FAIL ✓ caught
 *     (the wrong-schema table is accepted, job starts instead of throwing)
 *
 * M-ROUTER (SampleRouter location check reversed — always routes to signal):
 *   Change: router.route() always returns SampleTable.SIGNAL_SAMPLES
 *   → test_fixture_produces_10717_signal_1010_location_0_errors FAIL ✓ caught
 *     (location_samples would be empty; content check: no rows with location prefix found)
 *
 * M-UID (uid("upload-deduplicator") removed):
 *   Change: remove .uid("upload-deduplicator") from the dedup operator
 *   → test_every_pipeline_operator_has_user_uid FAIL ✓ caught
 *     (UploadDeduplicator StreamNode.getUserHash() is null; assertNotNull fails)
 * </pre>
 */
class FweSampleLakeWriterTest {

    // ── MiniCluster ───────────────────────────────────────────────────────────

    @RegisterExtension
    static final MiniClusterExtension MINI_CLUSTER = new MiniClusterExtension(
            new MiniClusterResourceConfiguration.Builder()
                    .setNumberTaskManagers(1)
                    .setNumberSlotsPerTaskManager(4)
                    .build());

    // ── Test state ────────────────────────────────────────────────────────────

    @TempDir
    File warehouseDir;

    private static final String DB = "fwe_lake_test";

    // Iceberg schema constants (must exactly match SIGNAL_COLS / ERROR_COLS in FweSampleLakeWriter)

    private static final Schema SIGNAL_SCHEMA = new Schema(
            Types.NestedField.optional(1,  "vehicle_id",            Types.StringType.get()),
            Types.NestedField.optional(2,  "vin",                   Types.StringType.get()),
            Types.NestedField.optional(3,  "signal_id",             Types.IntegerType.get()),
            Types.NestedField.optional(4,  "signal_name",           Types.StringType.get()),
            Types.NestedField.optional(5,  "value_double",          Types.DoubleType.get()),
            Types.NestedField.optional(6,  "value_string",          Types.StringType.get()),
            Types.NestedField.optional(7,  "sample_time",           Types.TimestampType.withZone()),
            Types.NestedField.optional(8,  "collection_event_time", Types.TimestampType.withZone()),
            Types.NestedField.optional(9,  "received_time",         Types.TimestampType.withZone()),
            Types.NestedField.optional(10, "collection_event_id",   Types.LongType.get()),
            Types.NestedField.optional(11, "campaign_sync_id",      Types.StringType.get()),
            Types.NestedField.optional(12, "campaign_name",         Types.StringType.get()),
            Types.NestedField.optional(13, "decoder_sync_id",       Types.StringType.get()),
            Types.NestedField.optional(14, "writer_version",        Types.StringType.get())
    );

    private static final Schema ERROR_SCHEMA = new Schema(
            Types.NestedField.optional(1,  "vehicle_id",            Types.StringType.get()),
            Types.NestedField.optional(2,  "vin",                   Types.StringType.get()),
            Types.NestedField.optional(3,  "signal_id",             Types.IntegerType.get()),
            Types.NestedField.optional(4,  "signal_name",           Types.StringType.get()),
            Types.NestedField.optional(5,  "value_double",          Types.DoubleType.get()),
            Types.NestedField.optional(6,  "value_string",          Types.StringType.get()),
            Types.NestedField.optional(7,  "sample_time",           Types.TimestampType.withZone()),
            Types.NestedField.optional(8,  "collection_event_time", Types.TimestampType.withZone()),
            Types.NestedField.optional(9,  "received_time",         Types.TimestampType.withZone()),
            Types.NestedField.optional(10, "collection_event_id",   Types.LongType.get()),
            Types.NestedField.optional(11, "campaign_sync_id",      Types.StringType.get()),
            Types.NestedField.optional(12, "campaign_name",         Types.StringType.get()),
            Types.NestedField.optional(13, "decoder_sync_id",       Types.StringType.get()),
            Types.NestedField.optional(14, "writer_version",        Types.StringType.get()),
            Types.NestedField.optional(15, "error_reason",          Types.StringType.get())
    );

    /** Iceberg schema for active_dtc_snapshots (T5.2, 9 columns). */
    private static final Schema DTC_SCHEMA = new Schema(
            Types.NestedField.optional(1, "vehicle_id",        Types.StringType.get()),
            Types.NestedField.optional(2, "vin",               Types.StringType.get()),
            Types.NestedField.optional(3, "snapshot_time",     Types.TimestampType.withZone()),
            Types.NestedField.optional(4, "received_time",     Types.TimestampType.withZone()),
            Types.NestedField.optional(5, "active_dtc_codes",
                    Types.ListType.ofOptional(100, Types.StringType.get())),
            Types.NestedField.optional(6, "campaign_sync_id",  Types.StringType.get()),
            Types.NestedField.optional(7, "campaign_name",     Types.StringType.get()),
            Types.NestedField.optional(8, "decoder_sync_id",   Types.StringType.get()),
            Types.NestedField.optional(9, "writer_version",    Types.StringType.get())
    );

    // ── Catalog + loaders ─────────────────────────────────────────────────────

    private HadoopCatalog catalog;
    private TableLoader   signalLoader;
    private TableLoader   locationLoader;
    private TableLoader   errorLoader;
    private TableLoader   dtcLoader;
    private FweSampleLakeWriter.Settings settings;

    @BeforeEach
    void setUp() throws Exception {
        Configuration conf = new Configuration();
        String warehousePath = warehouseDir.getAbsolutePath();
        catalog = new HadoopCatalog(conf, warehousePath);
        catalog.createNamespace(Namespace.of(DB));

        // Partition: signal/location → day(sample_time=field 7), errors → day(received_time=field 9)
        PartitionSpec signalSpec = PartitionSpec.builderFor(SIGNAL_SCHEMA).day("sample_time").build();
        PartitionSpec errorSpec  = PartitionSpec.builderFor(ERROR_SCHEMA).day("received_time").build();
        PartitionSpec dtcSpec    = PartitionSpec.builderFor(DTC_SCHEMA).day("snapshot_time").build();

        catalog.createTable(TableIdentifier.of(DB, "signal_samples"),   SIGNAL_SCHEMA, signalSpec);
        catalog.createTable(TableIdentifier.of(DB, "location_samples"), SIGNAL_SCHEMA, signalSpec);
        catalog.createTable(TableIdentifier.of(DB, "sample_errors"),    ERROR_SCHEMA,  errorSpec);
        catalog.createTable(TableIdentifier.of(DB, "active_dtc_snapshots"), DTC_SCHEMA, dtcSpec);

        // CatalogLoader for the HadoopCatalog (Serializable, as required by FlinkSink)
        Map<String, String> catalogProps = new HashMap<>();
        catalogProps.put("warehouse", warehousePath);
        CatalogLoader hadoopCatalogLoader = CatalogLoader.hadoop(DB, conf, catalogProps);

        signalLoader   = TableLoader.fromCatalog(hadoopCatalogLoader, TableIdentifier.of(DB, "signal_samples"));
        locationLoader = TableLoader.fromCatalog(hadoopCatalogLoader, TableIdentifier.of(DB, "location_samples"));
        errorLoader    = TableLoader.fromCatalog(hadoopCatalogLoader, TableIdentifier.of(DB, "sample_errors"));
        dtcLoader      = TableLoader.fromCatalog(hadoopCatalogLoader, TableIdentifier.of(DB, "active_dtc_snapshots"));

        // Settings with wide plausibility window (730 days / 1 hour) so the fixture always passes
        Properties props = new Properties();
        props.setProperty("bootstrap.servers",             "localhost:9092"); // unused in test
        // F11.2: SASL keys are now required; use dummy values (no broker used in test).
        props.setProperty("security.protocol",             "SASL_SSL");
        props.setProperty("sasl.mechanism",                "AWS_MSK_IAM");
        props.setProperty("sasl.jaas.config",
                "software.amazon.msk.auth.iam.IAMLoginModule required;");
        props.setProperty("sasl.client.callback.handler.class",
                "software.amazon.msk.auth.iam.IAMClientCallbackHandler");
        props.setProperty("input.topic",                   "fw-telemetry-raw");
        props.setProperty("group.id",                      "fwe-sample-lake-writer-test");
        props.setProperty("glue.database",                 DB);
        props.setProperty("warehouse",                     warehousePath);
        props.setProperty("decoder.table",                 "test-decoder-table");
        props.setProperty("vehicles.table",                "test-vehicles-table");
        // Both location prefixes from fwe_lake.yaml / SampleRowsTest
        props.setProperty("location.prefixes",
                "Vehicle.CurrentLocation.,Vehicle.Fleet.Geofence.Center.");
        // Wide plausibility: 730 days + 1 hour ahead — same as SampleRowsTest.WIDE_PLAUSIBILITY
        props.setProperty("plausibility.max.age.seconds",  "63072000"); // 730 days (MAX limit)
        props.setProperty("plausibility.max.ahead.seconds","3600");     // 1 hour (MAX limit)
        settings = new FweSampleLakeWriter.Settings(props);
    }

    // ── Fixture helpers ───────────────────────────────────────────────────────

    /**
     * Loads signal names from {@code fwe-uploads/cms-fleet-v3-signal-names.json},
     * the same file used by {@code SampleRowsTest.loadNames()}.
     */
    private static Map<Integer, String> loadNames() throws Exception {
        InputStream is = FweSampleLakeWriterTest.class.getClassLoader()
                .getResourceAsStream("fwe-uploads/cms-fleet-v3-signal-names.json");
        assertNotNull(is, "cms-fleet-v3-signal-names.json not on test classpath");
        com.fasterxml.jackson.databind.JsonNode root =
                new com.fasterxml.jackson.databind.ObjectMapper().readTree(is);
        Map<Integer, String> out = new HashMap<>();
        root.path("signals").fields().forEachRemaining(e ->
                out.put(Integer.parseInt(e.getKey()), e.getValue().asText()));
        return out;
    }

    /** Reads all 505 non-blank lines from the JSONL fixture. */
    private static List<String> loadFixtureLines() throws Exception {
        InputStream is = FweSampleLakeWriterTest.class.getClassLoader()
                .getResourceAsStream("fwe-uploads/staging-2026-12-01T19.jsonl");
        assertNotNull(is, "staging-2026-12-01T19.jsonl not on test classpath");
        List<String> lines = new ArrayList<>();
        try (BufferedReader br = new BufferedReader(
                new InputStreamReader(is, StandardCharsets.UTF_8))) {
            String line;
            while ((line = br.readLine()) != null) {
                if (!line.isBlank()) lines.add(line);
            }
        }
        return lines;
    }

    // ── Row-read helper ───────────────────────────────────────────────────────

    /**
     * Reads all rows from the named table using {@link IcebergGenerics#read}.
     *
     * <p>F10.1 must 3: reads actual Parquet data (not just manifest record counts)
     * so content assertions on field values are possible.  {@link IcebergGenerics}
     * returns timestamp fields as {@link OffsetDateTime}; convert with
     * {@link OffsetDateTime#toInstant()}.
     */
    private static List<Record> readAllRows(HadoopCatalog cat, String tableName) throws Exception {
        Table table = cat.loadTable(TableIdentifier.of(DB, tableName));
        table.refresh();
        List<Record> rows = new ArrayList<>();
        try (CloseableIterable<Record> results = IcebergGenerics.read(table).build()) {
            for (Record r : results) {
                rows.add(r);
            }
        }
        return rows;
    }

    /**
     * Converts an Iceberg {@link OffsetDateTime} timestamp field value to epoch milliseconds.
     * FlinkSink writes {@code TimestampData.fromEpochMillis(ms)} as microseconds in Parquet;
     * {@link IcebergGenerics} reads them back as {@link OffsetDateTime}.
     */
    private static long toEpochMs(Object timestampField) {
        return ((OffsetDateTime) timestampField).toInstant().toEpochMilli();
    }

    // ── Build env helper ──────────────────────────────────────────────────────

    private StreamExecutionEnvironment buildEnv() {
        MINI_CLUSTER.getTestEnvironment().setAsContext();
        StreamExecutionEnvironment env = StreamExecutionEnvironment.getExecutionEnvironment();
        // Checkpoint every 100 ms so the bounded source triggers a final checkpoint
        // and Iceberg commits the data files before env.execute() returns.
        env.enableCheckpointing(100L);
        env.setParallelism(1);
        return env;
    }

    // ── Decoder factory (noop + manifest names) ───────────────────────────────

    /**
     * Creates a decoder factory that uses manifest signal names from
     * {@code cms-fleet-v3-signal-names.json} (same as SampleRowsTest's fixture test).
     * No DDB connectivity required.
     */
    private static FweSampleLakeWriter.DecoderFactory manifestDecoder() throws Exception {
        Map<Integer, String> names = loadNames();
        // Capture as effectively-final for the lambda
        return s -> new FweUploadDecoder(id -> names, vin -> vin);
    }

    // ══════════════════════════════════════════════════════════════════════════
    // ── Tests ─────────────────────────────────────────────────────────────────
    // ══════════════════════════════════════════════════════════════════════════

    /**
     * F11.2 (W-M5): DecodeFunction's catch (Throwable) must catch non-Exception errors.
     *
     * <p>Drives a decoder factory whose {@code decode()} triggers an {@link OutOfMemoryError}
     * via the signal-name resolver (which is called by {@link FweUploadDecoder} during
     * protobuf processing).  Verifies:
     * <ul>
     *   <li>Exactly one {@code sample_errors} row is emitted.</li>
     *   <li>{@code error_reason} contains "OutOfMemoryError" and "probe".</li>
     *   <li>No signal or location rows are emitted.</li>
     * </ul>
     *
     * <p>Mutation M-DECODE-CATCH (W-M5): changing {@code catch (Throwable)} to
     * {@code catch (Exception)} allows the OOM to propagate, causing the Flink job to fail
     * before producing any error row → this test FAIL ✓.
     * Mutation tried: reverted before commit (F11.2). The minicluster job fails with
     * "OutOfMemoryError: probe" propagation; env.execute() throws; assertion on row count fails.
     */
    @Test
    void test_decode_throwable_produces_error_row() throws Exception {
        // Decoder factory whose decode() throws OutOfMemoryError("probe") via the
        // signal-name resolver (called after protobuf parse, inside FweUploadDecoder.decode).
        FweSampleLakeWriter.DecoderFactory throwingFactory = s ->
                new com.cms.fwedecode.FweUploadDecoder(
                        decoderSyncId -> { throw new OutOfMemoryError("probe"); },
                        vin -> vin);

        StreamExecutionEnvironment env = buildEnv();
        // No restart: the OOM must be caught by catch(Throwable), not trigger a retry loop.
        env.setRestartStrategy(org.apache.flink.api.common.restartstrategy.RestartStrategies.noRestart());
        // Feed one valid fixture line; it will reach the resolver and throw OOM.
        List<String> oneUpload = loadFixtureLines().subList(0, 1);

        FweSampleLakeWriter.buildPipeline(
                env,
                env.fromCollection(oneUpload),
                settings,
                throwingFactory,
                signalLoader, locationLoader, errorLoader, dtcLoader);

        env.execute("minicluster-throwable-test");

        List<Record> errors   = readAllRows(catalog, "sample_errors");
        List<Record> signals  = readAllRows(catalog, "signal_samples");
        List<Record> locations = readAllRows(catalog, "location_samples");

        // Mutation W-M5: catch (Exception) lets OOM propagate → job fails, errors stays empty
        assertEquals(1, errors.size(),
                "W-M5: catch (Throwable) must produce exactly one sample_errors row for OOM");
        assertEquals(0, signals.size(),   "no signal rows for a failed decode");
        assertEquals(0, locations.size(), "no location rows for a failed decode");

        String reason = (String) errors.get(0).getField("error_reason");
        assertNotNull(reason, "error_reason must not be null");
        assertTrue(reason.contains("OutOfMemoryError"),
                "W-M5: error_reason must name OutOfMemoryError, got: " + reason);
        assertTrue(reason.contains("probe"),
                "W-M5: error_reason must include the message 'probe', got: " + reason);

        // N-M4: vin and received_time come from the raw JSON vehicleId / ts fields;
        // reverting to vin="" or received_time=0 strands the error row in the 1970 partition.
        Record errorRow = errors.get(0);
        assertEquals("TESTFWE0000000003", (String) errorRow.getField("vin"),
                "N-M4: error row vin must equal vehicleId from the first fixture line");
        OffsetDateTime receivedTime = (OffsetDateTime) errorRow.getField("received_time");
        assertNotNull(receivedTime, "N-M4: received_time must not be null");
        assertEquals(1796152390388L, receivedTime.toInstant().toEpochMilli(),
                "N-M4: error row received_time must equal ts from the first fixture line");
    }

    /**
     * Core row-count and content test (F10.1 MUSTs 3):
     * 505 uploads → 10,717 signal rows, 1,010 location rows, 0 errors.
     *
     * <p>Row counts come from {@code SampleRowsTest.test_fixture_with_manifest_names_splits_location_rows}
     * which validates the same fixture with the same manifest names and the same location prefixes.
     *
     * <p>Content assertions:
     * <ul>
     *   <li>Every {@code location_samples} row's {@code signal_name} starts with
     *       {@code "Vehicle.CurrentLocation."} or {@code "Vehicle.Fleet.Geofence.Center."}.</li>
     *   <li>No {@code signal_samples} row has one of those prefixes (router correctness).</li>
     *   <li>One known fixture row: {@code sample_time_ms = collection_event_time_ms + relative_time_ms}.
     *       From {@code FweUploadDecoderTest}: collectionEventTimeMs=1796152390383,
     *       relativeTimeMs=-2014 → sampleTimeMs=1796152388369.</li>
     * </ul>
     *
     * <p>Mutation M-ROUTER: if {@code SampleRouter} always routes to signal_samples,
     * location_samples is empty (0 rows) and the content assertion on location
     * prefixes fires (no rows found, but assertion needs prefix rows).
     */
    @Test
    void test_fixture_produces_10717_signal_1010_location_0_errors() throws Exception {
        List<String> lines = loadFixtureLines();
        StreamExecutionEnvironment env = buildEnv();

        FweSampleLakeWriter.buildPipeline(
                env,
                env.fromCollection(lines),
                settings,
                manifestDecoder(),
                signalLoader, locationLoader, errorLoader, dtcLoader);

        env.execute("minicluster-fwe-lake-writer-test");

        // ── F10.1: read actual rows via IcebergGenerics (not manifest record counts) ──
        List<Record> signalRows   = readAllRows(catalog, "signal_samples");
        List<Record> locationRows = readAllRows(catalog, "location_samples");
        List<Record> errorRows    = readAllRows(catalog, "sample_errors");

        System.out.printf("[MiniCluster] signal=%d location=%d errors=%d%n",
                signalRows.size(), locationRows.size(), errorRows.size());

        // ── Row counts ────────────────────────────────────────────────────────
        assertEquals(10_717, signalRows.size(),   "signal_samples row count");
        assertEquals(1_010,  locationRows.size(),  "location_samples row count");
        assertEquals(0,      errorRows.size(),     "sample_errors row count (no plausibility failures)");
        assertEquals(11_727, signalRows.size() + locationRows.size() + errorRows.size(),
                "total row count");

        // ── F10.1 content: every location row's signal_name has a location prefix ──
        List<String> locationPrefixes = Arrays.asList(
                "Vehicle.CurrentLocation.",
                "Vehicle.Fleet.Geofence.Center.");
        for (Record r : locationRows) {
            String name = (String) r.getField("signal_name");
            boolean hasPrefix = locationPrefixes.stream().anyMatch(p -> name != null && name.startsWith(p));
            assertTrue(hasPrefix,
                    "M-ROUTER: location_samples row signal_name must have a location prefix: '" + name + "'");
        }

        // ── F10.1 content: no signal row has a location signal_name ──────────
        for (Record r : signalRows) {
            String name = (String) r.getField("signal_name");
            boolean isLocationName = name != null &&
                    locationPrefixes.stream().anyMatch(name::startsWith);
            assertFalse(isLocationName,
                    "M-ROUTER: signal_samples must not contain location signal names: '" + name + "'");
        }

        // ── F10.1 content: one known fixture sample's sample_time = event_time + relative_time ──
        // Known from FweUploadDecoderTest: first sample of first upload.
        //   collectionEventTimeMs = 1_796_152_390_383
        //   relativeTimeMs        = -2_014
        //   sampleTimeMs          = 1_796_152_388_369   (collectionEventTimeMs + relativeTimeMs)
        final long knownSampleMs     = 1_796_152_388_369L;
        final long knownCollEventMs  = 1_796_152_390_383L;
        final long knownRelativeMs   = knownSampleMs - knownCollEventMs; // -2014

        boolean knownRowFound = false;
        // Scan both tables: the first sample may be routed to either depending on signal_name.
        List<Record> allDataRows = new ArrayList<>(signalRows.size() + locationRows.size());
        allDataRows.addAll(signalRows);
        allDataRows.addAll(locationRows);

        for (Record r : allDataRows) {
            Object stField = r.getField("sample_time");
            Object ceField = r.getField("collection_event_time");
            if (stField == null || ceField == null) continue;
            long stMs = toEpochMs(stField);
            long ceMs = toEpochMs(ceField);
            if (stMs == knownSampleMs && ceMs == knownCollEventMs) {
                // Verify the relationship sample_time = event_time + relative_time
                assertEquals(knownRelativeMs, stMs - ceMs,
                        "sample_time - collection_event_time must equal relative_time_ms");
                knownRowFound = true;
                break;
            }
        }
        assertTrue(knownRowFound,
                "F10.1: known fixture row (sample_time_ms=1796152388369, "
                + "collection_event_time_ms=1796152390383) not found in signal_samples or "
                + "location_samples. This row must be written by the pipeline.");
    }

    /**
     * Dedup test: feeding the fixture twice (1,010 inputs) still produces 11,727 rows.
     *
     * <p>The {@link UploadDeduplicator} suppresses uploads whose
     * content SHA-256 was already seen within its 2-hour TTL. Each fixture upload has a unique
     * SHA-256; the second batch is byte-identical to the first → all 505 second-batch uploads
     * are suppressed → still 11,727 rows in total.
     *
     * <p>Mutation M-DEDUP-MISSING: removing the UploadDeduplicator from the pipeline causes
     * the second batch to write 11,727 more rows → total 23,454 → assertion fails.
     */
    @Test
    void test_fixture_twice_still_11727_rows() throws Exception {
        List<String> lines = loadFixtureLines();
        // Double the input: same 505 lines twice in one job run
        List<String> doubled = new ArrayList<>(lines.size() * 2);
        doubled.addAll(lines);
        doubled.addAll(lines);

        StreamExecutionEnvironment env = buildEnv();

        FweSampleLakeWriter.buildPipeline(
                env,
                env.fromCollection(doubled),
                settings,
                manifestDecoder(),
                signalLoader, locationLoader, errorLoader, dtcLoader);

        env.execute("minicluster-fwe-lake-writer-dedup-test");

        long signal   = readAllRows(catalog, "signal_samples").size();
        long location = readAllRows(catalog, "location_samples").size();
        long errors   = readAllRows(catalog, "sample_errors").size();

        long total = signal + location + errors;
        System.out.printf(
                "[MiniCluster dedup] signal=%d location=%d errors=%d total=%d%n",
                signal, location, errors, total);

        // Mutation M-DEDUP-MISSING: without dedup, total would be ~23454 (double), not 11727.
        assertEquals(11_727L, total,
                "dedup: feeding fixture twice must still yield 11727 rows, not " + total);
    }

    /**
     * TableCheck runs at startup: creating a table with a wrong schema causes
     * {@code buildPipeline} to throw before the pipeline is wired.
     *
     * <p>Mutation M-TABLE-CHECK: removing the three {@code checkTable()} calls from
     * {@code buildPipeline} causes this test to fail (no exception thrown).
     */
    @Test
    void test_table_check_runs_at_startup() throws Exception {
        // Replace signal_samples with a table that has only 2 columns (wrong schema)
        catalog.dropTable(TableIdentifier.of(DB, "signal_samples"));
        Schema wrongSchema = new Schema(
                Types.NestedField.optional(1, "vehicle_id", Types.StringType.get()),
                Types.NestedField.optional(2, "wrong_col",  Types.StringType.get())
        );
        catalog.createTable(TableIdentifier.of(DB, "signal_samples"),
                wrongSchema, PartitionSpec.unpartitioned());

        // Recreate the loaders pointing at the updated catalog
        Map<String, String> catalogProps = new HashMap<>();
        catalogProps.put("warehouse", warehouseDir.getAbsolutePath());
        Configuration conf = new Configuration();
        CatalogLoader badLoader = CatalogLoader.hadoop(DB, conf, catalogProps);
        TableLoader badSignalLoader = TableLoader.fromCatalog(badLoader,
                TableIdentifier.of(DB, "signal_samples"));

        StreamExecutionEnvironment env = buildEnv();
        List<String> lines = loadFixtureLines();

        // buildPipeline must throw IllegalStateException because signal_samples has 2 columns ≠ 14
        // Mutation M-TABLE-CHECK: without TableCheck, no exception is thrown here.
        assertThrows(IllegalStateException.class,
                () -> FweSampleLakeWriter.buildPipeline(
                        env,
                        env.fromCollection(lines),
                        settings,
                        s -> new FweUploadDecoder(new NoopSignalNameResolver(), vin -> vin),
                        badSignalLoader, locationLoader, errorLoader, dtcLoader),
                "M-TABLE-CHECK: buildPipeline must throw on a wrong-schema table");
    }

    // ══════════════════════════════════════════════════════════════════════════
    // ── F10.1 must 4: every operator in buildPipeline's job graph has a UID ──
    // ══════════════════════════════════════════════════════════════════════════

    /**
     * F10.1 must 4 / F11.2 / F12.2: every operator in buildPipeline's job graph has a UID,
     * including the Kafka source stream built via {@link FweSampleLakeWriter#sourceStream}.
     *
     * <p>F12.2 refactors the source into {@code sourceStream(env, settings)} so that this
     * test and {@code main()} share the same construction path; removing {@code .uid(...)}
     * from {@code sourceStream()} fails this test (W-M2b).
     *
     * <p>Mutation M-UID: removing {@code .uid("upload-deduplicator")} leaves that
     * transformation's {@code getUid()} as {@code null}; this test catches it.
     *
     * <pre>
     * M-UID tried: removed .uid("upload-deduplicator") from buildPipeline.
     * → test_every_pipeline_operator_has_user_uid FAIL ✓ caught
     *   (UploadDeduplicator Transformation.getUid() = null; added to missingUid list)
     * Reverted: yes, before commit.
     * W-M2b tried: removed .uid("kafka-fw-telemetry-raw") from sourceStream().
     * → test_every_pipeline_operator_has_user_uid FAIL ✓ caught
     *   (source Transformation.getUid() is null; added to missingUid list)
     * Reverted: yes, before commit (F12.2).
     * </pre>
     */
    @Test
    void test_every_pipeline_operator_has_user_uid() throws Exception {
        // Plain env — we only inspect transformations, we do not execute.
        StreamExecutionEnvironment env = StreamExecutionEnvironment.getExecutionEnvironment();
        env.setParallelism(1);

        // F12.2: delegate to FweSampleLakeWriter.sourceStream() so that removing .uid() there
        // fails this test (W-M2b). Dummy bootstrap "localhost:9092" — no broker needed.
        DataStream<String> source = FweSampleLakeWriter.sourceStream(env, settings);

        // W-M2b: check the source UID directly — env.getTransformations() does not include
        // the source transformation (it is not registered via addOperator), so we check it
        // before buildPipeline() consumes it.
        assertNotNull(source.getTransformation().getUid(),
                "W-M2b: sourceStream() must set .uid('kafka-fw-telemetry-raw') on the source "
                + "transformation. Without this, Managed Flink cannot restore Kafka split "
                + "and offset state on job restart.");

        FweSampleLakeWriter.buildPipeline(
                env,
                source,
                settings,
                s -> new FweUploadDecoder(new NoopSignalNameResolver(), vin -> vin),
                signalLoader, locationLoader, errorLoader, dtcLoader);

        // Inspect every transformation added (including the source).
        // Skip PartitionTransformation (keyBy metadata; no stateful operator; no UID needed).
        List<Transformation<?>> allTransforms = env.getTransformations();
        List<String> missingUid = new ArrayList<>();
        for (Transformation<?> t : allTransforms) {
            if (t instanceof PartitionTransformation) {
                continue; // keyBy() routing — not a stateful op; UID not required.
            }
            if (t.getUid() == null) {
                missingUid.add("'" + t.getName() + "' (class=" + t.getClass().getSimpleName() + ")");
            }
        }

        // Mutation M-UID: if .uid("upload-deduplicator") is removed, the UploadDeduplicator
        // transformation has getUid()=null and is added to missingUid; assertion fails.
        assertTrue(missingUid.isEmpty(),
                "F10.1/F11.2: the following pipeline operators have no user-set UID "
                + "(drop .uid() on any of them → state restore breaks + this test catches it): "
                + missingUid);
    }

    // ══════════════════════════════════════════════════════════════════════════
    // ── W1 (T11F.1): dtc-clear-inference wired downstream of upload-deduplicator
    // ══════════════════════════════════════════════════════════════════════════

    /**
     * W1 / T11F.1: the job graph must contain a transformation with uid
     * {@code "dtc-clear-inference"} that is directly downstream of
     * {@code "upload-deduplicator"} (possibly through a keyBy
     * {@link PartitionTransformation}) and that feeds {@code "sample-rows"}.
     *
     * <p>Renaming the uid (M8) or removing the operator entirely (M7) must fail this test.
     *
     * <p>Mutation log:
     * <pre>
     * M7 (remove operator from pipeline):
     *   Change: remove .keyBy.process(new DtcClearInference()) from buildPipeline
     *   → dtcClearTx == null; assertNotNull FAIL ✓ caught
     *
     * M8 (rename uid to "dtc-clear-inference-v2"):
     *   Change: uid("dtc-clear-inference-v2") in buildPipeline
     *   → byUid.get("dtc-clear-inference") returns null; assertNotNull FAIL ✓ caught
     * </pre>
     */
    @Test
    void test_dtc_clear_inference_is_wired_downstream_of_deduplicator() throws Exception {
        StreamExecutionEnvironment env = StreamExecutionEnvironment.getExecutionEnvironment();
        env.setParallelism(1);
        DataStream<String> source = FweSampleLakeWriter.sourceStream(env, settings);
        FweSampleLakeWriter.buildPipeline(
                env, source, settings,
                s -> new FweUploadDecoder(new NoopSignalNameResolver(), vin -> vin),
                signalLoader, locationLoader, errorLoader, dtcLoader);

        // Index all transformations by uid for lookup.
        java.util.Map<String, org.apache.flink.api.dag.Transformation<?>> byUid =
                new java.util.HashMap<>();
        for (org.apache.flink.api.dag.Transformation<?> t : env.getTransformations()) {
            if (t.getUid() != null) byUid.put(t.getUid(), t);
        }

        // M7: operator absent → null
        org.apache.flink.api.dag.Transformation<?> dtcClearTx =
                byUid.get("dtc-clear-inference");
        assertNotNull(dtcClearTx,
                "M7/M8: uid 'dtc-clear-inference' not found in pipeline. "
                + "Removing or renaming the operator loses state restore compatibility.");

        org.apache.flink.api.dag.Transformation<?> dedupTx =
                byUid.get("upload-deduplicator");
        assertNotNull(dedupTx, "upload-deduplicator must exist in pipeline");

        org.apache.flink.api.dag.Transformation<?> sampleRowsTx =
                byUid.get("sample-rows");
        assertNotNull(sampleRowsTx, "sample-rows must exist in pipeline");

        // dtc-clear-inference must be directly downstream of upload-deduplicator
        // (possibly through a keyBy PartitionTransformation).
        assertTrue(isDirectlyDownstreamOf(dtcClearTx, dedupTx),
                "M7: dtc-clear-inference must be downstream of upload-deduplicator; "
                + "removing the operator makes sample-rows consume deduplicator output directly.");

        // sample-rows must be directly downstream of dtc-clear-inference.
        assertTrue(isDirectlyDownstreamOf(sampleRowsTx, dtcClearTx),
                "M7: sample-rows must be downstream of dtc-clear-inference; "
                + "removing the operator makes sample-rows consume deduplicator output.");
    }

    /**
     * Returns {@code true} when {@code downstream} has {@code expectedUpstream} in its
     * direct input chain, skipping through at most one {@link PartitionTransformation}
     * (which is what a {@code keyBy()} inserts between the upstream operator and the
     * keyed process function).
     */
    private static boolean isDirectlyDownstreamOf(
            org.apache.flink.api.dag.Transformation<?> downstream,
            org.apache.flink.api.dag.Transformation<?> expectedUpstream) {
        for (org.apache.flink.api.dag.Transformation<?> input : downstream.getInputs()) {
            if (input.equals(expectedUpstream)) return true;
            if (input instanceof PartitionTransformation) {
                for (org.apache.flink.api.dag.Transformation<?> input2 : input.getInputs()) {
                    if (input2.equals(expectedUpstream)) return true;
                }
            }
        }
        return false;
    }

    // ══════════════════════════════════════════════════════════════════════════
    // ── T5.2: DTC uploads through buildPipeline → active_dtc_snapshots ───────
    // ══════════════════════════════════════════════════════════════════════════

    /**
     * Pipeline test: three uploads (no dtc_data; dtc_data with codes; dtc_data with zero codes)
     * through {@link FweSampleLakeWriter#buildPipeline}. Reads {@code active_dtc_snapshots}
     * back via {@link IcebergGenerics#read} and asserts:
     * <ul>
     *   <li>Exactly 2 rows (the upload without dtc_data produces no row).</li>
     *   <li>The zero-codes row has an EMPTY list (not null, not absent).</li>
     *   <li>The codes row has codes {@code ["p0171","P0300","P0300"]} byte-exact and in order.</li>
     *   <li>{@code snapshot_time == collection_event_time + relative_time_ms} (exact ms).</li>
     *   <li>The other three tables (signal, location, errors) each have exactly 0 rows from
     *       these DTC-only uploads (all uploads have zero CapturedSignals).</li>
     * </ul>
     *
     * <p>spec: 2026-12-02-fwe-edge-interfaces T5.2 (pipeline path)
     *
     * <p>Mutation log:
     * <pre>
     * M-DTC-NULL-PASS (DecodeFunction passes null instead of u.activeDtcs):
     *   Change: new DecodedUpload(..., null) in DecodeFunction.map() instead of u.activeDtcs.
     *   → test_dtc_pipeline_two_rows_codes_exact_snapshot_time FAIL ✓ caught
     *     (activeDtcs stripped to null by DecodeFunction → 0 DTC rows instead of 2; assertEquals fails)
     *
     * M-DTC-KRYO-EMPTY-AS-ABSENT (Kryo writes empty list as absent):
     *   Change: DecodedUploadKryoSerializer.write() outputs hasDtcs=false for empty codes.
     *   → test_dtc_pipeline_two_rows_codes_exact_snapshot_time FAIL ✓ caught
     *     (zero-codes upload loses its activeDtcs across keyBy shuffle → 1 DTC row instead of 2)
     *
     * M-DTC-SNAP-RECV (snapshot_time taken from receivedTime):
     *   Change: dtcRow() uses ts(upload.receivedTimeMs) instead of ts(dtcs.snapshotTimeMs).
     *   → test_dtc_pipeline_two_rows_codes_exact_snapshot_time FAIL ✓ caught
     *     (snapshot_time ≠ collEventTime + relativeTimeMs; assertEquals on the ms value fails)
     *
     * M-DTC-UPPER (dtcRow() upper-cases codes):
     *   Change: code.toUpperCase() in dtcRow()'s stream map.
     *   → test_dtc_pipeline_two_rows_codes_exact_snapshot_time FAIL ✓ caught
     *     ("p0171" → "P0171" ≠ "p0171"; codes.get(0).equals("p0171") fails)
     *
     * M-DTC-DEDUP (dtcRow() de-duplicates codes):
     *   Change: LinkedHashSet to remove duplicates before building the array.
     *   → test_dtc_pipeline_two_rows_codes_exact_snapshot_time FAIL ✓ caught
     *     (3 codes deduplicated to 2 → codes.size() ≠ 3; assertEquals fails)
     * </pre>
     */
    @Test
    @SuppressWarnings("unchecked")
    void test_dtc_pipeline_two_rows_codes_exact_snapshot_time() throws Exception {
        // ── Build 3 DTC-only IoT JSON uploads ────────────────────────────────
        // All have no CapturedSignals (DTC-only); all use the wide plausibility window.
        // Using distinct vehicleIds to avoid deduplication between uploads.

        // Upload 1: no dtc_data → no DTC row
        final long collEventMs1 = 1_000_000L;
        final long receivedMs1  = 1_100_000L;
        String upload1 = dtcIotJson("DTCTEST001", receivedMs1, collEventMs1,
                null /* no DTC */);

        // Upload 2: dtc_data with codes ["p0171","P0300","P0300"] and relative_time_ms=+500
        final long collEventMs2 = 2_000_000L;
        final long receivedMs2  = 2_100_000L;
        final long relativeMs2  = 500L;
        final long expectedSnapshotMs2 = collEventMs2 + relativeMs2; // 2_000_500
        String upload2 = dtcIotJson("DTCTEST002", receivedMs2, collEventMs2,
                DtcData.newBuilder()
                        .setRelativeTimeMs(relativeMs2)
                        .addActiveDtcCodes("p0171")
                        .addActiveDtcCodes("P0300")
                        .addActiveDtcCodes("P0300")
                        .build());

        // Upload 3: dtc_data with zero codes and relative_time_ms=-100 (negative)
        final long collEventMs3 = 3_000_000L;
        final long receivedMs3  = 3_100_000L;
        final long relativeMs3  = -100L;
        final long expectedSnapshotMs3 = collEventMs3 + relativeMs3; // 2_999_900
        String upload3 = dtcIotJson("DTCTEST003", receivedMs3, collEventMs3,
                DtcData.newBuilder()
                        .setRelativeTimeMs(relativeMs3)
                        // zero active_dtc_codes entries
                        .build());

        List<String> lines = Arrays.asList(upload1, upload2, upload3);

        StreamExecutionEnvironment env = buildEnv();
        // Noop decoder (no DDB needed; vin → vin for vehicleId)
        FweSampleLakeWriter.buildPipeline(
                env,
                env.fromCollection(lines),
                settings,
                s -> new FweUploadDecoder(new NoopSignalNameResolver(), vin -> vin),
                signalLoader, locationLoader, errorLoader, dtcLoader);

        env.execute("minicluster-dtc-pipeline-test");

        // ── Read back all four tables ─────────────────────────────────────────
        List<Record> dtcRows      = readAllRows(catalog, "active_dtc_snapshots");
        List<Record> signalRows   = readAllRows(catalog, "signal_samples");
        List<Record> locationRows = readAllRows(catalog, "location_samples");
        List<Record> errorRows    = readAllRows(catalog, "sample_errors");

        System.out.printf("[MiniCluster DTC] dtc=%d signal=%d location=%d errors=%d%n",
                dtcRows.size(), signalRows.size(), locationRows.size(), errorRows.size());

        // ── Other three tables must have 0 rows (DTC-only uploads, no CapturedSignals) ──
        // M-DTC-NULL-PASS would still produce 0 signal rows, so signal check here is
        // diagnostic rather than the primary mutant catcher; the DTC row count catches it.
        assertEquals(0, signalRows.size(),   "no signal rows from DTC-only uploads");
        assertEquals(0, locationRows.size(), "no location rows from DTC-only uploads");
        assertEquals(0, errorRows.size(),    "no error rows from DTC-only uploads");

        // ── active_dtc_snapshots: exactly 2 rows ──────────────────────────────
        // M-DTC-NULL-PASS: activeDtcs stripped → 0 rows → assertEquals(2,...) FAIL ✓
        // M-DTC-KRYO-EMPTY-AS-ABSENT: empty-codes upload loses activeDtcs → 1 row → FAIL ✓
        assertEquals(2, dtcRows.size(),
                "M-DTC-NULL-PASS / M-DTC-KRYO-EMPTY-AS-ABSENT: exactly 2 DTC rows expected "
                + "(upload1 has no dtc_data → 0 rows; upload2+upload3 each produce 1 row)");

        // Sort by received_time to get a deterministic order (upload2 before upload3)
        dtcRows.sort((a, b) -> {
            OffsetDateTime ra = (OffsetDateTime) a.getField("received_time");
            OffsetDateTime rb = (OffsetDateTime) b.getField("received_time");
            return ra.compareTo(rb);
        });

        Record rowCodes = dtcRows.get(0);  // upload2: has codes
        Record rowEmpty = dtcRows.get(1);  // upload3: zero codes

        // ── Row with codes: ["p0171","P0300","P0300"] byte-exact ──────────────
        // M-DTC-UPPER: "p0171" → "P0171" → cast fails or String.equals fails ✓
        // M-DTC-DEDUP: 3 codes → 2 → size ≠ 3 ✓
        List<String> codes = (List<String>) rowCodes.getField("active_dtc_codes");
        assertNotNull(codes, "active_dtc_codes must not be null for the codes row");
        assertEquals(3, codes.size(),
                "M-DTC-DEDUP: 3 codes (p0171, P0300, P0300) must all be present");
        assertEquals("p0171", codes.get(0),
                "M-DTC-UPPER: first code must be lowercase 'p0171'; toUpperCase → FAIL ✓");
        assertEquals("P0300", codes.get(1), "second code");
        assertEquals("P0300", codes.get(2),
                "M-DTC-DEDUP: duplicate third code must be present; dedup removes it → FAIL ✓");

        // ── snapshot_time == collectionEventTimeMs + relativeTimeMs ──────────
        // M-DTC-SNAP-RECV: snapshot_time = received_time → ≠ expectedSnapshotMs2 → FAIL ✓
        OffsetDateTime snap2 = (OffsetDateTime) rowCodes.getField("snapshot_time");
        assertNotNull(snap2, "snapshot_time must not be null");
        assertEquals(expectedSnapshotMs2, snap2.toInstant().toEpochMilli(),
                "M-DTC-SNAP-RECV: snapshot_time must equal collectionEventTimeMs + relativeTimeMs "
                + "(" + collEventMs2 + " + " + relativeMs2 + " = " + expectedSnapshotMs2 + "). "
                + "Using receivedTimeMs instead would give " + receivedMs2 + " → FAIL ✓");

        OffsetDateTime recv2 = (OffsetDateTime) rowCodes.getField("received_time");
        assertEquals(receivedMs2, recv2.toInstant().toEpochMilli(), "received_time for codes row");

        // ── Row with zero codes: empty list (not null) ───────────────────────
        // M-DTC-KRYO-EMPTY-AS-ABSENT: row would be absent entirely (1 row not 2) → caught above.
        // Here we verify the codes field is an empty list, not null.
        List<String> emptyCodes = (List<String>) rowEmpty.getField("active_dtc_codes");
        assertNotNull(emptyCodes,
                "active_dtc_codes must not be null for the zero-codes row (empty list ≠ null)");
        assertEquals(0, emptyCodes.size(),
                "zero-codes row must have an empty list (not null, not absent)");

        // snapshot_time for zero-codes row: collEventMs3 + relativeMs3 (negative relative)
        OffsetDateTime snap3 = (OffsetDateTime) rowEmpty.getField("snapshot_time");
        assertEquals(expectedSnapshotMs3, snap3.toInstant().toEpochMilli(),
                "snapshot_time for zero-codes row: "
                + collEventMs3 + " + (" + relativeMs3 + ") = " + expectedSnapshotMs3);
    }

    // ── Helper: build an IoT-rule JSON string with optional DtcData ──────────

    /**
     * Builds an IoT-rule JSON string in the format expected by {@link
     * com.cms.fwedecode.FweUploadDecoder#decode(String)}.
     *
     * @param vehicleId     the VIN (also used as vehicleId since we use a noop resolver)
     * @param tsMs          the IoT Core receive timestamp in ms (outer "ts" field)
     * @param collEventMs   VehicleData.collection_event_time_ms_epoch
     * @param dtcData       DtcData proto to embed, or {@code null} for no dtc_data field
     */
    private static String dtcIotJson(String vehicleId, long tsMs, long collEventMs,
                                      DtcData dtcData) throws Exception {
        VehicleData.Builder vdBuilder = VehicleData.newBuilder()
                .setDecoderSyncId("manifest@test")
                .setCollectionEventTimeMsEpoch(collEventMs);
        if (dtcData != null) {
            vdBuilder.setDtcData(dtcData);
        }
        byte[] proto = vdBuilder.build().toByteArray();
        String b64 = java.util.Base64.getEncoder().encodeToString(proto);
        return "{\"vehicleId\":\"" + vehicleId + "\",\"ts\":" + tsMs
                + ",\"data\":\"" + b64 + "\"}";
    }
}

