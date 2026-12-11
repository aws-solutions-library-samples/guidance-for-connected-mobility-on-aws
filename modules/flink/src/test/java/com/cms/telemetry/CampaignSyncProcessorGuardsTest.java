package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.DecoderManifestOuterClass.CANSignal;
import com.amazonaws.iot.autobahn.schemas.DecoderManifestOuterClass.DecoderManifest;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.lang.reflect.Field;
import java.util.*;

import static org.junit.Assert.*;

/**
 * Guards for two P3 latent defects in CampaignSyncProcessor filed 2026-06-22 and
 * fixed 2026-09-25:
 *
 *   1. issues/2026-06-22-flink-campaign-sync-processor-decoder-default-hides-data-bugs/
 *      buildScheme() silently defaulted missing decoderManifestId to "cms-fleet-v1"
 *      (a stale manifest). Now fail-loud: LOG.error and return null.
 *
 *   2. issues/2026-06-22-flink-campaign-sync-processor-non-paginated-scan/
 *      refreshCampaignsCache() did a single un-paginated DDB scan, silently
 *      truncating at 1MB. Now uses scanPaginator to accumulate across pages.
 *
 * Tests use reflection to invoke private methods on the CampaignSyncSink inner
 * class, following the pattern in the sibling CampaignSyncProcessorTest.
 */
public class CampaignSyncProcessorGuardsTest {

    // ── Fixture: minimal sink with pre-injected fields (no ensureClients calls) ──

    private CampaignSyncProcessor.CampaignSyncSink buildSink(DynamoDbClient ddb) throws Exception {
        CampaignSyncProcessor.CampaignSyncSink sink =
                new CampaignSyncProcessor.CampaignSyncSink("test-campaigns", "test-bucket", "us-east-2", "", "");
        set(sink, "ddb", ddb);
        set(sink, "manifestInfoCache", new HashMap<String, CampaignSyncProcessor.ManifestInfo>());
        set(sink, "manifestDelivered", new HashSet<String>());
        set(sink, "vinToVehicleId", new HashMap<String, String>());
        set(sink, "lastCheckin", new HashMap<String, Long>());
        set(sink, "syncedVehicles", new HashSet<String>());
        set(sink, "allCampaignsCache", new ArrayList<>());
        set(sink, "campaignsCacheTime", 0L);
        set(sink, "cacheTime", System.currentTimeMillis());
        set(sink, "lastStaleCheck", System.currentTimeMillis());
        return sink;
    }

    private static void set(Object target, String field, Object value) throws Exception {
        Field f = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredField(field);
        f.setAccessible(true);
        f.set(target, value);
    }

    @SuppressWarnings("unchecked")
    private static <T> T get(Object target, String field) throws Exception {
        Field f = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredField(field);
        f.setAccessible(true);
        return (T) f.get(target);
    }

    private static final String VIN = "1HGBH41JXMN109186";

    // ── ManifestInfo builder ──────────────────────────────────────────────────

    /**
     * Builds a {@link CampaignSyncProcessor.ManifestInfo} with the given syncId
     * and CAN signal IDs (from a small DecoderManifest proto).
     */
    private static CampaignSyncProcessor.ManifestInfo makeManifest(
            String syncId, Set<Integer> canSignalIds) {
        DecoderManifest.Builder dm = DecoderManifest.newBuilder().setSyncId(syncId);
        for (int id : canSignalIds) {
            dm.addCanSignals(CANSignal.newBuilder().setSignalId(id).build());
        }
        byte[] bytes = dm.build().toByteArray();
        return new CampaignSyncProcessor.ManifestInfo(bytes, syncId,
                SyncIds.baseName(syncId),
                Collections.unmodifiableSet(new HashSet<>(canSignalIds)));
    }

    private static CampaignSyncProcessor.ManifestInfo defaultManifest() {
        return makeManifest("cms-fleet-v3@d709385d19c5",
                new HashSet<>(Arrays.asList(1, 2, 3)));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Fix 1 (adapted): missing decoderManifestId → cross-model (D5; was MANIFEST_MISMATCH)
    //
    // Under D5, a row without decoderManifestId is cross-model and is sent.
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void missingDecoderManifestId_planGivesManifestMismatch() throws Exception {
        CampaignSyncProcessor.CampaignSyncSink sink = buildSink(new NoopDdb());
        Map<String, AttributeValue> campaign = new HashMap<>();
        campaign.put("campaignId",   AttributeValue.builder().s("c-001").build());
        campaign.put("campaignName", AttributeValue.builder().s("TestCampaignMissingManifest").build());
        // No decoderManifestId — cross-model under D5
        campaign.put("collectionScheme", AttributeValue.builder().m(Map.of(
                "type",     AttributeValue.builder().s("TIME_BASED").build(),
                "periodMs", AttributeValue.builder().n("30000").build()
        )).build());
        campaign.put("signalsToCollect", AttributeValue.builder().l(
                Collections.singletonList(AttributeValue.builder().n("1").build())).build());

        CampaignSyncProcessor.CarSyncPlan plan =
                sink.planForCar(VIN, Collections.singletonList(campaign), defaultManifest());

        assertEquals(1, plan.outcomes.size());
        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan.outcomes.get(0);
        assertNull("D5: missing decoderManifestId is cross-model, row must be sent", out.notSentReason);
        assertNotNull("Scheme must be non-null for cross-model row", out.scheme);
    }

    @Test
    public void emptyDecoderManifestId_isAbsent_rowRoutesCrossModel() throws Exception {
        CampaignSyncProcessor.CampaignSyncSink sink = buildSink(new NoopDdb());
        Map<String, AttributeValue> campaign = new HashMap<>();
        campaign.put("campaignId",        AttributeValue.builder().s("c-002").build());
        campaign.put("campaignName",      AttributeValue.builder().s("TestCampaignEmptyManifest").build());
        campaign.put("decoderManifestId", AttributeValue.builder().s("").build()); // empty non-baseline
        campaign.put("collectionScheme",  AttributeValue.builder().m(Map.of(
                "type",     AttributeValue.builder().s("TIME_BASED").build(),
                "periodMs", AttributeValue.builder().n("30000").build()
        )).build());
        campaign.put("signalsToCollect", AttributeValue.builder().l(
                Collections.singletonList(AttributeValue.builder().n("1").build())).build());

        CampaignSyncProcessor.CarSyncPlan plan =
                sink.planForCar(VIN, Collections.singletonList(campaign), defaultManifest());

        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan.outcomes.get(0);
        assertNull("A blank decoderManifestId is absent: the row routes cross-model (architect)", out.notSentReason);
        assertNotNull(out.scheme);
    }

    @Test
    public void matchingDecoderManifestId_rowIsSent() throws Exception {
        // Positive control: correct decoderManifestId → row is sent
        CampaignSyncProcessor.CampaignSyncSink sink = buildSink(new NoopDdb());
        Map<String, AttributeValue> campaign = new HashMap<>();
        campaign.put("campaignId",        AttributeValue.builder().s("c-003").build());
        campaign.put("campaignName",      AttributeValue.builder().s("TestCampaignHappy").build());
        campaign.put("decoderManifestId", AttributeValue.builder().s("cms-fleet-v3").build());
        campaign.put("collectionScheme",  AttributeValue.builder().m(Map.of(
                "type",     AttributeValue.builder().s("TIME_BASED").build(),
                "periodMs", AttributeValue.builder().n("30000").build()
        )).build());
        campaign.put("signalsToCollect", AttributeValue.builder().l(
                Collections.singletonList(AttributeValue.builder().n("1").build())).build());

        CampaignSyncProcessor.CarSyncPlan plan =
                sink.planForCar(VIN, Collections.singletonList(campaign), defaultManifest());

        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan.outcomes.get(0);
        assertNull("Row with correct decoderManifestId must be sent", out.notSentReason);
        assertNotNull("Scheme must be non-null", out.scheme);
        // The scheme names the full syncId (with @hash), not just the baseName
        assertEquals("cms-fleet-v3@d709385d19c5", out.scheme.getDecoderManifestSyncId());
    }


    private static void invokeRefreshCampaignsCache(
            CampaignSyncProcessor.CampaignSyncSink sink) throws Exception {
        java.lang.reflect.Method m = CampaignSyncProcessor.CampaignSyncSink.class
                .getDeclaredMethod("refreshCampaignsCache");
        m.setAccessible(true);
        m.invoke(sink);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Fix 2: refreshCampaignsCache() pagination
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void refreshCampaignsCache_multiplePages_accumulatesAllItems() throws Exception {
        // Simulate two DDB scan pages: page 1 has 2 items + LastEvaluatedKey,
        // page 2 has 1 item + no LastEvaluatedKey (terminates iteration).
        List<Map<String, AttributeValue>> page1 = new ArrayList<>();
        page1.add(campaignRow("c-p1a"));
        page1.add(campaignRow("c-p1b"));
        List<Map<String, AttributeValue>> page2 = new ArrayList<>();
        page2.add(campaignRow("c-p2a"));

        PaginatedDdb ddb = new PaginatedDdb(List.of(page1, page2));
        CampaignSyncProcessor.CampaignSyncSink sink = buildSink(ddb);

        invokeRefreshCampaignsCache(sink);

        List<Map<String, AttributeValue>> cache = get(sink, "allCampaignsCache");
        assertEquals("Expected 3 items across 2 pages", 3, cache.size());
        assertEquals("Expected exactly 2 scan calls (2 pages)", 2, ddb.scanCallCount);
        // Assert that the second call carried the ExclusiveStartKey — i.e. we
        // actually paginated, not just called scan() twice by coincidence.
        assertNotNull("Second scan call must have received ExclusiveStartKey",
                ddb.secondCallExclusiveStartKey);
        assertFalse("ExclusiveStartKey must not be empty on the paginated second call",
                ddb.secondCallExclusiveStartKey.isEmpty());
    }

    @Test
    public void refreshCampaignsCache_singlePage_stillWorks() throws Exception {
        // Positive control: the fix must not break the single-page (typical) path.
        List<Map<String, AttributeValue>> page = new ArrayList<>();
        page.add(campaignRow("c-solo"));

        PaginatedDdb ddb = new PaginatedDdb(List.of(page));
        CampaignSyncProcessor.CampaignSyncSink sink = buildSink(ddb);

        invokeRefreshCampaignsCache(sink);

        List<Map<String, AttributeValue>> cache = get(sink, "allCampaignsCache");
        assertEquals(1, cache.size());
        assertEquals(1, ddb.scanCallCount);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Helpers
    // ─────────────────────────────────────────────────────────────────────────

    private static Map<String, AttributeValue> campaignRow(String id) {
        Map<String, AttributeValue> c = new HashMap<>();
        c.put("campaignId", AttributeValue.builder().s(id).build());
        c.put("status", AttributeValue.builder().s("RUNNING").build());
        return c;
    }

    /** No-op DDB — buildScheme doesn't touch it, we only need the type. */
    private static class NoopDdb implements DynamoDbClient {
        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }

    /**
     * DDB stub that pages through a list of pre-supplied pages. The default
     * DynamoDbClient.scanPaginator() delegates to scan() with ExclusiveStartKey
     * threading; this stub honors that contract.
     */
    private static class PaginatedDdb implements DynamoDbClient {
        private final List<List<Map<String, AttributeValue>>> pages;
        int scanCallCount = 0;
        Map<String, AttributeValue> secondCallExclusiveStartKey = null;

        PaginatedDdb(List<List<Map<String, AttributeValue>>> pages) {
            this.pages = pages;
        }

        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}

        @Override
        public ScanResponse scan(ScanRequest req) {
            // Capture the exclusive-start-key seen on the second (and later) call
            // so tests can prove that pagination actually happened, not just
            // two scan() calls by coincidence.
            if (scanCallCount == 1) {
                secondCallExclusiveStartKey = req.exclusiveStartKey();
            }
            int pageIdx = scanCallCount++;
            if (pageIdx >= pages.size()) {
                return ScanResponse.builder().items(Collections.emptyList()).build();
            }
            List<Map<String, AttributeValue>> items = pages.get(pageIdx);
            ScanResponse.Builder resp = ScanResponse.builder().items(items);
            // Set LastEvaluatedKey on every page except the last, so the
            // paginator continues.
            if (pageIdx < pages.size() - 1) {
                resp.lastEvaluatedKey(Map.of(
                        "campaignId", AttributeValue.builder().s("cursor-page-" + pageIdx).build()));
            }
            return resp.build();
        }
    }
}
