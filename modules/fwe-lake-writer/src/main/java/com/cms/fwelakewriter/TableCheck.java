package com.cms.fwelakewriter;

import org.apache.iceberg.PartitionField;
import org.apache.iceberg.Schema;
import org.apache.iceberg.Table;
import org.apache.iceberg.types.Types;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import java.util.ArrayList;
import java.util.List;

/**
 * Verifies that the lake Iceberg tables exist and have <em>exactly</em> the expected
 * schema before the lake writer starts writing data.
 *
 * <p>Called once at Flink operator initialization.  Fails fast (throws) if:
 * <ul>
 *   <li>A table is missing (custom-resource Lambda hasn't run yet, or failed)</li>
 *   <li>The column count, order, name, type, or required/optional flag differs</li>
 *   <li>The partition spec differs (transform name or source column name)</li>
 * </ul>
 *
 * <p>An exact match is required because a {@link org.apache.iceberg.flink.sink.IcebergSink}
 * maps columns by position (via RowData); an extra or reordered column silently misaligns writes.
 *
 * <p>The schema is read from the live Iceberg {@link Table} returned by {@link TableProvider},
 * not from Glue column strings.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T6.1 / review-g4-6-cycle1.md W8
 *
 * <p>Mutation log (testing.md § "Mutation testing at the green boundary"):
 * <pre>
 * M-ORDER (compare by name only, ignoring position):
 *   Change: replace positional loop with a name→type map comparison
 *   → test_reordered_column_fails FAIL ✓ caught
 *
 * M-PARTITION (partition check removed):
 *   Change: skip partition spec comparison entirely
 *   → test_different_partition_fails FAIL ✓ caught
 * </pre>
 */
public final class TableCheck {

    private static final Logger LOG = LoggerFactory.getLogger(TableCheck.class);

    /**
     * Returns the Iceberg {@link Table} for a given database + table name, or {@code null}
     * if the table does not exist.
     */
    public interface TableProvider {
        /**
         * @param databaseName Glue database / Iceberg namespace name
         * @param tableName    table name within the database
         * @return the live Iceberg table, or {@code null} if it does not exist
         */
        Table getTable(String databaseName, String tableName);
    }

    /** Expected column spec: positional name, Iceberg type string, and required/optional flag. */
    public static final class ColumnSpec {
        public final String name;
        /**
         * Iceberg type as returned by {@link org.apache.iceberg.types.Type#toString()}
         * (e.g. {@code "string"}, {@code "timestamptz"}, {@code "double"}, {@code "long"}).
         */
        public final String icebergType;
        /** {@code true} if the field is {@code required} (NOT NULL); {@code false} if optional. */
        public final boolean required;

        public ColumnSpec(String name, String icebergType, boolean required) {
            this.name       = name;
            this.icebergType = icebergType;
            this.required   = required;
        }
    }

    /** Expected partition field: source column name and transform name. */
    public static final class PartitionFieldSpec {
        /** Column name in the schema that this partition field is derived from. */
        public final String sourceColumnName;
        /**
         * Transform name as returned by
         * {@link org.apache.iceberg.transforms.Transform#toString()}
         * (e.g. {@code "day"}, {@code "identity"}, {@code "month"}).
         */
        public final String transformName;

        public PartitionFieldSpec(String sourceColumnName, String transformName) {
            this.sourceColumnName = sourceColumnName;
            this.transformName    = transformName;
        }
    }

    private final TableProvider provider;
    private final String databaseName;

    public TableCheck(TableProvider provider, String databaseName) {
        this.provider     = provider;
        this.databaseName = databaseName;
    }

    /**
     * Verifies the table exists and matches the expected schema and partition spec exactly.
     *
     * @param tableName          Glue / Iceberg table name
     * @param expectedColumns    ordered list of expected columns (position-sensitive)
     * @param expectedPartition  ordered list of expected partition fields
     * @throws IllegalStateException if the table is missing or any comparison fails
     */
    public void verify(
            String tableName,
            List<ColumnSpec> expectedColumns,
            List<PartitionFieldSpec> expectedPartition) {

        Table table = provider.getTable(databaseName, tableName);
        if (table == null) {
            throw new IllegalStateException(
                    "FWE lake table '" + tableName + "' does not exist in database '"
                    + databaseName + "'. The custom-resource Lambda (FweLakeTables) "
                    + "must run before the lake writer starts.");
        }

        verifySchema(tableName, table.schema(), expectedColumns);
        verifyPartition(tableName, table.schema(), table.spec(), expectedPartition);

        LOG.info("TableCheck: '{}' verified ({} columns, {} partition fields)",
                tableName, expectedColumns.size(), expectedPartition.size());
    }

    // ── Schema comparison ──────────────────────────────────────────────────────

    private void verifySchema(String tableName, Schema actualSchema, List<ColumnSpec> expected) {
        List<Types.NestedField> actual = actualSchema.columns();
        List<String> errors = new ArrayList<>();

        // Mutation M-ORDER: replacing this positional comparison with a name→type map
        // lookup would miss column reorderings; test_reordered_column_fails catches it.
        if (actual.size() != expected.size()) {
            throw new IllegalStateException(
                    "FWE lake table '" + tableName + "' has " + actual.size()
                    + " columns but " + expected.size() + " expected."
                    + " Actual: " + columnNames(actual)
                    + ". Expected: " + expectedNames(expected) + ".");
        }

        for (int i = 0; i < expected.size(); i++) {
            ColumnSpec exp = expected.get(i);
            Types.NestedField act = actual.get(i);

            if (!act.name().equals(exp.name)) {
                errors.add("column[" + i + "]: name expected '" + exp.name
                        + "' but was '" + act.name() + "'");
            } else {
                // Type comparison uses Iceberg's canonical toString() (lowercase, e.g. "timestamptz").
                String actualType = act.type().toString();
                if (!actualType.equals(exp.icebergType)) {
                    errors.add("column '" + act.name() + "': type expected '" + exp.icebergType
                            + "' but was '" + actualType + "'");
                }
                boolean actualRequired = act.isRequired();
                if (actualRequired != exp.required) {
                    errors.add("column '" + act.name() + "': required expected " + exp.required
                            + " but was " + actualRequired);
                }
            }
        }

        if (!errors.isEmpty()) {
            throw new IllegalStateException(
                    "FWE lake table '" + tableName + "' schema mismatch: " + errors);
        }
    }

    // ── Partition comparison ───────────────────────────────────────────────────

    private void verifyPartition(
            String tableName,
            Schema schema,
            org.apache.iceberg.PartitionSpec spec,
            List<PartitionFieldSpec> expected) {

        List<PartitionField> actual = spec.fields();
        List<String> errors = new ArrayList<>();

        // Mutation M-PARTITION: removing this block skips the partition check;
        // test_different_partition_fails catches it.
        if (actual.size() != expected.size()) {
            throw new IllegalStateException(
                    "FWE lake table '" + tableName + "' has " + actual.size()
                    + " partition field(s) but " + expected.size() + " expected.");
        }

        for (int i = 0; i < expected.size(); i++) {
            PartitionFieldSpec exp = expected.get(i);
            PartitionField act = actual.get(i);

            // Resolve the source field name from the table's schema.
            Types.NestedField sourceField = schema.findField(act.sourceId());
            String actualSourceName = sourceField == null ? "<unknown-id-" + act.sourceId() + ">"
                    : sourceField.name();
            String actualTransform = act.transform().toString();

            if (!actualSourceName.equals(exp.sourceColumnName)) {
                errors.add("partition[" + i + "]: source column expected '"
                        + exp.sourceColumnName + "' but was '" + actualSourceName + "'");
            }
            if (!actualTransform.equals(exp.transformName)) {
                errors.add("partition[" + i + "]: transform expected '"
                        + exp.transformName + "' but was '" + actualTransform + "'");
            }
        }

        if (!errors.isEmpty()) {
            throw new IllegalStateException(
                    "FWE lake table '" + tableName + "' partition spec mismatch: " + errors);
        }
    }

    // ── Helpers ───────────────────────────────────────────────────────────────

    private static List<String> columnNames(List<Types.NestedField> fields) {
        List<String> names = new ArrayList<>(fields.size());
        for (Types.NestedField f : fields) names.add(f.name());
        return names;
    }

    private static List<String> expectedNames(List<ColumnSpec> specs) {
        List<String> names = new ArrayList<>(specs.size());
        for (ColumnSpec s : specs) names.add(s.name);
        return names;
    }
}
