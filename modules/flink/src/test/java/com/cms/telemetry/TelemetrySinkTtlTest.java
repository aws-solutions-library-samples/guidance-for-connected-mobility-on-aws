package com.cms.telemetry;

import com.cms.telemetry.sink.DynamoDBTelemetrySink;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.junit.Before;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.util.Map;
import java.util.TreeMap;

import static org.junit.Assert.*;

/**
 * Every telemetry row carries a DynamoDB TTL attribute (issue: 889 842 staging rows with no TTL).
 * Covers both write paths (plain put and putUnique), clock base (write time, not vehicle time),
 * record-field suppression, DEFAULT_TTL_DAYS, and parseTtlDays validation.
 *
 * <p>Mutation log (testing.md "Mutation testing at the green boundary"):
 * T1 putUnique no ttl     → caught by put_unique_path_carries_ttl, moved_row_carries_ttl
 * T2 plain put no ttl     → caught by plain_put_path_carries_ttl
 * T3 ttl from record ts   → caught by ttl_uses_write_time_not_record_timestamp
 * T4 record ttl survives  → caught by record_ttl_field_is_overwritten_by_server_side_value, record_ttl_boolean_field_is_overwritten
 * T5 86400 → 3600         → caught by ttl_is_in_epoch_seconds, custom_ttl_days_is_used
 * T6 parseTtlDays accepts 0     → caught by parseTtlDays_zero_throws
 * T7 parseTtlDays accepts 3651  → caught by parseTtlDays_too_large_throws
 * T8 ttl in milliseconds  → caught by ttl_is_in_epoch_seconds
 */
public class TelemetrySinkTtlTest {

    private static final String TABLE = "cms-test-storage-telemetry";
    private static final String VIN = "MRDN0000000000001";
    /** Record timestamp (ms) — deliberately old so we can distinguish from write time. */
    private static final long RECORD_TS = 1_700_000_000_000L;
    /** Sink write time (ms) — clearly different from RECORD_TS. */
    private static final long WRITE_NOW = 1_700_010_000_000L;
    private static final ObjectMapper M = new ObjectMapper();

    private TelemetrySinkKeyCollisionTest.FakeTelemetryTable fake;
    private FixedClockSink sink;

    /**
     * Subclass that overrides {@link DynamoDBTelemetrySink#nowMillis()} for deterministic clock.
     * Test-only and never serialized, so its extra {@code fixedNow} field doesn't matter.
     */
    static class FixedClockSink extends DynamoDBTelemetrySink {
        private final long fixedNow;

        FixedClockSink(String table, ClientFactory factory, long fixedNow) {
            super(table, "", factory);
            this.fixedNow = fixedNow;
        }

        FixedClockSink(String table, ClientFactory factory, long fixedNow, int ttlDays) {
            super(table, "", factory, ttlDays);
            this.fixedNow = fixedNow;
        }

        @Override
        protected long nowMillis() {
            return fixedNow;
        }
    }

    @Before
    public void setUp() {
        fake = new TelemetrySinkKeyCollisionTest.FakeTelemetryTable();
        TelemetrySinkKeyCollisionTest.FakeTelemetryTable shared = fake;
        sink = new FixedClockSink(TABLE, () -> shared, WRITE_NOW);
    }

    private void write(ObjectNode r) throws Exception {
        sink.invoke(M.writeValueAsString(r), null);
    }

    private TreeMap<Long, Map<String, AttributeValue>> rows() {
        return fake.rows.getOrDefault(VIN, new TreeMap<>());
    }

    private static long expectedTtl(long writeNowMs, int ttlDays) {
        return writeNowMs / 1000 + (long) ttlDays * 86400L;
    }

    // ── MUST 1 & 2: plain put path carries TTL ───────────────────────────────────

    @Test
    public void plain_put_path_carries_ttl() throws Exception {
        ObjectNode r = M.createObjectNode();
        r.put("vehicleId", VIN);
        r.put("timestamp", RECORD_TS);
        r.put("speed", 50.0);
        write(r);
        assertEquals(1, rows().size());
        AttributeValue ttlAttr = rows().firstEntry().getValue().get("ttl");
        assertNotNull("plain put must carry ttl", ttlAttr);
        assertNotNull("ttl must be N", ttlAttr.n());
        assertEquals(expectedTtl(WRITE_NOW, DynamoDBTelemetrySink.DEFAULT_TTL_DAYS),
                Long.parseLong(ttlAttr.n()));
    }

    // ── MUST 1: putUnique path (FWE upload) carries TTL ─────────────────────────

    @Test
    public void put_unique_path_carries_ttl() throws Exception {
        ObjectNode r = M.createObjectNode();
        r.put("vehicleId", VIN);
        r.put("timestamp", RECORD_TS);
        r.put("campaignSyncId", "cms-fleet-telemetry-fwe-ttl-test");
        r.put("vehicleTime", 1L);
        write(r);
        assertEquals(1, rows().size());
        AttributeValue ttlAttr = rows().firstEntry().getValue().get("ttl");
        assertNotNull("putUnique path must carry ttl", ttlAttr);
        assertNotNull("ttl must be N", ttlAttr.n());
        assertEquals(expectedTtl(WRITE_NOW, DynamoDBTelemetrySink.DEFAULT_TTL_DAYS),
                Long.parseLong(ttlAttr.n()));
    }

    @Test
    public void moved_row_carries_ttl() throws Exception {
        // Two uploads at the same millisecond: second one is moved to TS+1 by putUnique.
        ObjectNode a = M.createObjectNode();
        a.put("vehicleId", VIN);
        a.put("timestamp", RECORD_TS);
        a.put("campaignSyncId", "cms-fleet-telemetry-fwe-ttl-a");
        a.put("vehicleTime", 1L);
        ObjectNode b = M.createObjectNode();
        b.put("vehicleId", VIN);
        b.put("timestamp", RECORD_TS);
        b.put("campaignSyncId", "cms-fleet-telemetry-fwe-ttl-b");
        b.put("vehicleTime", 2L);
        write(a);
        write(b);
        assertEquals(2, rows().size());
        long wantTtl = expectedTtl(WRITE_NOW, DynamoDBTelemetrySink.DEFAULT_TTL_DAYS);
        for (Map.Entry<Long, Map<String, AttributeValue>> e : rows().entrySet()) {
            AttributeValue ttlAttr = e.getValue().get("ttl");
            assertNotNull("every row must carry ttl (key=" + e.getKey() + ")", ttlAttr);
            assertEquals("ttl must equal write-time epoch seconds (key=" + e.getKey() + ")",
                    wantTtl, Long.parseLong(ttlAttr.n()));
        }
    }

    // ── MUST 3: TTL base is write time, not record timestamp ─────────────────────

    @Test
    public void ttl_uses_write_time_not_record_timestamp() throws Exception {
        ObjectNode r = M.createObjectNode();
        r.put("vehicleId", VIN);
        r.put("timestamp", RECORD_TS);
        write(r);
        long actualTtl = Long.parseLong(rows().firstEntry().getValue().get("ttl").n());
        long fromWriteTime = expectedTtl(WRITE_NOW, DynamoDBTelemetrySink.DEFAULT_TTL_DAYS);
        long fromRecordTs  = RECORD_TS / 1000 + (long) DynamoDBTelemetrySink.DEFAULT_TTL_DAYS * 86400L;
        assertEquals("TTL must be based on write time", fromWriteTime, actualTtl);
        assertNotEquals("TTL must NOT be based on record timestamp", fromRecordTs, actualTtl);
    }

    // ── MUST 2: a record field named "ttl" is suppressed; server-side value wins ─

    @Test
    public void record_ttl_field_is_overwritten_by_server_side_value() throws Exception {
        ObjectNode r = M.createObjectNode();
        r.put("vehicleId", VIN);
        r.put("timestamp", RECORD_TS);
        r.put("ttl", 999_999L); // vehicle-supplied ttl — must NOT survive
        write(r);
        AttributeValue ttlAttr = rows().firstEntry().getValue().get("ttl");
        assertNotNull(ttlAttr);
        long actualTtl = Long.parseLong(ttlAttr.n());
        assertNotEquals("record's numeric ttl must not survive", 999_999L, actualTtl);
        assertEquals(expectedTtl(WRITE_NOW, DynamoDBTelemetrySink.DEFAULT_TTL_DAYS), actualTtl);
    }

    @Test
    public void record_ttl_boolean_field_is_overwritten() throws Exception {
        ObjectNode r = M.createObjectNode();
        r.put("vehicleId", VIN);
        r.put("timestamp", RECORD_TS);
        r.put("ttl", true); // vehicle-supplied boolean ttl — must NOT survive
        write(r);
        AttributeValue ttlAttr = rows().firstEntry().getValue().get("ttl");
        assertNotNull(ttlAttr);
        assertNotNull("server-side ttl must be N", ttlAttr.n());
        assertNull("record's boolean ttl must not survive", ttlAttr.bool());
    }

    @Test
    public void record_ttl_string_field_is_overwritten() throws Exception {
        ObjectNode r = M.createObjectNode();
        r.put("vehicleId", VIN);
        r.put("timestamp", RECORD_TS);
        r.put("ttl", "never-expire"); // vehicle-supplied string ttl
        write(r);
        AttributeValue ttlAttr = rows().firstEntry().getValue().get("ttl");
        assertNotNull(ttlAttr);
        assertNotNull("server-side ttl must be N", ttlAttr.n());
        assertNull("record's string ttl must not survive", ttlAttr.s());
    }

    // ── MUST 3 & 5: DEFAULT_TTL_DAYS = 90, factor is 86400 (not 3600) ───────────

    @Test
    public void default_ttl_days_is_90() {
        assertEquals(90, DynamoDBTelemetrySink.DEFAULT_TTL_DAYS);
    }

    @Test
    public void ttl_is_in_epoch_seconds() throws Exception {
        // If TTL were in ms it would be ~1.7e15; epoch seconds for year 2023 are ~1.7e9.
        // If the multiplier were 3600 instead of 86400 the value would be much smaller.
        ObjectNode r = M.createObjectNode();
        r.put("vehicleId", VIN);
        r.put("timestamp", RECORD_TS);
        write(r);
        long ttl = Long.parseLong(rows().firstEntry().getValue().get("ttl").n());
        long nowSec = WRITE_NOW / 1000;
        // Exact check: nowSec + 90 * 86400
        assertEquals("TTL must be nowSec + DEFAULT_TTL_DAYS * 86400",
                nowSec + 90L * 86400L, ttl);
        // Cross-check: not milliseconds, not hours
        assertTrue("TTL must be in epoch seconds (< 1e12)", ttl < 1_000_000_000_000L);
        assertNotEquals("factor must be 86400 not 3600", nowSec + 90L * 3600L, ttl);
    }

    // ── MUST 3: custom ttlDays constructor ───────────────────────────────────────

    @Test
    public void custom_ttl_days_is_used() throws Exception {
        TelemetrySinkKeyCollisionTest.FakeTelemetryTable f2 = new TelemetrySinkKeyCollisionTest.FakeTelemetryTable();
        FixedClockSink s2 = new FixedClockSink(TABLE, () -> f2, WRITE_NOW, 30);
        ObjectNode r = M.createObjectNode();
        r.put("vehicleId", VIN);
        r.put("timestamp", RECORD_TS);
        s2.invoke(M.writeValueAsString(r), null);
        long ttl = Long.parseLong(f2.rows.get(VIN).firstEntry().getValue().get("ttl").n());
        assertEquals(WRITE_NOW / 1000 + 30L * 86400L, ttl);
    }

    // ── MUST 4: parseTtlDays ─────────────────────────────────────────────────────

    @Test
    public void parseTtlDays_null_returns_90() {
        assertEquals(90, TelemetryDataProcessor.parseTtlDays(null));
    }

    @Test
    public void parseTtlDays_valid_range() {
        assertEquals(1, TelemetryDataProcessor.parseTtlDays("1"));
        assertEquals(90, TelemetryDataProcessor.parseTtlDays("90"));
        assertEquals(3650, TelemetryDataProcessor.parseTtlDays("3650"));
    }

    @Test
    public void parseTtlDays_zero_throws() {
        try {
            TelemetryDataProcessor.parseTtlDays("0");
            fail("should throw");
        } catch (IllegalArgumentException e) {
            assertTrue(e.getMessage().contains("TELEMETRY_TTL_DAYS"));
        }
    }

    @Test
    public void parseTtlDays_negative_throws() {
        try {
            TelemetryDataProcessor.parseTtlDays("-1");
            fail("should throw");
        } catch (IllegalArgumentException e) {
            assertTrue(e.getMessage().contains("TELEMETRY_TTL_DAYS"));
        }
    }

    @Test
    public void parseTtlDays_too_large_throws() {
        try {
            TelemetryDataProcessor.parseTtlDays("3651");
            fail("should throw");
        } catch (IllegalArgumentException e) {
            assertTrue(e.getMessage().contains("TELEMETRY_TTL_DAYS"));
        }
    }

    @Test
    public void parseTtlDays_non_integer_throws() {
        try {
            TelemetryDataProcessor.parseTtlDays("90d");
            fail("should throw");
        } catch (IllegalArgumentException e) {
            assertTrue(e.getMessage().contains("TELEMETRY_TTL_DAYS"));
        }
    }

    @Test
    public void parseTtlDays_empty_string_throws() {
        try {
            TelemetryDataProcessor.parseTtlDays("");
            fail("should throw");
        } catch (IllegalArgumentException e) {
            assertTrue(e.getMessage().contains("TELEMETRY_TTL_DAYS"));
        }
    }

    @Test
    public void parseTtlDays_blank_string_throws() {
        try {
            TelemetryDataProcessor.parseTtlDays(" ");
            fail("should throw");
        } catch (IllegalArgumentException e) {
            assertTrue(e.getMessage().contains("TELEMETRY_TTL_DAYS"));
        }
    }

    // ── MUST 4: the app property reaches the sink the job builds ─────────────────

    @Test
    public void buildSink_uses_the_ttl_property_and_table() {
        java.util.Map<String, String> props = new java.util.HashMap<>();
        props.put("TELEMETRY_TTL_DAYS", "30");
        props.put("TABLE_NAME", "cms-test-storage-telemetry");
        DynamoDBTelemetrySink s = TelemetryDataProcessor.buildSink(
                org.apache.flink.api.java.utils.ParameterTool.fromMap(props));
        assertEquals(30, s.ttlDays());
        assertEquals("cms-test-storage-telemetry", s.tableName());
    }

    @Test
    public void buildSink_without_the_property_uses_90_days() {
        DynamoDBTelemetrySink s = TelemetryDataProcessor.buildSink(
                org.apache.flink.api.java.utils.ParameterTool.fromMap(new java.util.HashMap<>()));
        assertEquals(90, s.ttlDays());
    }

    @Test
    public void buildSink_refuses_a_bad_property() {
        java.util.Map<String, String> props = new java.util.HashMap<>();
        props.put("TELEMETRY_TTL_DAYS", "0");
        try {
            TelemetryDataProcessor.buildSink(org.apache.flink.api.java.utils.ParameterTool.fromMap(props));
            fail("should throw");
        } catch (IllegalArgumentException e) {
            assertTrue(e.getMessage().contains("TELEMETRY_TTL_DAYS"));
        }
    }

    // ── MUST 3: sink constructor validates ttlDays ───────────────────────────────

    @Test
    public void sink_rejects_zero_ttl_days() {
        try {
            new DynamoDBTelemetrySink(TABLE, "", null, 0);
            fail("should throw");
        } catch (IllegalArgumentException e) {
            assertTrue(e.getMessage().contains("TELEMETRY_TTL_DAYS"));
        }
    }

    @Test
    public void sink_rejects_too_large_ttl_days() {
        try {
            new DynamoDBTelemetrySink(TABLE, "", null, 3651);
            fail("should throw");
        } catch (IllegalArgumentException e) {
            assertTrue(e.getMessage().contains("TELEMETRY_TTL_DAYS"));
        }
    }

    @Test
    public void sink_accepts_boundary_ttl_days() {
        // Boundaries [1, 3650] must not throw.
        new DynamoDBTelemetrySink(TABLE, "", null, 1);
        new DynamoDBTelemetrySink(TABLE, "", null, 3650);
    }
}
