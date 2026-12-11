package com.cms.fwelakewriter;

import org.apache.hadoop.conf.Configuration;
import org.apache.iceberg.PartitionSpec;
import org.apache.iceberg.Schema;
import org.apache.iceberg.Table;
import org.apache.iceberg.catalog.Namespace;
import org.apache.iceberg.catalog.TableIdentifier;
import org.apache.iceberg.exceptions.NoSuchTableException;
import org.apache.iceberg.hadoop.HadoopCatalog;
import org.apache.iceberg.types.Types;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

import java.io.File;
import java.util.List;

import static org.junit.jupiter.api.Assertions.*;

/**
 * Tests for TableCheck using a real {@link HadoopCatalog} on a temp directory.
 *
 * <p>Covers exact schema matching (names, types, order, nullability) and partition spec
 * matching. Each failure case tests a distinct category of drift.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T6.1 / review-g4-6-cycle1.md W8
 *
 * <p>Mutation log:
 * <pre>
 * M-ORDER (column comparison ignores position — uses name→type map):
 *   Change: positional loop replaced with a Map.get(name) lookup
 *   → test_reordered_column_fails FAIL ✓ caught
 *     (column 1 and 2 swapped; a by-name lookup passes, positional comparison fails)
 *
 * M-PARTITION (partition check removed entirely):
 *   Change: removed verifyPartition(...) call from verify()
 *   → test_different_partition_transform_fails FAIL ✓ caught
 *   → test_different_partition_source_column_fails FAIL ✓ caught
 * </pre>
 */
class TableCheckTest {

    @TempDir
    File warehouseDir;

    private HadoopCatalog catalog;
    private static final String DB = "testdb";

    // ── Shared expected schema: 4 columns matching the catalog table ──────────

    private static final List<TableCheck.ColumnSpec> EXPECTED_COLS = List.of(
            new TableCheck.ColumnSpec("vehicle_id",   "string",      true),
            new TableCheck.ColumnSpec("signal_name",  "string",      true),
            new TableCheck.ColumnSpec("sample_time",  "timestamptz", true),
            new TableCheck.ColumnSpec("value_double", "double",      false)
    );

    private static final List<TableCheck.PartitionFieldSpec> EXPECTED_PART = List.of(
            new TableCheck.PartitionFieldSpec("sample_time", "day")
    );

    // ── Iceberg schema that matches EXPECTED_COLS exactly ────────────────────

    private static final Schema MATCHING_SCHEMA = new Schema(
            Types.NestedField.required(1, "vehicle_id",   Types.StringType.get()),
            Types.NestedField.required(2, "signal_name",  Types.StringType.get()),
            Types.NestedField.required(3, "sample_time",  Types.TimestampType.withZone()),
            Types.NestedField.optional(4, "value_double", Types.DoubleType.get())
    );

    private static final PartitionSpec MATCHING_SPEC = PartitionSpec.builderFor(MATCHING_SCHEMA)
            .day("sample_time")
            .build();

    @BeforeEach
    void setUp() {
        Configuration conf = new Configuration();
        catalog = new HadoopCatalog(conf, warehouseDir.getAbsolutePath());
        catalog.createNamespace(Namespace.of(DB));
    }

    @AfterEach
    void tearDown() throws Exception {
        if (catalog != null) {
            catalog.close();
            catalog = null;
        }
    }

    // ── Helper: create a TableCheck wired to the HadoopCatalog ───────────────

    private TableCheck tableCheck() {
        return new TableCheck(this::getTable, DB);
    }

    private Table getTable(String databaseName, String tableName) {
        try {
            return catalog.loadTable(TableIdentifier.of(databaseName, tableName));
        } catch (NoSuchTableException e) {
            return null;
        }
    }

    private Table createTable(String name, Schema schema, PartitionSpec spec) {
        return catalog.createTable(TableIdentifier.of(DB, name), schema, spec);
    }

    // ── Passing cases ──────────────────────────────────────────────────────────

    @Test
    void test_verify_passes_when_schema_and_partition_match() {
        createTable("signal_samples", MATCHING_SCHEMA, MATCHING_SPEC);
        assertDoesNotThrow(() -> tableCheck().verify("signal_samples", EXPECTED_COLS, EXPECTED_PART));
    }

    @Test
    void test_verify_passes_with_unpartitioned_table_and_empty_expected_partition() {
        createTable("unpartitioned", MATCHING_SCHEMA, PartitionSpec.unpartitioned());
        assertDoesNotThrow(() ->
                tableCheck().verify("unpartitioned", EXPECTED_COLS, List.of()));
    }

    // ── Missing table ─────────────────────────────────────────────────────────

    @Test
    void test_verify_fails_when_table_missing() {
        IllegalStateException ex = assertThrows(IllegalStateException.class,
                () -> tableCheck().verify("nonexistent", EXPECTED_COLS, EXPECTED_PART));
        assertTrue(ex.getMessage().contains("nonexistent"),
                "error must name the missing table");
    }

    // ── Extra column ──────────────────────────────────────────────────────────

    /**
     * An Iceberg sink maps columns by position; an extra column misaligns writes.
     * Extra columns must fail, not be silently ignored.
     */
    @Test
    void test_extra_column_fails() {
        Schema extraCol = new Schema(
                Types.NestedField.required(1, "vehicle_id",   Types.StringType.get()),
                Types.NestedField.required(2, "signal_name",  Types.StringType.get()),
                Types.NestedField.required(3, "sample_time",  Types.TimestampType.withZone()),
                Types.NestedField.optional(4, "value_double", Types.DoubleType.get()),
                Types.NestedField.optional(5, "extra_column", Types.StringType.get())  // extra
        );
        createTable("signal_samples_extra", extraCol, MATCHING_SPEC);
        IllegalStateException ex = assertThrows(IllegalStateException.class,
                () -> tableCheck().verify("signal_samples_extra", EXPECTED_COLS, EXPECTED_PART));
        assertTrue(ex.getMessage().contains("5") || ex.getMessage().contains("4"),
                "error must mention the column count mismatch: " + ex.getMessage());
    }

    // ── Reordered columns ─────────────────────────────────────────────────────

    /**
     * Column order matters for RowData sinks; a reordered schema must fail.
     *
     * <p>Mutation M-ORDER: replacing the positional loop with a name→type map
     * lookup would not detect the swap → test fails → mutation caught.
     */
    @Test
    void test_reordered_column_fails() {
        // signal_name and sample_time swapped (positions 2 and 3)
        Schema reordered = new Schema(
                Types.NestedField.required(1, "vehicle_id",   Types.StringType.get()),
                Types.NestedField.required(2, "sample_time",  Types.TimestampType.withZone()),  // swapped
                Types.NestedField.required(3, "signal_name",  Types.StringType.get()),           // swapped
                Types.NestedField.optional(4, "value_double", Types.DoubleType.get())
        );
        // partition must reference an existing field id; use identity for simplicity
        PartitionSpec reorderedSpec = PartitionSpec.builderFor(reordered).day("sample_time").build();
        createTable("signal_samples_reordered", reordered, reorderedSpec);

        IllegalStateException ex = assertThrows(IllegalStateException.class,
                () -> tableCheck().verify("signal_samples_reordered", EXPECTED_COLS, EXPECTED_PART),
                "M-ORDER: a reordered schema must fail verify(). "
                + "If positional comparison is replaced with a name→type map, "
                + "the swap goes undetected → caught.");
        // The error must mention the wrong column at position 1 (0-indexed)
        assertTrue(ex.getMessage().contains("sample_time") || ex.getMessage().contains("signal_name"),
                "error must name the mismatched column: " + ex.getMessage());
    }

    // ── Wrong column type ─────────────────────────────────────────────────────

    @Test
    void test_wrong_type_fails() {
        Schema wrongType = new Schema(
                Types.NestedField.required(1, "vehicle_id",   Types.StringType.get()),
                Types.NestedField.required(2, "signal_name",  Types.StringType.get()),
                Types.NestedField.required(3, "sample_time",  Types.TimestampType.withoutZone()),  // wrong: no tz
                Types.NestedField.optional(4, "value_double", Types.DoubleType.get())
        );
        createTable("signal_samples_wrongtype", wrongType, MATCHING_SPEC);
        IllegalStateException ex = assertThrows(IllegalStateException.class,
                () -> tableCheck().verify("signal_samples_wrongtype", EXPECTED_COLS, EXPECTED_PART));
        assertTrue(ex.getMessage().contains("sample_time"),
                "error must name the column with the wrong type: " + ex.getMessage());
    }

    // ── Wrong nullability ─────────────────────────────────────────────────────

    @Test
    void test_wrong_nullability_fails() {
        // value_double is optional in the expected spec; here it's required
        Schema wrongNull = new Schema(
                Types.NestedField.required(1, "vehicle_id",   Types.StringType.get()),
                Types.NestedField.required(2, "signal_name",  Types.StringType.get()),
                Types.NestedField.required(3, "sample_time",  Types.TimestampType.withZone()),
                Types.NestedField.required(4, "value_double", Types.DoubleType.get())  // should be optional
        );
        createTable("signal_samples_wrongnull", wrongNull, MATCHING_SPEC);
        IllegalStateException ex = assertThrows(IllegalStateException.class,
                () -> tableCheck().verify("signal_samples_wrongnull", EXPECTED_COLS, EXPECTED_PART));
        assertTrue(ex.getMessage().contains("value_double"),
                "error must name the column with the wrong nullability: " + ex.getMessage());
    }

    // ── Partition spec failures ───────────────────────────────────────────────

    /**
     * A different partition transform (e.g. month instead of day) must fail.
     *
     * <p>Mutation M-PARTITION: removing the partition check entirely causes this to pass
     * → mutation caught.
     */
    @Test
    void test_different_partition_transform_fails() {
        PartitionSpec monthSpec = PartitionSpec.builderFor(MATCHING_SCHEMA).month("sample_time").build();
        createTable("signal_samples_month", MATCHING_SCHEMA, monthSpec);
        IllegalStateException ex = assertThrows(IllegalStateException.class,
                () -> tableCheck().verify("signal_samples_month", EXPECTED_COLS, EXPECTED_PART),
                "M-PARTITION: removing partition check causes this to pass → caught.");
        assertTrue(ex.getMessage().contains("month") || ex.getMessage().contains("day"),
                "error must mention the transform mismatch: " + ex.getMessage());
    }

    /**
     * A partition on a different source column (e.g. vehicle_id instead of sample_time) must fail.
     *
     * <p>Mutation M-PARTITION: same catch as above.
     */
    @Test
    void test_different_partition_source_column_fails() {
        PartitionSpec wrongSrc = PartitionSpec.builderFor(MATCHING_SCHEMA)
                .identity("vehicle_id")
                .build();
        createTable("signal_samples_wrongsrc", MATCHING_SCHEMA, wrongSrc);
        IllegalStateException ex = assertThrows(IllegalStateException.class,
                () -> tableCheck().verify("signal_samples_wrongsrc", EXPECTED_COLS, EXPECTED_PART),
                "M-PARTITION: removing partition check causes this to pass → caught.");
        assertTrue(ex.getMessage().contains("vehicle_id") || ex.getMessage().contains("sample_time"),
                "error must mention the source column mismatch: " + ex.getMessage());
    }

    @Test
    void test_unpartitioned_table_fails_when_partition_expected() {
        createTable("signal_samples_nopart", MATCHING_SCHEMA, PartitionSpec.unpartitioned());
        IllegalStateException ex = assertThrows(IllegalStateException.class,
                () -> tableCheck().verify("signal_samples_nopart", EXPECTED_COLS, EXPECTED_PART));
        assertTrue(ex.getMessage().contains("partition"),
                "error must mention partition count mismatch: " + ex.getMessage());
    }

    // ── sample_errors uses day(received_time) ─────────────────────────────────

    @Test
    void test_sample_errors_partition_on_received_time() {
        Schema errorsSchema = new Schema(
                Types.NestedField.required(1, "vehicle_id",    Types.StringType.get()),
                Types.NestedField.required(2, "error_reason",  Types.StringType.get()),
                Types.NestedField.required(3, "received_time", Types.TimestampType.withZone())
        );
        PartitionSpec receivedTimeSpec = PartitionSpec.builderFor(errorsSchema)
                .day("received_time")
                .build();
        createTable("sample_errors", errorsSchema, receivedTimeSpec);

        List<TableCheck.ColumnSpec> errorsCols = List.of(
                new TableCheck.ColumnSpec("vehicle_id",    "string",      true),
                new TableCheck.ColumnSpec("error_reason",  "string",      true),
                new TableCheck.ColumnSpec("received_time", "timestamptz", true)
        );
        List<TableCheck.PartitionFieldSpec> errorsPart = List.of(
                new TableCheck.PartitionFieldSpec("received_time", "day")
        );

        assertDoesNotThrow(() ->
                tableCheck().verify("sample_errors", errorsCols, errorsPart),
                "sample_errors must pass with day(received_time) partition");
    }
}
