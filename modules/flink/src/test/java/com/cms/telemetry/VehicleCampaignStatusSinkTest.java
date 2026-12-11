package com.cms.telemetry;

import com.cms.telemetry.CheckinReconciler.CarState;
import com.cms.telemetry.CheckinReconciler.Status;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.util.*;

import static org.junit.Assert.*;

/**
 * Red-phase tests for {@link VehicleCampaignStatusSink}.
 *
 * <p>All write-assertion tests FAIL against the stub (which does nothing and returns false).
 * The "no write when campaignInCache=false" and "exception returns false" tests pass against
 * the stub, but are retained for correctness verification once implemented.
 */
public class VehicleCampaignStatusSinkTest {

    private static final String VIN         = "STUB-TEST-VIN-001";
    private static final String CAMPAIGN_ID = "cmp-test-001";
    private static final String CAMPAIGN_NAME = "test-campaign";
    private static final long   TTL_SECONDS = 86_400L; // 1 day

    // ─────────────────────────────────────────────────────────────────────────
    // Fake DynamoDB that accepts PutItem and UpdateItem.
    // Both are counted separately and together via totalWrites().
    // Both write to `stored`, keyed by "vehicleId\0sk", so assertions can read
    // the final item regardless of write style.
    // ─────────────────────────────────────────────────────────────────────────

    static class FakeDdb implements DynamoDbClient {
        final List<Map<String, AttributeValue>> puts        = new ArrayList<>();
        final List<UpdateItemRequest>           updateItems = new ArrayList<>();
        private final Map<String, Map<String, AttributeValue>> stored = new LinkedHashMap<>();
        RuntimeException throwNext = null;

        void throwOnNext(RuntimeException e) { this.throwNext = e; }

        /** Total writes of both kinds (PutItem + UpdateItem). */
        int totalWrites() { return puts.size() + updateItems.size(); }

        private static String itemKey(String vin, String sk) { return vin + "\0" + sk; }

        @Override
        public PutItemResponse putItem(PutItemRequest req) {
            if (throwNext != null) {
                RuntimeException e = throwNext;
                throwNext = null;
                throw e;
            }
            Map<String, AttributeValue> item = new LinkedHashMap<>(req.item());
            puts.add(item);
            String vid = item.containsKey("vehicleId") ? item.get("vehicleId").s() : "";
            String sk  = item.containsKey("sk")        ? item.get("sk").s()        : "";
            stored.put(itemKey(vid, sk), item);
            return PutItemResponse.builder().build();
        }

        /** Reads see what earlier writes stored, so a read-then-write implementation also passes. */
        @Override
        public software.amazon.awssdk.services.dynamodb.model.GetItemResponse getItem(
                software.amazon.awssdk.services.dynamodb.model.GetItemRequest req) {
            Map<String, AttributeValue> k = req.key();
            Map<String, AttributeValue> it = stored.get(itemKey(k.get("vehicleId").s(), k.get("sk").s()));
            return software.amazon.awssdk.services.dynamodb.model.GetItemResponse.builder()
                    .item(it == null ? null : new LinkedHashMap<>(it)).build();
        }

        @Override
        public UpdateItemResponse updateItem(UpdateItemRequest req) {
            if (throwNext != null) {
                RuntimeException e = throwNext;
                throwNext = null;
                throw e;
            }
            updateItems.add(req);
            Map<String, AttributeValue> k = req.key();
            String vid = k.containsKey("vehicleId") ? k.get("vehicleId").s() : "";
            String sk  = k.containsKey("sk")        ? k.get("sk").s()        : "";
            Map<String, AttributeValue> item = stored.computeIfAbsent(
                    itemKey(vid, sk), x -> new LinkedHashMap<>());
            applySetExpr(item, req);
            return UpdateItemResponse.builder().build();
        }

        /** Parse and apply the SET clause of an UpdateExpression onto {@code item}. */
        private static void applySetExpr(Map<String, AttributeValue> item, UpdateItemRequest req) {
            String expr = req.updateExpression();
            if (expr == null) return;
            Map<String, String> ean = req.expressionAttributeNames() != null
                    ? req.expressionAttributeNames() : Collections.emptyMap();
            Map<String, AttributeValue> eav = req.expressionAttributeValues() != null
                    ? req.expressionAttributeValues() : Collections.emptyMap();
            String upper = expr.toUpperCase(Locale.ROOT);
            int setIdx = upper.indexOf("SET ");
            if (setIdx < 0) return;
            int rmIdx = upper.indexOf(" REMOVE");
            String setClause = rmIdx >= 0 ? expr.substring(setIdx + 4, rmIdx) : expr.substring(setIdx + 4);
            for (String assign : setClause.split(",")) {
                assign = assign.trim();
                int eq = assign.indexOf('=');
                if (eq < 0) continue;
                String lhs = assign.substring(0, eq).trim();
                String rhs = assign.substring(eq + 1).trim();
                if (rhs.contains("if_not_exists")) continue;
                String attrName = ean.getOrDefault(lhs, lhs);
                AttributeValue val = eav.get(rhs);
                if (val != null) item.put(attrName, val);
            }
        }

        /** Returns the stored item for a given VIN and sk, or null if not written. */
        Map<String, AttributeValue> getStoredItem(String vin, String sk) {
            return stored.get(itemKey(vin, sk));
        }

        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Helpers
    // ─────────────────────────────────────────────────────────────────────────

    private static Map<String, AttributeValue> campaignRow(String campaignId) {
        Map<String, AttributeValue> row = new LinkedHashMap<>();
        row.put("campaignId",   AttributeValue.fromS(campaignId));
        row.put("campaignName", AttributeValue.fromS(CAMPAIGN_NAME));
        row.put("targetArn",    AttributeValue.fromS("vehicle:" + VIN));
        row.put("status",       AttributeValue.fromS("RUNNING"));
        return row;
    }

    private static CarState healthy() {
        return new CarState(Status.HEALTHY, "some-sync@abc123", 500_000L, null);
    }

    private static CarManifestContext ctx(String modelName, String syncId, String fallback) {
        return new CarManifestContext(modelName, syncId, fallback);
    }

    private static String av(Map<String, AttributeValue> item, String key) {
        AttributeValue av = item.get(key);
        assertNotNull("attribute '" + key + "' must be present", av);
        return av.s() != null ? av.s() : (av.n() != null ? av.n() : av.toString());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 1. Item written with correct PK and SK
    //    FAILS against stub (no write; getStoredItem returns null)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void writeCarStatus_writesItemWithCorrectPkAndSk() {
        FakeDdb fake = new FakeDdb();
        long[] clockMs = {1_000_000L};
        VehicleCampaignStatusSink sink = new VehicleCampaignStatusSink(
                fake, "status-table", campaignId -> true, () -> clockMs[0], TTL_SECONDS);

        sink.writeCarStatus(campaignRow(CAMPAIGN_ID), VIN, healthy(),
                2_000_000L, Collections.emptyList(), Collections.emptyList(),
                ctx("MERIDIAN-AZIMUTH", "meridian-azimuth-v1@abc123", null));

        assertEquals("exactly one write of either kind must be issued", 1, fake.totalWrites());
        Map<String, AttributeValue> item = fake.getStoredItem(VIN, "CAMPAIGN#" + CAMPAIGN_ID);
        assertNotNull("item must be stored at pk=VIN sk=CAMPAIGN#campaignId", item);

        assertEquals("pk vehicleId must equal the VIN", VIN, av(item, "vehicleId"));
        String expectedSk = "CAMPAIGN#" + CAMPAIGN_ID;
        assertEquals("sk must be CAMPAIGN#{campaignId}", expectedSk, av(item, "sk"));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 2. Item written with all required attributes — PENDING state values
    //    FAILS against stub (no write) and against M6 (wrong values).
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void writeCarStatus_writesAllRequiredAttributes_pendingState() {
        FakeDdb fake = new FakeDdb();
        long[] clockMs = {1_000_000L};
        VehicleCampaignStatusSink sink = new VehicleCampaignStatusSink(
                fake, "status-table", campaignId -> true, () -> clockMs[0], TTL_SECONDS);

        CarManifestContext mctx = ctx("MERIDIAN-AZIMUTH", "meridian-azimuth-v1@abc123", "fallback-reason");
        sink.writeCarStatus(campaignRow(CAMPAIGN_ID), VIN,
                new CarState(Status.PENDING, null, 0L, "pending-reason"),
                3_000_000L,
                Arrays.asList(251, 901),
                Collections.emptyList(),
                mctx);

        assertEquals(1, fake.totalWrites());
        Map<String, AttributeValue> item = fake.getStoredItem(VIN, "CAMPAIGN#" + CAMPAIGN_ID);
        assertNotNull("item must be stored", item);

        // Key attributes
        assertEquals("vehicleId must equal VIN",       VIN,            av(item, "vehicleId"));
        assertEquals("sk must be CAMPAIGN#cmp-test-001",
                "CAMPAIGN#" + CAMPAIGN_ID,                              av(item, "sk"));
        // GSI key — M6 omits this; without it the campaignId-index GSI is empty
        assertEquals("campaignId GSI key must be cmp-test-001",
                CAMPAIGN_ID,                                            av(item, "campaignId"));
        assertEquals("campaignName must match row",    CAMPAIGN_NAME,  av(item, "campaignName"));
        // syncStatus must reflect the actual state — M6 hard-codes HEALTHY
        assertEquals("syncStatus must be PENDING",     "PENDING",      av(item, "syncStatus"));
        assertEquals("syncReason must be set",         "pending-reason", av(item, "syncReason"));
        // PENDING has null carSyncId — M6 doesn't write it; correct impl also omits it
        assertNull("carSyncId must be absent for PENDING state", item.get("carSyncId"));
        // lastCheckinAt must carry the passed value — M6 hard-codes 0
        assertEquals("lastCheckinAt must equal the passed value",
                "3000000",                                              av(item, "lastCheckinAt"));
        // undecodableSignals must carry the actual IDs — M6 uses 999 for every entry
        AttributeValue uds = item.get("undecodableSignals");
        assertNotNull("undecodableSignals must be present", uds);
        assertEquals("must have 2 undecodable entries", 2, uds.l().size());
        assertEquals("first undecodable signal must be 251",  "251", uds.l().get(0).n());
        assertEquals("second undecodable signal must be 901", "901", uds.l().get(1).n());
        // Manifest-context attributes
        assertEquals("modelManifestName must match ctx",
                "MERIDIAN-AZIMUTH",             av(item, "modelManifestName"));
        assertEquals("decoderManifestSyncId must match ctx",
                "meridian-azimuth-v1@abc123",   av(item, "decoderManifestSyncId"));
        assertEquals("manifestFallback must match ctx",
                "fallback-reason",              av(item, "manifestFallback"));
        // ttl must be set
        assertNotNull("ttl must be present", item.get("ttl"));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 2b. HEALTHY state — asserts carSyncId, carSyncSince and absent syncReason
    //     FAILS against stub (no write) and against M6 (syncStatus always HEALTHY
    //     but lastCheckinAt=0 and no carSyncId/campaignId).
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void writeCarStatus_writesAllRequiredAttributes_healthyState() {
        FakeDdb fake = new FakeDdb();
        long[] clockMs = {1_000_000L};
        VehicleCampaignStatusSink sink = new VehicleCampaignStatusSink(
                fake, "status-table", campaignId -> true, () -> clockMs[0], TTL_SECONDS);

        CarManifestContext mctx = ctx("MERIDIAN-AZIMUTH", "meridian-azimuth-v1@xyz", null);
        sink.writeCarStatus(campaignRow(CAMPAIGN_ID), VIN,
                new CarState(Status.HEALTHY, "some-sync@abc123", 500_000L, null),
                2_000_000L,
                Collections.emptyList(),
                Collections.emptyList(),
                mctx);

        assertEquals(1, fake.totalWrites());
        Map<String, AttributeValue> item = fake.getStoredItem(VIN, "CAMPAIGN#" + CAMPAIGN_ID);
        assertNotNull("item must be stored", item);

        assertEquals("vehicleId must equal VIN", VIN, av(item, "vehicleId"));
        assertEquals("campaignId GSI key must be cmp-test-001",
                CAMPAIGN_ID, av(item, "campaignId"));
        assertEquals("syncStatus must be HEALTHY", "HEALTHY", av(item, "syncStatus"));
        assertEquals("carSyncId must equal state.carSyncId",
                "some-sync@abc123", av(item, "carSyncId"));
        assertEquals("carSyncSince must equal state.carSyncSince",
                "500000", av(item, "carSyncSince"));
        assertNull("syncReason must be absent for HEALTHY state", item.get("syncReason"));
        assertNull("manifestFallback must be absent when ctx has no fallback",
                item.get("manifestFallback"));
        assertEquals("lastCheckinAt must equal the passed value",
                "2000000", av(item, "lastCheckinAt"));
        assertNotNull("ttl must be present", item.get("ttl"));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 3. TTL = now/1000 + ttlSeconds
    //    FAILS against stub (no write; getStoredItem returns null)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void writeCarStatus_ttlEqualsNowPlusTtlSeconds() {
        FakeDdb fake = new FakeDdb();
        long nowMs       = 2_000_000L;   // 2000 seconds in ms
        long ttlSeconds  = 86_400L;
        long expectedTtl = nowMs / 1000 + ttlSeconds; // 2000 + 86400 = 88400

        VehicleCampaignStatusSink sink = new VehicleCampaignStatusSink(
                fake, "status-table", campaignId -> true, () -> nowMs, ttlSeconds);

        sink.writeCarStatus(campaignRow(CAMPAIGN_ID), VIN, healthy(),
                nowMs, Collections.emptyList(), Collections.emptyList(),
                ctx("MERIDIAN-AZIMUTH", "meridian-azimuth-v1@xyz", null));

        assertEquals(1, fake.totalWrites());
        Map<String, AttributeValue> item = fake.getStoredItem(VIN, "CAMPAIGN#" + CAMPAIGN_ID);
        assertNotNull("item must be stored", item);
        assertNotNull("ttl attribute must be present", item.get("ttl"));
        long actualTtl = Long.parseLong(item.get("ttl").n());
        assertEquals("ttl must equal now/1000 + ttlSeconds", expectedTtl, actualTtl);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 4. No write when campaignInCache returns false — asserts zero writes of
    //    either kind (PutItem or UpdateItem).
    //    Passes against stub (stub also does not write).
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void writeCarStatus_noop_whenCampaignNotInCache() {
        FakeDdb fake = new FakeDdb();
        // campaignInCache always returns false → no write expected
        VehicleCampaignStatusSink sink = new VehicleCampaignStatusSink(
                fake, "status-table", campaignId -> false, () -> 1_000L, TTL_SECONDS);

        sink.writeCarStatus(campaignRow(CAMPAIGN_ID), VIN, healthy(),
                1_000L, Collections.emptyList(), Collections.emptyList(),
                ctx("MERIDIAN-AZIMUTH", "meridian-azimuth-v1@abc", null));

        assertEquals("no writes of either kind when campaign is not in cache",
                0, fake.totalWrites());
        assertNull("no item stored when campaign is not in cache",
                fake.getStoredItem(VIN, "CAMPAIGN#" + CAMPAIGN_ID));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 5. DynamoDB exception returns false (not thrown to caller)
    //    Passes against stub (stub returns false without touching DDB).
    //    When implemented: throws from DDB; must be caught and return false.
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void writeCarStatus_exceptionReturnsFalse() {
        FakeDdb fake = new FakeDdb();
        fake.throwOnNext(new RuntimeException("transient DDB failure"));
        VehicleCampaignStatusSink sink = new VehicleCampaignStatusSink(
                fake, "status-table", campaignId -> true, () -> 1_000L, TTL_SECONDS);

        boolean result = sink.writeCarStatus(campaignRow(CAMPAIGN_ID), VIN, healthy(),
                1_000L, Collections.emptyList(), Collections.emptyList(),
                ctx("MERIDIAN-AZIMUTH", "meridian-azimuth-v1@abc", null));

        assertFalse("transient exception must return false", result);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 6. restrictToDecoderManifest attribute from row is copied to the item
    //    FAILS against stub (no write; getStoredItem returns null)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void writeCarStatus_restrictToDecoderManifest_copiedToItem() {
        FakeDdb fake = new FakeDdb();
        VehicleCampaignStatusSink sink = new VehicleCampaignStatusSink(
                fake, "status-table", campaignId -> true, () -> 500L, TTL_SECONDS);

        Map<String, AttributeValue> rowWithPin = campaignRow(CAMPAIGN_ID);
        rowWithPin.put("restrictToDecoderManifest", AttributeValue.fromS("meridian-azimuth-v1"));

        sink.writeCarStatus(rowWithPin, VIN, healthy(),
                500L, Collections.emptyList(), Collections.emptyList(),
                ctx("MERIDIAN-AZIMUTH", "meridian-azimuth-v1@abc", null));

        assertEquals(1, fake.totalWrites());
        Map<String, AttributeValue> item = fake.getStoredItem(VIN, "CAMPAIGN#" + CAMPAIGN_ID);
        assertNotNull("item must be stored", item);
        assertEquals("restrictToDecoderManifest must be copied to the item",
                "meridian-azimuth-v1", av(item, "restrictToDecoderManifest"));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 7. D6 history on the per-car item: writeCarStatus(…, ctx) with ctx.schemeSyncId tracks syncId,
    //    syncIdSince and previousSyncIds (decisions 2026-12-03 16:54Z). writeRowSyncId is the campaign
    //    row's business (DynamoSyncStatusSink); on this sink it writes nothing (an `all` row names no car).
    //    — first write stores syncId and syncIdSince = now, no previousSyncIds entry
    //    — second write with a new schemeSyncId moves the old one into previousSyncIds
    //    — third write with the same schemeSyncId adds no entry and keeps syncIdSince
    //    FAILS against the stub (it writes nothing)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void writeCarStatus_tracksD6SchemeSyncIdHistory() {
        FakeDdb fake = new FakeDdb();
        long[] clock = {1_000L};
        VehicleCampaignStatusSink sink = new VehicleCampaignStatusSink(
                fake, "status-table", campaignId -> true, () -> clock[0], TTL_SECONDS);
        Map<String, AttributeValue> row = campaignRow(CAMPAIGN_ID);

        sink.writeCarStatus(row, VIN, healthy(), 1_000L, List.of(), List.of(),
                new CarManifestContext("MERIDIAN-AZIMUTH", "meridian-azimuth-v1@3f1c2a9b7e04", null, "camp@aaaaaaaaaaaa"));
        Map<String, AttributeValue> item1 = fake.getStoredItem(VIN, "CAMPAIGN#" + CAMPAIGN_ID);
        assertNotNull("item must exist after the first write", item1);
        assertEquals("syncId = the scheme sync ID sent", "camp@aaaaaaaaaaaa", av(item1, "syncId"));
        assertEquals("syncIdSince = first-write time", "1000", av(item1, "syncIdSince"));
        AttributeValue prev1 = item1.get("previousSyncIds");
        assertTrue("no previousSyncIds entry on the first write", prev1 == null || prev1.l().isEmpty());

        clock[0] = 2_000L;
        sink.writeCarStatus(row, VIN, healthy(), 2_000L, List.of(), List.of(),
                new CarManifestContext("MERIDIAN-AZIMUTH", "meridian-azimuth-v1@3f1c2a9b7e04", null, "camp@bbbbbbbbbbbb"));
        Map<String, AttributeValue> item2 = fake.getStoredItem(VIN, "CAMPAIGN#" + CAMPAIGN_ID);
        assertEquals("syncId updated", "camp@bbbbbbbbbbbb", av(item2, "syncId"));
        assertEquals("syncIdSince = second-write time", "2000", av(item2, "syncIdSince"));
        AttributeValue prev2 = item2.get("previousSyncIds");
        assertNotNull("previousSyncIds after a change", prev2);
        assertEquals("exactly one previousSyncIds entry", 1, prev2.l().size());
        assertEquals("entry carries the old syncId", "camp@aaaaaaaaaaaa", prev2.l().get(0).m().get("syncId").s());

        clock[0] = 3_000L;
        sink.writeCarStatus(row, VIN, healthy(), 3_000L, List.of(), List.of(),
                new CarManifestContext("MERIDIAN-AZIMUTH", "meridian-azimuth-v1@3f1c2a9b7e04", null, "camp@bbbbbbbbbbbb"));
        Map<String, AttributeValue> item3 = fake.getStoredItem(VIN, "CAMPAIGN#" + CAMPAIGN_ID);
        assertEquals("syncId unchanged", "camp@bbbbbbbbbbbb", av(item3, "syncId"));
        assertEquals("syncIdSince kept on an unchanged value", "2000", av(item3, "syncIdSince"));
        AttributeValue prev3 = item3.get("previousSyncIds");
        assertEquals("no new entry on an unchanged value", 1, prev3 == null ? 0 : prev3.l().size());
    }

    @Test
    public void writeRowSyncId_writesNothingOnThePerCarTable() {
        FakeDdb fake = new FakeDdb();
        VehicleCampaignStatusSink sink = new VehicleCampaignStatusSink(
                fake, "status-table", campaignId -> true, () -> 9_000L, TTL_SECONDS);
        sink.writeRowSyncId(campaignRow(CAMPAIGN_ID), "sync-v1", 1_000L);
        assertEquals("writeRowSyncId must not write per-car items", 0, fake.totalWrites());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // S3a: NOT_SENT write (schemeSyncId null) keeps stored syncId/previousSyncIds.
    // Mutant: remove the else-branch carry-forward → stored syncId is erased → fails.
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void writeCarStatus_notSentNullSchemeSyncId_carriesForwardHistory() {
        FakeDdb fake = new FakeDdb();
        long[] clock = {1_000L};
        VehicleCampaignStatusSink sink = new VehicleCampaignStatusSink(
                fake, "status-table", campaignId -> true, () -> clock[0], TTL_SECONDS);
        Map<String, AttributeValue> row = campaignRow(CAMPAIGN_ID);

        // First write: establish syncId history
        sink.writeCarStatus(row, VIN, healthy(), 1_000L, List.of(), List.of(),
                new CarManifestContext("MERIDIAN-AZIMUTH", "meridian-azimuth-v1@abc", null, "camp@aaaaaaaaaaaa"));
        Map<String, AttributeValue> item1 = fake.getStoredItem(VIN, "CAMPAIGN#" + CAMPAIGN_ID);
        assertNotNull("first write must store syncId", item1.get("syncId"));
        assertEquals("first syncId", "camp@aaaaaaaaaaaa", item1.get("syncId").s());

        // Second write: schemeSyncId == null (NOT_SENT) — must carry forward syncId/previousSyncIds
        clock[0] = 2_000L;
        sink.writeCarStatus(row, VIN,
                new CheckinReconciler.CarState(CheckinReconciler.Status.PENDING, null, 0L, "pending"),
                2_000L, List.of(), List.of(),
                new CarManifestContext("MERIDIAN-AZIMUTH", "meridian-azimuth-v1@abc", null, null)); // schemeSyncId = null
        Map<String, AttributeValue> item2 = fake.getStoredItem(VIN, "CAMPAIGN#" + CAMPAIGN_ID);
        assertNotNull("syncId must be preserved after NOT_SENT write", item2.get("syncId"));
        assertEquals("syncId must not be erased by a NOT_SENT write",
                "camp@aaaaaaaaaaaa", item2.get("syncId").s());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // S3b: if readExisting fails (DDB exception), write is skipped (returns false)
    // rather than proceeding with an empty existing map and resetting history.
    // Mutant: catch the GetItem exception → return empty → write proceeds → returns true.
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void writeCarStatus_readExistingFails_returnsFalse_writeSkipped() {
        // FakeDdb subclass that throws on GetItem
        FakeDdb fake = new FakeDdb() {
            @Override
            public GetItemResponse getItem(GetItemRequest req) {
                throw new RuntimeException("simulated GetItem failure");
            }
        };
        VehicleCampaignStatusSink sink = new VehicleCampaignStatusSink(
                fake, "status-table", campaignId -> true, () -> 1_000L, TTL_SECONDS);

        boolean result = sink.writeCarStatus(
                campaignRow(CAMPAIGN_ID), VIN, healthy(),
                1_000L, List.of(), List.of(),
                new CarManifestContext("MERIDIAN-AZIMUTH", "meridian-azimuth-v1@abc", null, "camp@xxx"));

        assertFalse("readExisting failure must return false (write skipped)", result);
        assertEquals("no PutItem must be issued when readExisting fails", 0, fake.puts.size());
    }
}
