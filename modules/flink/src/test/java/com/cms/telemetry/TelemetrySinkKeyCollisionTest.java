package com.cms.telemetry;

import com.cms.telemetry.sink.DynamoDBTelemetrySink;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.junit.Before;
import org.junit.Test;
import software.amazon.awssdk.awscore.exception.AwsServiceException;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.ConditionalCheckFailedException;
import software.amazon.awssdk.services.dynamodb.model.DynamoDbException;
import software.amazon.awssdk.services.dynamodb.model.PutItemRequest;
import software.amazon.awssdk.services.dynamodb.model.PutItemResponse;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.TreeMap;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

/**
 * Two FWE uploads received in the same millisecond both keep a telemetry-table row (issue
 * {@code 2026-12-07-telemetry-upload-key-collision-same-event-time}). Before the fix,
 * {@link DynamoDBTelemetrySink} wrote every record with a plain PutItem keyed on
 * ({@code vehicleId}, {@code timestamp} = IoT receive ms), so the second campaign's row replaced
 * the first.
 *
 * <p>The fake table keys rows on (vehicleId S, timestamp N) as {@code storage_stack.py} does and
 * evaluates each ConditionExpression with {@link FakeDtcDynamoDb.CondEval}. It rejects what
 * DynamoDB rejects before evaluating: a reserved word used bare ({@link FakeDtcDynamoDb#RESERVED}),
 * an undefined or unused placeholder.
 *
 * <p>Mutation log (testing.md, "Mutation testing at the green boundary"): the issue's
 * {@code report.md} § "Fix verification" lists each mutant and the tests that caught it.
 */
public class TelemetrySinkKeyCollisionTest {

    private static final String TABLE = "cms-test-storage-telemetry";
    private static final String VIN = "MRDN0000000000002";
    private static final long TS = 1796616299486L;
    private static final ObjectMapper M = new ObjectMapper();

    private FakeTelemetryTable fake;
    private DynamoDBTelemetrySink sink;

    @Before
    public void setUp() {
        fake = new FakeTelemetryTable();
        FakeTelemetryTable shared = fake;
        sink = new DynamoDBTelemetrySink(TABLE, "", () -> shared);
    }

    // ── records shaped like FWTelemetryProcessor's output ──────────────────────────────────

    private static ObjectNode fweRecord(String campaign, long ts, String signal, double value, long carTime) {
        ObjectNode r = M.createObjectNode();
        r.put("vehicleId", VIN);
        r.put("vin", VIN);
        r.put("timestamp", ts);
        r.put("source", "fleetwise");
        r.put("messageType", "TELEMETRY");
        r.put("decoderManifest", "cms-manifest-azimuth");
        r.put("campaignSyncId", campaign);
        ObjectNode sig = r.putObject("signals");
        sig.put(signal, value);
        r.put("vehicleTime", carTime);
        ObjectNode st = r.putObject("signalTimes");
        st.put(signal, carTime);
        return r;
    }

    private static final String MATH = "cms-fleet-telemetry-fwe-2a-math";
    private static final String MRET = "cms-fleet-telemetry-fwe-2a-mret";

    private void write(ObjectNode r) throws Exception {
        sink.invoke(M.writeValueAsString(r), null);
    }

    private TreeMap<Long, Map<String, AttributeValue>> rows() {
        return fake.rows.getOrDefault(VIN, new TreeMap<>());
    }

    // ── the defect ──────────────────────────────────────────────────────────────────────────

    @Test
    public void two_campaigns_received_in_the_same_ms_both_keep_a_row() throws Exception {
        write(fweRecord(MATH, TS, "Vehicle.Accel", -5.1, 1796616299480L));
        write(fweRecord(MRET, TS, "Vehicle.Decel", 1.0, 1796616299480L));

        assertEquals("both uploads stored", 2, rows().size());
        assertEquals(MATH, rows().get(TS).get("campaignSyncId").s());
        assertEquals(MRET, rows().get(TS + 1).get("campaignSyncId").s());
        assertEquals("1796616299480", rows().get(TS + 1).get("vehicleTime").n());
    }

    @Test
    public void two_campaigns_with_identical_samples_in_the_same_ms_both_keep_a_row() throws Exception {
        // Two campaigns can collect the same signal; only the campaign tells their uploads apart.
        write(fweRecord(MATH, TS, "Vehicle.Speed", 12.0, 1796616299480L));
        write(fweRecord(MRET, TS, "Vehicle.Speed", 12.0, 1796616299480L));

        assertEquals(2, rows().size());
        Set<String> campaigns = new HashSet<>();
        for (Map<String, AttributeValue> row : rows().values()) campaigns.add(row.get("campaignSyncId").s());
        assertEquals(Set.of(MATH, MRET), campaigns);
    }

    @Test
    public void two_uploads_of_one_campaign_in_the_same_ms_both_keep_a_row() throws Exception {
        // A store-and-forward burst after a reconnect: one campaign, two events, one receive ms.
        write(fweRecord(MATH, TS, "Vehicle.Accel", -5.1, 1796616200000L));
        write(fweRecord(MATH, TS, "Vehicle.Accel", -6.2, 1796616210000L));

        assertEquals(2, rows().size());
        assertEquals("1796616200000", rows().get(TS).get("vehicleTime").n());
        assertEquals("1796616210000", rows().get(TS + 1).get("vehicleTime").n());
    }

    @Test
    public void a_third_upload_moves_past_a_row_that_already_moved() throws Exception {
        write(fweRecord(MATH, TS, "Vehicle.Accel", -5.1, 1L));
        write(fweRecord(MRET, TS, "Vehicle.Decel", 1.0, 1L));         // moves to TS+1
        write(fweRecord(MATH, TS + 1, "Vehicle.Accel", -6.0, 2L));   // its own ms is taken by MRET
        assertEquals(3, rows().size());
        assertEquals(List.of(TS, TS + 1, TS + 2), new ArrayList<>(rows().keySet()));
        assertEquals(MATH, rows().get(TS + 2).get("campaignSyncId").s());
    }

    // ── idempotency ─────────────────────────────────────────────────────────────────────────

    @Test
    public void a_replay_of_both_records_adds_no_row() throws Exception {
        ObjectNode a = fweRecord(MATH, TS, "Vehicle.Accel", -5.1, 1796616299480L);
        ObjectNode b = fweRecord(MRET, TS, "Vehicle.Decel", 1.0, 1796616299480L);
        write(a);
        write(b);
        write(a);   // Flink restored from a checkpoint and sinks both again
        write(b);
        assertEquals(2, rows().size());
        assertEquals(MATH, rows().get(TS).get("campaignSyncId").s());
        assertEquals(MRET, rows().get(TS + 1).get("campaignSyncId").s());
    }

    @Test
    public void a_re_decode_with_other_signal_names_and_trip_is_the_same_upload() throws Exception {
        // FWTelemetryProcessor looks the trip up when it decodes, and names signals from the decoder
        // manifest its resolver has loaded (base names, or signal_<id> after a failed load). A
        // re-decode after a restart can differ in both; the upload is the same, so its row is
        // overwritten, not duplicated.
        ObjectNode a = fweRecord(MATH, TS, "Vehicle.Accel", -5.1, 1796616299480L);
        a.put("tripId", "trip-1");
        a.put("accelX", -5.1);   // a CMS-field alias of the named signal; a signal_<id> re-decode has none
        write(a);
        ObjectNode again = fweRecord(MATH, TS, "signal_38", -5.1, 1796616299480L);
        again.put("tripId", "trip-2");
        write(again);
        assertEquals(1, rows().size());
        assertEquals("trip-2", rows().get(TS).get("tripId").s());
        assertNull("the re-decode's row replaced the first one", rows().get(TS).get("accelX"));
    }

    @Test
    public void a_replay_of_an_upload_without_samples_adds_no_row() throws Exception {
        ObjectNode a = noSamples(fweRecord(MATH, TS, "x", 0, 0L));
        write(a);
        write(a);
        assertEquals(1, rows().size());
        ObjectNode b = a.deepCopy();
        b.put("campaignSyncId", MRET);
        write(b);
        assertEquals("another campaign's empty upload keeps its own row", 2, rows().size());
    }

    private static ObjectNode noSamples(ObjectNode r) {
        r.remove("vehicleTime");
        r.remove("signalTimes");
        ((ObjectNode) r.get("signals")).removeAll();
        return r;
    }

    @Test
    public void an_upload_without_samples_does_not_replace_a_samples_row_of_its_campaign() throws Exception {
        write(fweRecord(MATH, TS, "Vehicle.Accel", -5.1, 7L));
        write(noSamples(fweRecord(MATH, TS, "x", 0, 0L)));
        assertEquals(2, rows().size());
        assertEquals("7", rows().get(TS).get("vehicleTime").n());
        assertNull(rows().get(TS + 1).get("vehicleTime"));
    }

    @Test
    public void a_samples_upload_does_not_replace_an_empty_row_of_its_campaign() throws Exception {
        write(noSamples(fweRecord(MATH, TS, "x", 0, 0L)));
        write(fweRecord(MATH, TS, "Vehicle.Accel", -5.1, 7L));
        assertEquals(2, rows().size());
        assertNull(rows().get(TS).get("vehicleTime"));
        assertEquals("7", rows().get(TS + 1).get("vehicleTime").n());
    }

    @Test
    public void a_retry_after_a_lost_response_keeps_its_millisecond() throws Exception {
        fake.applyThenFailNextPut = true;   // applied, then the response is lost; the sink retries once
        write(fweRecord(MATH, TS, "Vehicle.Accel", -5.1, 1L));
        assertEquals(1, rows().size());
        assertTrue("retry found its own row at TS", rows().containsKey(TS));
        assertEquals(2, fake.puts.size());
    }

    // ── rows written before the fix ─────────────────────────────────────────────────────────

    private void seedOldRow(String campaign, long ts, Long vehicleTime) {
        Map<String, AttributeValue> old = new HashMap<>();
        old.put("vehicleId", AttributeValue.builder().s(VIN).build());
        old.put("timestamp", AttributeValue.builder().n(String.valueOf(ts)).build());
        if (campaign != null) old.put("campaignSyncId", AttributeValue.builder().s(campaign).build());
        if (vehicleTime != null) old.put("vehicleTime", AttributeValue.builder().n(String.valueOf(vehicleTime)).build());
        old.put("speed", AttributeValue.builder().n("1").build());
        fake.rows.computeIfAbsent(VIN, k -> new TreeMap<>()).put(ts, old);
    }

    @Test
    public void the_old_codes_row_for_the_same_upload_is_overwritten() throws Exception {
        // A replay just after the deploy finds the row the old code wrote for this record.
        seedOldRow(MATH, TS, 1L);
        write(fweRecord(MATH, TS, "Vehicle.Accel", -5.1, 1L));
        assertEquals(1, rows().size());
        assertNull("the record's row replaced it", rows().get(TS).get("speed"));
    }

    @Test
    public void an_old_row_of_another_upload_of_the_same_campaign_is_kept() throws Exception {
        seedOldRow(MATH, TS, 999L);
        write(fweRecord(MATH, TS, "Vehicle.Accel", -5.1, 1L));
        assertEquals(2, rows().size());
        assertEquals("999", rows().get(TS).get("vehicleTime").n());
        assertEquals("1", rows().get(TS + 1).get("vehicleTime").n());
    }

    @Test
    public void an_old_row_of_another_campaign_is_kept() throws Exception {
        seedOldRow(MRET, TS, 1L);
        write(fweRecord(MATH, TS, "Vehicle.Accel", -5.1, 1L));
        assertEquals(2, rows().size());
        assertEquals(MRET, rows().get(TS).get("campaignSyncId").s());
        assertEquals(MATH, rows().get(TS + 1).get("campaignSyncId").s());
    }

    @Test
    public void an_old_row_without_a_campaign_is_kept() throws Exception {
        seedOldRow(null, TS, 1L);
        write(fweRecord(MATH, TS, "Vehicle.Accel", -5.1, 1L));
        assertEquals(2, rows().size());
        assertNull(rows().get(TS).get("campaignSyncId"));
    }

    // ── bounds, attributes and the unchanged path ───────────────────────────────────────────

    @Test
    public void when_every_probed_ms_belongs_to_another_upload_nothing_is_overwritten() throws Exception {
        for (int i = 0; i < DynamoDBTelemetrySink.MAX_KEY_PROBES; i++) {
            write(fweRecord(MRET, TS + i, "Vehicle.Decel", i, 100L + i));
        }
        assertEquals(DynamoDBTelemetrySink.MAX_KEY_PROBES, rows().size());

        write(fweRecord(MATH, TS, "Vehicle.Accel", -5.1, 1L));

        assertEquals("not written", DynamoDBTelemetrySink.MAX_KEY_PROBES, rows().size());
        for (int i = 0; i < DynamoDBTelemetrySink.MAX_KEY_PROBES; i++) {
            Map<String, AttributeValue> row = rows().get(TS + i);
            assertEquals(MRET, row.get("campaignSyncId").s());
            assertEquals("row at +" + i + " untouched", String.valueOf(100L + i), row.get("vehicleTime").n());
        }
    }

    @Test
    public void a_row_stores_exactly_the_records_attributes() throws Exception {
        // No new attribute reaches readers that pass every attribute on (the telemetry-hifi-v1
        // data product, main_api's latestTelemetry fallback).
        ObjectNode a = fweRecord(MATH, TS, "Vehicle.Accel", -5.1, 1L);
        a.put("speed", 12.5);
        write(a);
        write(fweRecord(MRET, TS, "Vehicle.Decel", 1.0, 1L));   // moved row
        Set<String> expected = Set.of("vehicleId", "timestamp", "vin", "source", "messageType", "decoderManifest",
                "campaignSyncId", "vehicleTime", "speed", "ttl");
        assertEquals(expected, rows().get(TS).keySet());
        Set<String> moved = new HashSet<>(expected);
        moved.remove("speed");
        assertEquals(moved, rows().get(TS + 1).keySet());
    }

    @Test
    public void a_record_without_a_campaign_keeps_the_plain_put() throws Exception {
        ObjectNode sim = M.createObjectNode();
        sim.put("vehicleId", VIN);
        sim.put("timestamp", TS);
        sim.put("speed", 30.0);
        seedOldRow(MATH, TS, 1L);
        write(sim);
        assertEquals(1, rows().size());
        assertNull("plain put has no condition", fake.puts.get(0).conditionExpression());
        assertNull("overwrote the row, as before the fix", rows().get(TS).get("campaignSyncId"));
    }

    @Test
    public void the_conditions_use_no_reserved_word_bare() {
        // DynamoDB rejects a reserved word used as a bare name (timestamp is one). Whether DynamoDB
        // accepts and evaluates the expressions as the fake does is live_check.py ddb-proof.
        Set<String> syntax = Set.of("AND", "OR", "NOT", "ATTRIBUTE_NOT_EXISTS", "ATTRIBUTE_EXISTS");
        for (String cond : List.of(DynamoDBTelemetrySink.TAKE_SLOT_CONDITION,
                DynamoDBTelemetrySink.TAKE_SLOT_CONDITION_NO_SAMPLES)) {
            Matcher m = Pattern.compile("([:#]?)([A-Za-z_][A-Za-z0-9_]*)").matcher(cond);
            int bare = 0;
            while (m.find()) {
                String w = m.group(2).toUpperCase(Locale.ROOT);
                if (!m.group(1).isEmpty() || syntax.contains(w)) continue;
                bare++;
                assertFalse("reserved word used bare: " + m.group(2), FakeDtcDynamoDb.RESERVED.contains(w));
            }
            assertEquals(cond, 3, bare);
        }
    }

    // ── fake table ──────────────────────────────────────────────────────────────────────────

    /** cms-*-storage-telemetry: (vehicleId S, timestamp N); PutItem with ConditionExpression. */
    static final class FakeTelemetryTable implements DynamoDbClient {
        final Map<String, TreeMap<Long, Map<String, AttributeValue>>> rows = new HashMap<>();
        final List<PutItemRequest> puts = new ArrayList<>();
        /** Next PutItem is applied, then throws a non-conditional error (a lost response). */
        boolean applyThenFailNextPut = false;

        @Override
        public PutItemResponse putItem(PutItemRequest req) {
            puts.add(req);
            if (!TABLE.equals(req.tableName())) throw new AssertionError("unexpected table " + req.tableName());
            Map<String, AttributeValue> item = new HashMap<>(req.item());
            AttributeValue vid = item.get("vehicleId");
            AttributeValue ts = item.get("timestamp");
            if (vid == null || vid.s() == null) throw invalid("vehicleId must be S");
            if (ts == null || ts.n() == null) throw invalid("timestamp must be N");
            long key = Long.parseLong(ts.n());
            validate(req);
            TreeMap<Long, Map<String, AttributeValue>> part = rows.computeIfAbsent(vid.s(), k -> new TreeMap<>());
            Map<String, AttributeValue> existing = part.get(key);
            String cond = req.conditionExpression();
            if (cond != null && !new FakeDtcDynamoDb.CondEval(cond, req.expressionAttributeNames(),
                    req.expressionAttributeValues()).eval(existing)) {
                throw ConditionalCheckFailedException.builder().message("The conditional request failed").build();
            }
            part.put(key, item);
            if (applyThenFailNextPut) {
                applyThenFailNextPut = false;
                throw DynamoDbException.builder().message("fake: connection reset after the write").build();
            }
            return PutItemResponse.builder().build();
        }

        private static void validate(PutItemRequest req) {
            String cond = req.conditionExpression();
            Map<String, AttributeValue> values = req.hasExpressionAttributeValues() ? req.expressionAttributeValues() : Map.of();
            Map<String, String> names = req.hasExpressionAttributeNames() ? req.expressionAttributeNames() : Map.of();
            if (cond == null) {
                if (!values.isEmpty() || !names.isEmpty()) throw invalid("placeholders without an expression");
                return;
            }
            Matcher m = Pattern.compile("([:#]?)([A-Za-z_][A-Za-z0-9_]*)").matcher(cond);
            Set<String> usedV = new HashSet<>(), usedN = new HashSet<>();
            while (m.find()) {
                String tok = m.group(1) + m.group(2);
                if (m.group(1).equals(":")) {
                    if (!values.containsKey(tok)) throw invalid("undefined value " + tok);
                    usedV.add(tok);
                } else if (m.group(1).equals("#")) {
                    if (!names.containsKey(tok)) throw invalid("undefined name " + tok);
                    usedN.add(tok);
                } else {
                    String w = tok.toUpperCase(Locale.ROOT);
                    if (Set.of("AND", "OR", "NOT", "ATTRIBUTE_NOT_EXISTS", "ATTRIBUTE_EXISTS").contains(w)) continue;
                    if (FakeDtcDynamoDb.RESERVED.contains(w)) throw invalid("reserved keyword: " + tok);
                }
            }
            if (!usedV.equals(values.keySet())) throw invalid("unused value in " + values.keySet());
            if (!usedN.equals(names.keySet())) throw invalid("unused name in " + names.keySet());
        }

        private static AwsServiceException invalid(String msg) {
            return DynamoDbException.builder().message("ValidationException (fake): " + msg).statusCode(400).build();
        }

        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }

    @Test
    public void fake_rejects_a_reserved_word_and_unused_values() {
        try {
            fake.putItem(PutItemRequest.builder().tableName(TABLE)
                    .item(Map.of("vehicleId", AttributeValue.builder().s(VIN).build(),
                            "timestamp", AttributeValue.builder().n("1").build()))
                    .conditionExpression("attribute_not_exists(timestamp)").build());
            fail("reserved word accepted");
        } catch (DynamoDbException expected) {
            assertTrue(expected.getMessage().contains("reserved"));
        }
        try {
            fake.putItem(PutItemRequest.builder().tableName(TABLE)
                    .item(Map.of("vehicleId", AttributeValue.builder().s(VIN).build(),
                            "timestamp", AttributeValue.builder().n("1").build()))
                    .conditionExpression("attribute_not_exists(vehicleId)")
                    .expressionAttributeValues(Map.of(":h", AttributeValue.builder().s("x").build())).build());
            fail("unused value accepted");
        } catch (DynamoDbException expected) {
            assertTrue(expected.getMessage().contains("unused"));
        }
    }
}
