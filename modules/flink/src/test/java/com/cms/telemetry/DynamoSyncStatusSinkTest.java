package com.cms.telemetry;

import com.cms.telemetry.CheckinReconciler.CarState;
import com.cms.telemetry.CheckinReconciler.Status;
import org.junit.Test;
import software.amazon.awssdk.awscore.exception.AwsErrorDetails;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.util.*;
import java.util.stream.Collectors;

import static org.junit.Assert.*;

/**
 * Tests for {@link DynamoSyncStatusSink}.
 *
 * Uses a {@code FakeDynamo} that records every {@link UpdateItemRequest} and
 * can be told to throw {@link ConditionalCheckFailedException} or any other exception.
 */
public class DynamoSyncStatusSinkTest {

    // ─────────────────────────────────────────────────────────────────────────
    // Fake DynamoDB client
    // ─────────────────────────────────────────────────────────────────────────

    static class FakeDynamo implements DynamoDbClient {
        final List<UpdateItemRequest> calls = new ArrayList<>();
        private RuntimeException throwNext = null;

        /** Make the next call (or all calls, if repeat=true) throw this exception. */
        void throwOnNext(RuntimeException e) { this.throwNext = e; }

        @Override
        public UpdateItemResponse updateItem(UpdateItemRequest req) {
            if (throwNext != null) {
                RuntimeException ex = throwNext;
                throwNext = null;
                throw ex;
            }
            // DynamoDB refuses a request whose ExpressionAttributeNames/Values carry a key no expression uses
            // ("Value provided in ExpressionAttributeNames unused in expressions"). The live run of
            // DynamoSyncStatusSinkLiveTest found the sink doing that on a first writeRowSyncId; check it here too.
            String exprs = String.valueOf(req.updateExpression()) + " " + String.valueOf(req.conditionExpression());
            List<String> keys = new ArrayList<>();
            if (req.expressionAttributeNames() != null) keys.addAll(req.expressionAttributeNames().keySet());
            if (req.expressionAttributeValues() != null) keys.addAll(req.expressionAttributeValues().keySet());
            for (String k : keys) {
                if (!java.util.regex.Pattern.compile(java.util.regex.Pattern.quote(k) + "(?![A-Za-z0-9_])")
                        .matcher(exprs).find()) {
                    throw DynamoDbException.builder()
                            .message("Value provided in ExpressionAttributeNames/Values unused in expressions: " + k)
                            .build();
                }
            }
            calls.add(req);
            return UpdateItemResponse.builder().build();
        }

        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }

    private static ConditionalCheckFailedException conditionalFail() {
        return ConditionalCheckFailedException.builder()
                .message("The conditional request failed")
                .awsErrorDetails(AwsErrorDetails.builder()
                        .errorCode("ConditionalCheckFailedException")
                        .errorMessage("The conditional request failed")
                        .build())
                .build();
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Helpers
    // ─────────────────────────────────────────────────────────────────────────

    private static Map<String, AttributeValue> vehicleRow(String campaignId) {
        Map<String, AttributeValue> row = new LinkedHashMap<>();
        row.put("campaignId", AttributeValue.fromS(campaignId));
        row.put("targetArn",  AttributeValue.fromS("vehicle:VIN001"));
        return row;
    }

    private static Map<String, AttributeValue> allRow(String campaignId) {
        Map<String, AttributeValue> row = new LinkedHashMap<>();
        row.put("campaignId", AttributeValue.fromS(campaignId));
        row.put("targetArn",  AttributeValue.fromS("all"));
        return row;
    }

    private static Map<String, AttributeValue> rowWithSyncId(String campaignId, String syncId, long since) {
        Map<String, AttributeValue> row = vehicleRow(campaignId);
        row.put("syncId",      AttributeValue.fromS(syncId));
        row.put("syncIdSince", AttributeValue.fromN(Long.toString(since)));
        return row;
    }

    private static CarState healthy(String carSyncId, long since) {
        return new CarState(Status.HEALTHY, carSyncId, since, null);
    }
    private static CarState pending(String reason) {
        return new CarState(Status.PENDING, null, 0, reason);
    }
    private static CarState notSent(String reason) {
        return new CarState(Status.NOT_SENT, null, 0, reason);
    }

    private static void assertExistsCondition(UpdateItemRequest req) {
        assertEquals("attribute_exists(#cid)", req.conditionExpression());
        assertTrue("missing #cid in EAN", req.expressionAttributeNames().containsKey("#cid"));
        assertEquals("campaignId", req.expressionAttributeNames().get("#cid"));
    }

    private static String eavString(UpdateItemRequest req, String placeholder) {
        AttributeValue av = req.expressionAttributeValues().get(placeholder);
        assertNotNull("missing EAV " + placeholder, av);
        return av.s();
    }

    private static long eavLong(UpdateItemRequest req, String placeholder) {
        AttributeValue av = req.expressionAttributeValues().get(placeholder);
        assertNotNull("missing EAV " + placeholder, av);
        return Long.parseLong(av.n());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // writeCarStatus — vehicle row
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void testVehicleRow_healthyState_setsAllFields() {
        FakeDynamo fake = new FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");
        CarState state = healthy("cam@abc123", 500_000L);

        sink.writeCarStatus(vehicleRow("C1"), "VIN001", state,
                            900_000L,
                            Collections.emptyList(),
                            Collections.emptyList());

        assertEquals(1, fake.calls.size());
        UpdateItemRequest req = fake.calls.get(0);

        assertExistsCondition(req);
        // syncStatus
        assertEquals("HEALTHY", eavString(req, ":ss"));
        // lastCheckinAt
        assertEquals(900_000L, eavLong(req, ":lca"));
        // lastSyncedAt is ISO-8601 of lastCheckinAt
        assertTrue(req.expressionAttributeValues().get(":lsa").s().startsWith("1970-01-01"));
        // carSyncId present
        assertEquals("cam@abc123", eavString(req, ":csi"));
        // carSyncSince present
        assertEquals(500_000L, eavLong(req, ":css"));
        // syncReason removed (null state)
        assertTrue(req.updateExpression().contains("REMOVE"));
        assertTrue(req.updateExpression().contains("#sr"));
        // expression uses all reserved-word aliases
        assertTrue(req.expressionAttributeNames().containsKey("#ss"));
        assertTrue(req.expressionAttributeNames().containsKey("#lca"));
        assertTrue(req.expressionAttributeNames().containsKey("#lsa"));
    }

    @Test
    public void testVehicleRow_withUndecodableAndDuplicates() {
        FakeDynamo fake = new FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");

        sink.writeCarStatus(vehicleRow("C2"), "VIN001", healthy("x", 1L),
                            2000L,
                            Arrays.asList(300, 301),
                            Arrays.asList(42));

        UpdateItemRequest req = fake.calls.get(0);
        // undecodableSignals list
        AttributeValue uds = req.expressionAttributeValues().get(":uds");
        assertNotNull(uds);
        assertEquals(2, uds.l().size());
        assertEquals("300", uds.l().get(0).n());
        // duplicateSignals list
        AttributeValue dups = req.expressionAttributeValues().get(":dups");
        assertNotNull(dups);
        assertEquals("42", dups.l().get(0).n());
    }

    @Test
    public void testVehicleRow_nullOptionalFields_producesRemove() {
        FakeDynamo fake = new FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");
        // pending: carSyncId=null, carSyncSince=0, syncReason set
        CarState state = pending("not yet synced");

        sink.writeCarStatus(vehicleRow("C3"), "VIN001", state,
                            1000L, Collections.emptyList(), Collections.emptyList());

        UpdateItemRequest req = fake.calls.get(0);
        // syncReason should be SET
        assertTrue(req.expressionAttributeValues().containsKey(":sr"));
        // carSyncId should be REMOVEd
        assertTrue(req.updateExpression().contains("REMOVE"));
        assertTrue(req.updateExpression().contains("#csi"));
    }

    @Test
    public void testVehicleRow_otherTargetArn_doesNothing() {
        FakeDynamo fake = new FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");
        Map<String, AttributeValue> row = new LinkedHashMap<>();
        row.put("campaignId", AttributeValue.fromS("C99"));
        row.put("targetArn",  AttributeValue.fromS("template"));

        sink.writeCarStatus(row, "VIN001", healthy("x", 1L),
                            1000L, Collections.emptyList(), Collections.emptyList());

        assertEquals(0, fake.calls.size());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // writeCarStatus — `all` row
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void testAllRow_twoUpdates_initAndSet() {
        FakeDynamo fake = new FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");

        sink.writeCarStatus(allRow("C10"), "VIN002", healthy("x@h", 100L),
                            200L, Collections.emptyList(), Collections.emptyList());

        // T4.3b: all row writes only lastCheckinAt (no carSync map)
        assertEquals("all row must produce exactly 1 UpdateItem call", 1, fake.calls.size());

        UpdateItemRequest req = fake.calls.get(0);
        assertExistsCondition(req);
        // must write lastCheckinAt
        assertNotNull("lastCheckinAt (:lca) must be written", req.expressionAttributeValues().get(":lca"));
        assertEquals("200", req.expressionAttributeValues().get(":lca").n());
        // W4: exact expression — SET #lca = :lca, nothing else (no ADD syncedCount or other clauses)
        assertEquals("exact update expression for all row", "SET #lca = :lca", req.updateExpression());
        // W4: exact EAN keys — only #cid (condition) and #lca
        assertEquals("exact EAN keys", new HashSet<>(Arrays.asList("#cid", "#lca")), req.expressionAttributeNames().keySet());
        // W4: exact EAV keys — only :lca
        assertEquals("exact EAV keys", Collections.singleton(":lca"), req.expressionAttributeValues().keySet());
        // must NOT write carSync map
        assertFalse("all row must not write carSync map",
                req.expressionAttributeNames().containsValue("carSync"));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // writeRowSyncId
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void testWriteRowSyncId_firstTime_noHistory() {
        FakeDynamo fake = new FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");
        // row has no stored syncId
        sink.writeRowSyncId(vehicleRow("C20"), "cam@new001", 5000L);

        assertEquals(1, fake.calls.size());
        UpdateItemRequest req = fake.calls.get(0);
        assertExistsCondition(req);
        assertEquals("cam@new001", eavString(req, ":sid"));
        assertEquals(5000L, eavLong(req, ":now"));
        // no history written
        assertFalse(req.expressionAttributeValues().containsKey(":pids"));
        // expression covers syncId and syncIdSince
        assertTrue(req.updateExpression().contains("#sid"));
        assertTrue(req.updateExpression().contains("#sis"));
    }

    @Test
    public void testWriteRowSyncId_withPreviousId_prependsHistory() {
        FakeDynamo fake = new FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");
        Map<String, AttributeValue> row = rowWithSyncId("C21", "cam@old001", 1000L);

        sink.writeRowSyncId(row, "cam@new002", 9000L);

        UpdateItemRequest req = fake.calls.get(0);
        AttributeValue pids = req.expressionAttributeValues().get(":pids");
        assertNotNull(pids);
        assertEquals(1, pids.l().size());
        Map<String, AttributeValue> entry = pids.l().get(0).m();
        assertEquals("cam@old001", entry.get("syncId").s());
        assertEquals("1000", entry.get("since").n());
        assertEquals("9000", entry.get("until").n());
    }

    @Test
    public void testWriteRowSyncId_historyCapAt10() {
        FakeDynamo fake = new FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");

        // Build row with 10 existing history entries
        List<AttributeValue> existing = new ArrayList<>();
        for (int i = 0; i < 10; i++) {
            Map<String, AttributeValue> e = new LinkedHashMap<>();
            e.put("syncId", AttributeValue.fromS("cam@old" + i));
            e.put("since",  AttributeValue.fromN(String.valueOf(100L * i)));
            e.put("until",  AttributeValue.fromN(String.valueOf(100L * (i + 1))));
            existing.add(AttributeValue.fromM(e));
        }
        Map<String, AttributeValue> row = rowWithSyncId("C22", "cam@prev", 999L);
        row.put("previousSyncIds", AttributeValue.fromL(existing));

        sink.writeRowSyncId(row, "cam@new99", 2000L);

        UpdateItemRequest req = fake.calls.get(0);
        AttributeValue pids = req.expressionAttributeValues().get(":pids");
        assertNotNull(pids);
        // new entry + 9 of the existing 10 = 10 total
        assertEquals(10, pids.l().size());
        // first entry is the just-displaced "prev"
        assertEquals("cam@prev", pids.l().get(0).m().get("syncId").s());
    }

    @Test
    public void testWriteRowSyncId_historyNewestFirst() {
        FakeDynamo fake = new FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");
        Map<String, AttributeValue> row = rowWithSyncId("C23", "cam@old", 1000L);
        // one existing entry
        Map<String, AttributeValue> e = new LinkedHashMap<>();
        e.put("syncId", AttributeValue.fromS("cam@older"));
        e.put("since",  AttributeValue.fromN("500"));
        e.put("until",  AttributeValue.fromN("1000"));
        row.put("previousSyncIds",
                AttributeValue.fromL(Collections.singletonList(AttributeValue.fromM(e))));

        sink.writeRowSyncId(row, "cam@new", 2000L);

        List<AttributeValue> pids = fake.calls.get(0).expressionAttributeValues().get(":pids").l();
        assertEquals(2, pids.size());
        // newest first
        assertEquals("cam@old",   pids.get(0).m().get("syncId").s());
        assertEquals("cam@older", pids.get(1).m().get("syncId").s());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Existence condition — mutant 1: drop condition → test catches it
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void testExistenceConditionPresent_vehicleRow() {
        FakeDynamo fake = new FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");
        sink.writeCarStatus(vehicleRow("C30"), "VIN001", healthy("x", 1L),
                            100L, Collections.emptyList(), Collections.emptyList());

        String cond = fake.calls.get(0).conditionExpression();
        assertNotNull("condition must be set", cond);
        assertTrue("must reference #cid", cond.contains("#cid"));
        assertTrue("must be attribute_exists check", cond.contains("attribute_exists"));
    }

    @Test
    public void testExistenceConditionPresent_syncId() {
        FakeDynamo fake = new FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");
        sink.writeRowSyncId(vehicleRow("C31"), "cam@x", 100L);

        String cond = fake.calls.get(0).conditionExpression();
        assertNotNull(cond);
        assertTrue(cond.contains("attribute_exists"));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // ConditionalCheckFailedException → swallowed silently (no throw, no call recorded)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void testConditionalFail_swallowed_writeCarStatus() {
        FakeDynamo fake = new FakeDynamo();
        fake.throwOnNext(conditionalFail());
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");
        // must not throw
        sink.writeCarStatus(vehicleRow("C40"), "VIN001", healthy("x", 1L),
                            100L, Collections.emptyList(), Collections.emptyList());
        assertEquals(0, fake.calls.size());
    }

    @Test
    public void testConditionalFail_swallowed_writeRowSyncId() {
        FakeDynamo fake = new FakeDynamo();
        fake.throwOnNext(conditionalFail());
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");
        sink.writeRowSyncId(vehicleRow("C41"), "cam@x", 100L);
        assertEquals(0, fake.calls.size());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Other exception → logged, not thrown, no call recorded
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void testOtherException_loggedNotThrown() {
        FakeDynamo fake = new FakeDynamo();
        fake.throwOnNext(new RuntimeException("transient network error"));
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");
        // must not throw
        sink.writeCarStatus(vehicleRow("C50"), "VIN001", healthy("x", 1L),
                            100L, Collections.emptyList(), Collections.emptyList());
        assertEquals(0, fake.calls.size());
    }

    @Test
    public void testOtherException_loggedNotThrown_syncId() {
        FakeDynamo fake = new FakeDynamo();
        fake.throwOnNext(new RuntimeException("boom"));
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");
        sink.writeRowSyncId(vehicleRow("C51"), "cam@x", 100L);
        assertEquals(0, fake.calls.size());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // All row written top-level (mutant 2 guard): `all` row must NOT use
    // a plain SET at the top level (no nested map means top-level write)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void testAllRow_notWrittenTopLevel() {
        FakeDynamo fake = new FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");
        sink.writeCarStatus(allRow("C60"), "VIN003", healthy("x", 1L),
                            300L, Collections.emptyList(), Collections.emptyList());

        // T4.3b: all row must write no carSync map at all (1 call, lastCheckinAt only)
        assertEquals("all row must produce exactly 1 UpdateItem call", 1, fake.calls.size());
        UpdateItemRequest req = fake.calls.get(0);
        // W4: exact expression — SET #lca = :lca
        assertEquals("exact update expression for all row", "SET #lca = :lca", req.updateExpression());
        // W4: exact EAV keys — only :lca
        assertEquals("exact EAV keys", Collections.singleton(":lca"), req.expressionAttributeValues().keySet());
        // carSync map must be absent from the write
        assertFalse("all row must not write carSync map",
                    req.expressionAttributeNames().containsValue("carSync"));
        // No direct ":ss" placeholder (syncStatus not written for all row)
        assertFalse("syncStatus must not be written for all row",
                    req.expressionAttributeValues().containsKey(":ss"));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // History uncapped (mutant 3 guard): exceed 10 entries, assert cap
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void testHistoryCapped_at10() {
        FakeDynamo fake = new FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");

        // Build row with 15 existing history entries
        List<AttributeValue> existing = new ArrayList<>();
        for (int i = 0; i < 15; i++) {
            Map<String, AttributeValue> e = new LinkedHashMap<>();
            e.put("syncId", AttributeValue.fromS("cam@old" + i));
            e.put("since",  AttributeValue.fromN(String.valueOf(100L * i)));
            e.put("until",  AttributeValue.fromN(String.valueOf(100L * (i + 1))));
            existing.add(AttributeValue.fromM(e));
        }
        Map<String, AttributeValue> row = rowWithSyncId("C70", "cam@prev", 1500L);
        row.put("previousSyncIds", AttributeValue.fromL(existing));

        sink.writeRowSyncId(row, "cam@newest", 2000L);

        List<AttributeValue> pids = fake.calls.get(0)
                .expressionAttributeValues().get(":pids").l();
        assertEquals("history must be capped at 10", 10, pids.size());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Sanitize and bound: carSyncId and previousSyncIds[].syncId
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void testCarSyncId_controlChar_sanitized() {
        FakeDynamo fake = new FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");
        // Control character U+0007 (BEL) should be replaced by sanitize()
        CarState state = healthy("cam@abc\u0007def", 1000L);

        sink.writeCarStatus(vehicleRow("C80"), "VIN001", state,
                            2000L, Collections.emptyList(), Collections.emptyList());

        UpdateItemRequest req = fake.calls.get(0);
        String written = eavString(req, ":csi");
        assertFalse("carSyncId must not contain control chars", written.contains("\u0007"));
    }

    @Test
    public void testCarSyncId_overlongId_boundedTo200() {
        FakeDynamo fake = new FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");
        // 1000-char ID must be cut to 200.
        String longId = "cam@" + "a".repeat(996);
        assertEquals(1000, longId.length());
        CarState state = healthy(longId, 1000L);

        sink.writeCarStatus(vehicleRow("C81"), "VIN001", state,
                            2000L, Collections.emptyList(), Collections.emptyList());

        UpdateItemRequest req = fake.calls.get(0);
        String written = eavString(req, ":csi");
        assertTrue("carSyncId must be bounded to 200 chars", written.length() <= 200);
    }

    @Test
    public void testPreviousSyncIds_syncId_boundedTo200() {
        FakeDynamo fake = new FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");
        // Row's stored syncId is 1000 chars — must be bounded in previousSyncIds entry.
        String longId = "cam@" + "b".repeat(996);
        Map<String, AttributeValue> row = rowWithSyncId("C82", longId, 100L);

        sink.writeRowSyncId(row, "cam@newone", 500L);

        UpdateItemRequest req = fake.calls.get(0);
        AttributeValue pids = req.expressionAttributeValues().get(":pids");
        assertNotNull("pids must be present", pids);
        String prevSyncId = pids.l().get(0).m().get("syncId").s();
        assertTrue("previousSyncIds[0].syncId must be bounded to 200 chars",
                prevSyncId.length() <= 200);
    }

    @Test
    public void testPreviousSyncIds_controlChar_sanitized() {
        FakeDynamo fake = new FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");
        Map<String, AttributeValue> row = rowWithSyncId("C83", "cam@bad\u0007id", 100L);

        sink.writeRowSyncId(row, "cam@newone", 500L);

        UpdateItemRequest req = fake.calls.get(0);
        AttributeValue pids = req.expressionAttributeValues().get(":pids");
        assertNotNull(pids);
        String prevSyncId = pids.l().get(0).m().get("syncId").s();
        assertFalse("previousSyncIds[0].syncId must not contain control chars",
                prevSyncId.contains("\u0007"));
    }

    @Test
    public void testSyncReason_sanitized() {
        FakeDynamo fake = new FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");
        CarState state = new CarState(
                CheckinReconciler.Status.PENDING, null, 0, "reason\u0001with\u0002ctrl");

        sink.writeCarStatus(vehicleRow("C84"), "VIN001", state,
                            1000L, Collections.emptyList(), Collections.emptyList());

        UpdateItemRequest req = fake.calls.get(0);
        String written = eavString(req, ":sr");
        assertFalse("syncReason must not contain control chars", written.contains("\u0001"));
        assertFalse("syncReason must not contain control chars", written.contains("\u0002"));
    }

    /** T4.3b: all row writes no carSync map; sanitization/bounding is irrelevant. */
    @Test
    public void testAllRow_carSyncMap_sanitizedAndBounded() {
        FakeDynamo fake = new FakeDynamo();
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");
        String longId = "cam@\u0007" + "a".repeat(995);
        CarState state = new CarState(
                CheckinReconciler.Status.OUTDATED, longId, 100L, "reason\u0001with\u0002ctrl");

        sink.writeCarStatus(allRow("C85"), "VIN002", state,
                            200L, Collections.emptyList(), Collections.emptyList());

        // T4.3b: all row must NOT write carSync map (1 call, lastCheckinAt only)
        assertEquals("all row must produce exactly 1 UpdateItem call", 1, fake.calls.size());
        UpdateItemRequest req = fake.calls.get(0);
        assertFalse("all row must not write carSync map",
                req.expressionAttributeNames().containsValue("carSync"));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Sink boolean contract: transient error → false; row-gone → true
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void testOtherException_returnsFalse() {
        FakeDynamo fake = new FakeDynamo();
        fake.throwOnNext(new RuntimeException("transient error"));
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");
        boolean result = sink.writeCarStatus(vehicleRow("C90"), "VIN001", healthy("x", 1L),
                            100L, Collections.emptyList(), Collections.emptyList());
        assertFalse("transient exception must return false", result);
    }

    @Test
    public void testConditionalFail_returnsTrue() {
        FakeDynamo fake = new FakeDynamo();
        fake.throwOnNext(conditionalFail());
        DynamoSyncStatusSink sink = new DynamoSyncStatusSink(fake, "table");
        boolean result = sink.writeCarStatus(vehicleRow("C91"), "VIN001", healthy("x", 1L),
                            100L, Collections.emptyList(), Collections.emptyList());
        assertTrue("row-gone (conditional fail) must return true", result);
    }
}
