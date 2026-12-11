// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import org.junit.Test;
import software.amazon.awssdk.awscore.exception.AwsErrorDetails;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.*;

import static org.junit.Assert.*;

/** Unit tests for {@link DynamoEpisodeStore}. Hand-written fake — no real AWS calls. */
public class DynamoEpisodeStoreTest {

    // ── minimal fake DynamoDbClient ───────────────────────────────────────────

    static final class FakeDdb implements DynamoDbClient {
        final List<TransactWriteItemsRequest> transactWrites = new ArrayList<>();
        final List<GetItemRequest> getItemRequests = new ArrayList<>();
        final List<QueryRequest> queryRequests = new ArrayList<>();
        final List<PutItemRequest> putItemRequests = new ArrayList<>();
        final Deque<Object> script = new ArrayDeque<>();

        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}

        @Override
        public TransactWriteItemsResponse transactWriteItems(TransactWriteItemsRequest r) {
            transactWrites.add(r);
            Object next = script.isEmpty() ? null : script.poll();
            if (next instanceof RuntimeException) throw (RuntimeException) next;
            if (next instanceof TransactWriteItemsResponse) return (TransactWriteItemsResponse) next;
            return TransactWriteItemsResponse.builder().build();
        }
        @Override
        public GetItemResponse getItem(GetItemRequest r) {
            getItemRequests.add(r);
            Object next = script.isEmpty() ? null : script.poll();
            if (next instanceof GetItemResponse) return (GetItemResponse) next;
            return GetItemResponse.builder().build();
        }
        @Override
        public QueryResponse query(QueryRequest r) {
            queryRequests.add(r);
            Object next = script.isEmpty() ? null : script.poll();
            if (next instanceof QueryResponse) return (QueryResponse) next;
            return QueryResponse.builder().items(List.of()).build();
        }
        @Override
        public PutItemResponse putItem(PutItemRequest r) {
            putItemRequests.add(r);
            Object next = script.isEmpty() ? null : script.poll();
            if (next instanceof RuntimeException) throw (RuntimeException) next;
            return PutItemResponse.builder().build();
        }
    }

    private static final String TABLE = "cms-staging-critical-events";
    private static final DynamoEpisodeStore.Sleeper NO_SLEEP = ms -> {};

    private static DynamoEpisodeStore store(FakeDdb fake) {
        return new DynamoEpisodeStore(fake, TABLE, NO_SLEEP);
    }

    private static Episode episode(String vehicleId, String eventId, int evidenceCount) {
        List<Episode.EvidenceReading> ev = new ArrayList<>();
        for (int i = 0; i < evidenceCount; i++)
            ev.add(new Episode.EvidenceReading(196, "tire_p_fl", 1000L * i, 32.0 - i * 0.01, "last", 60000L));
        return new Episode(vehicleId, eventId, Episode.episodeKey(eventId, 120000L),
                "EVT_TIRE_FAST_LEAK", 1, "critical-event-engine/1", "per_wheel", "FL",
                false, null, 120000L, System.currentTimeMillis(),
                System.currentTimeMillis() + 86_400_000L, System.currentTimeMillis(),
                null, ev, List.of(), false, evidenceCount);
    }

    /** Episode with notified=true so episodeItem() writes the notifiedAt attribute. */
    private static Episode episodeNotified(String vehicleId, String eventId, long notifiedAtMs) {
        return new Episode(vehicleId, eventId, Episode.episodeKey(eventId, 120000L),
                "EVT_TIRE_FAST_LEAK", 1, "critical-event-engine/1", "per_wheel", "FL",
                true, notifiedAtMs, 120000L, System.currentTimeMillis(),
                System.currentTimeMillis() + 86_400_000L, System.currentTimeMillis(),
                null, List.of(), List.of(), false, 0);
    }

    // ── 1. pinned request shape (marker key without SK → this test fails) ─────

    @Test
    public void open_requestShape_pinned() throws Exception {
        FakeDdb fake = new FakeDdb();
        Episode e = episode("V1", "critical_event.tire_fast_leak", 2);
        store(fake).open(e, 1_000_000L);

        assertEquals(1, fake.transactWrites.size());
        TransactWriteItemsRequest req = fake.transactWrites.get(0);
        assertEquals(2, req.transactItems().size());

        Put epPut = req.transactItems().get(0).put();
        assertEquals(TABLE, epPut.tableName());
        assertEquals("V1", epPut.item().get("vehicleId").s());
        assertEquals(Episode.episodeKey("critical_event.tire_fast_leak", 120000L),
                epPut.item().get("episodeKey").s());
        // episode Put is conditioned on attribute_not_exists(episodeKey) — W7 replay guard
        assertEquals("attribute_not_exists(episodeKey)", epPut.conditionExpression());

        Put mkPut = req.transactItems().get(1).put();
        assertEquals(TABLE, mkPut.tableName());
        assertEquals("V1", mkPut.item().get("vehicleId").s());
        // SK must be OPEN#<eventId> — mutation "drop SK" breaks this:
        assertEquals("OPEN#critical_event.tire_fast_leak", mkPut.item().get("episodeKey").s());
        // C4: dropped OR expiresAtMs < :now so expired marker takeover runs via cancel path, not condition pass
        assertEquals("attribute_not_exists(vehicleId) OR #status <> :open",
                mkPut.conditionExpression());
        assertEquals("OPEN", mkPut.expressionAttributeValues().get(":open").s());
        assertNull(mkPut.expressionAttributeValues().get(":now")); // :now must be absent
        assertEquals("status", mkPut.expressionAttributeNames().get("#status"));
    }

    // ── 1b. attribute names AVX reads (prompt 104) ──────────────────────────────
    // AVX reads these names from the episode item: bidi_app._fetch_active_events,
    // lambdas/avx-critical-events-consumer, agents/health/cms_critical_events_source,
    // lambdas/api-vehicle-context. AVX once read `alert_code` (the RULES table's name) and
    // would have dropped every live episode. Renaming any of these breaks AVX silently.
    @Test
    public void open_episodeItem_attributeNamesAvxReads_pinned() throws Exception {
        FakeDdb fake = new FakeDdb();
        store(fake).open(episode("V1", "critical_event.tire_fast_leak", 2), 1_000_000L);
        Put epPut = fake.transactWrites.get(0).transactItems().get(0).put();
        for (String name : new String[]{"vehicleId", "episodeKey", "alertCode", "status",
                "notified", "openedAtCarMs", "inputsHash"}) {
            assertTrue("episode item lacks " + name, epPut.item().containsKey(name));
        }
        assertNull(epPut.item().get("alert_code"));
        assertEquals("OPEN", epPut.item().get("status").s());
    }

    // ── 1c. notified-episode open — notifiedAt present in episode item ─────────
    // episodeItem writes notifiedAt only when e.notifiedAtMs != null. A rename of the DDB
    // attribute to the Java field name would break AVX's D7 age filter on every read path.
    @Test
    public void open_notifiedEpisode_notifiedAtPresent() throws Exception {
        FakeDdb fake = new FakeDdb();
        store(fake).open(episodeNotified("V4", "critical_event.tire_fast_leak", 50_000L), 2_000_000L);
        Put epPut = fake.transactWrites.get(0).transactItems().get(0).put();
        assertTrue("episode item must have notifiedAt", epPut.item().containsKey("notifiedAt"));
    }

    // ── 2. duplicate-open → ALREADY_OPEN (open condition drop → this fails) ──

    @Test
    public void open_duplicateOpenBlocked_alreadyOpen() throws Exception {
        FakeDdb fake = new FakeDdb();
        Episode e = episode("V2", "critical_event.tire_fast_leak", 1);
        long now = 2_000_000L;

        fake.script.add(transactionCancelled("None", "ConditionalCheckFailed"));

        Map<String, AttributeValue> mkItem = new LinkedHashMap<>();
        mkItem.put("vehicleId", s("V2"));
        mkItem.put("episodeKey", s("OPEN#critical_event.tire_fast_leak"));
        mkItem.put("openEpisodeKey", s(Episode.episodeKey("critical_event.tire_fast_leak", 120000L)));
        mkItem.put("status", s("OPEN"));
        mkItem.put("notified", AttributeValue.builder().bool(false).build());
        mkItem.put("expiresAtMs", AttributeValue.builder().n(String.valueOf(now + 1000L)).build());
        mkItem.put("form", s("per_wheel"));
        mkItem.put("openedAtCarMs", AttributeValue.builder().n("120000").build());
        mkItem.put("ruleVersion", AttributeValue.builder().n("1").build());
        fake.script.add(GetItemResponse.builder().item(mkItem).build());

        EpisodeStore.OpenResult result = store(fake).open(e, now);

        assertEquals(EpisodeStore.OpenOutcome.ALREADY_OPEN, result.outcome);
        assertNotNull(result.existing);
        assertEquals("V2", result.existing.vehicleId);
        assertEquals("critical_event.tire_fast_leak", result.existing.eventId);
        // getItem used consistent read
        assertTrue(fake.getItemRequests.get(0).consistentRead());
    }

    // ── 3. promote — sets notified on marker + episode ────────────────────────

    @Test
    public void promote_setsNotified() throws Exception {
        FakeDdb fake = new FakeDdb();
        boolean r = store(fake).promote("V1", "evt1", Episode.episodeKey("evt1", 100L), 9999L);
        assertTrue(r);
        assertEquals(1, fake.transactWrites.size());
        TransactWriteItemsRequest req = fake.transactWrites.get(0);
        Update mkUpd = req.transactItems().get(0).update();
        assertEquals("OPEN#evt1", mkUpd.key().get("episodeKey").s());
        assertTrue(mkUpd.conditionExpression().contains("notified = :f"));
        assertTrue(mkUpd.conditionExpression().contains("openEpisodeKey = :epKey"));
        assertTrue("marker UpdateExpression must contain notifiedAt", mkUpd.updateExpression().contains("notifiedAt ="));
        // episode update sets notifiedAt
        Update epUpd = req.transactItems().get(1).update();
        assertTrue(epUpd.updateExpression().contains("notifiedAt ="));
    }

    // ── 4. promote idempotent — double-notify mutation catcher ───────────────

    @Test
    public void promote_onlyOnce_idempotent() throws Exception {
        FakeDdb fake = new FakeDdb();
        // second call: condition fails
        fake.script.add(TransactWriteItemsResponse.builder().build());  // first call: success
        fake.script.add(transactionCancelled("ConditionalCheckFailed", "None"));
        DynamoEpisodeStore s = store(fake);
        assertTrue(s.promote("V1", "evt1", Episode.episodeKey("evt1", 100L), 1L));
        assertFalse(s.promote("V1", "evt1", Episode.episodeKey("evt1", 100L), 2L));
        assertEquals(2, fake.transactWrites.size());
    }

    // ── 5. close — closes marker + episode ───────────────────────────────────

    @Test
    public void close_closesEpisodeAndMarker() throws Exception {
        FakeDdb fake = new FakeDdb();
        boolean r = store(fake).close("V1", "evt1", Episode.episodeKey("evt1", 100L),
                Episode.Status.CLEARED, 200L, 300L);
        assertTrue(r);
        assertEquals(1, fake.transactWrites.size());
        TransactWriteItemsRequest req = fake.transactWrites.get(0);
        Update mkUpd = req.transactItems().get(0).update();
        assertEquals("OPEN#evt1", mkUpd.key().get("episodeKey").s());
        assertEquals("CLEARED", mkUpd.expressionAttributeValues().get(":status").s());
        assertTrue(mkUpd.conditionExpression().contains("openEpisodeKey = :epKey"));
        // the episode update must not create a partial item when the episode row is missing
        assertEquals("attribute_exists(episodeKey)", req.transactItems().get(1).update().conditionExpression());
    }

    // ── 5b. open: marker vanished twice → bounded, throws (no unbounded recursion) ─

    @Test
    public void open_cancelledAgainAfterRetry_throws() throws Exception {
        FakeDdb fake = new FakeDdb();
        fake.script.add(transactionCancelled("None", "ConditionalCheckFailed"));
        fake.script.add(GetItemResponse.builder().build());
        fake.script.add(transactionCancelled("None", "ConditionalCheckFailed"));
        try {
            store(fake).open(episode("V6", "evt_race", 1), 5_000L);
            fail("expected EpisodeStoreException");
        } catch (EpisodeStoreException ex) { /* expected */ }
        assertEquals(2, fake.transactWrites.size());
    }

    // ── 6. close returns false on condition fail + not retried ────────────────

    @Test
    public void close_conditionalFailure_notRetried() throws Exception {
        FakeDdb fake = new FakeDdb();
        fake.script.add(transactionCancelled("ConditionalCheckFailed", "None"));
        boolean r = store(fake).close("V1", "evt1", Episode.episodeKey("evt1", 100L),
                Episode.Status.CLEARED, 200L, 300L);
        assertFalse(r);
        assertEquals(1, fake.transactWrites.size());  // not retried — mutation catcher
    }

    // ── 7. openMarkers — query + pagination ───────────────────────────────────

    @Test
    public void openMarkers_returnsOpenMarkers() throws Exception {
        FakeDdb fake = new FakeDdb();
        Map<String, AttributeValue> mkItem = new LinkedHashMap<>();
        mkItem.put("vehicleId", s("V3"));
        mkItem.put("episodeKey", s("OPEN#evt2"));
        mkItem.put("openEpisodeKey", s("EP#evt2#55000"));
        mkItem.put("status", s("OPEN"));
        mkItem.put("notified", AttributeValue.builder().bool(true).build());
        mkItem.put("expiresAtMs", AttributeValue.builder().n("99999").build());
        mkItem.put("form", s("default"));
        mkItem.put("openedAtCarMs", AttributeValue.builder().n("55000").build());
        mkItem.put("ruleVersion", AttributeValue.builder().n("2").build());
        fake.script.add(QueryResponse.builder().items(List.of(mkItem)).build());

        List<EpisodeStore.Marker> markers = store(fake).openMarkers("V3");
        assertEquals(1, markers.size());
        assertEquals("V3", markers.get(0).vehicleId);
        assertEquals("evt2", markers.get(0).eventId);
        // the engine promotes and closes by this key: it must be the episode's key, never "OPEN#..."
        assertEquals("EP#evt2#55000", markers.get(0).episodeKey);
        assertEquals(Episode.Status.OPEN, markers.get(0).status);
        QueryRequest qr = fake.queryRequests.get(0);
        assertTrue(qr.keyConditionExpression().contains("begins_with"));
        assertEquals("OPEN#", qr.expressionAttributeValues().get(":pfx").s());
        assertTrue(qr.consistentRead());
    }

    // ── 8. putCoverage writes the item ────────────────────────────────────────

    @Test
    public void putCoverage_writesItem() throws Exception {
        FakeDdb fake = new FakeDdb();
        EpisodeStore.CoverageItem ci = new EpisodeStore.CoverageItem("V1", "evt1", 1, "per_wheel",
                Map.of("per_wheel", new EpisodeStore.CoverageItem.FormCoverage(
                        EpisodeStore.CoverageItem.FormState.RUNNABLE, null,
                        Map.of(196, 120000L), Map.of(196, 15000L))),
                System.currentTimeMillis());
        store(fake).putCoverage(ci);
        assertEquals(1, fake.putItemRequests.size());
        PutItemRequest pr = fake.putItemRequests.get(0);
        assertEquals(TABLE, pr.tableName());
        assertEquals("COV#evt1", pr.item().get("episodeKey").s());
        assertEquals("V1", pr.item().get("vehicleId").s());
    }

    // ── 9. inputsHash — literal expected value ────────────────────────────────

    @Test
    public void inputsHash_stableAndKnown() throws Exception {
        Episode.EvidenceReading r = new Episode.EvidenceReading(42, "v", 1000L, 3.0, "last", 500L);
        String hash = DynamoEpisodeStore.inputsHash(List.of(r));
        // compute expected from canonical JSON (sorted keys, no whitespace)
        String json = "[{\"carTimeMs\":1000,\"field\":\"v\",\"signalId\":42,\"value\":3.0,\"window\":\"last\",\"windowStartMs\":500}]";
        byte[] d = MessageDigest.getInstance("SHA-256").digest(json.getBytes(StandardCharsets.UTF_8));
        StringBuilder sb = new StringBuilder(64);
        for (byte b : d) sb.append(String.format("%02x", b));
        assertEquals(sb.toString(), hash);
        // stable: calling again with same list gives same hash
        assertEquals(hash, DynamoEpisodeStore.inputsHash(List.of(r)));
    }

    // ── 10. evidence cap 500 → 100 (evidence-cap mutation catcher) ───────────

    @Test
    public void open_evidenceCappedAt100() throws Exception {
        FakeDdb fake = new FakeDdb();
        Episode e = episode("V4", "evt_cap", 500);
        store(fake).open(e, 1_000L);
        Put epPut = fake.transactWrites.get(0).transactItems().get(0).put();
        assertEquals(100, epPut.item().get("evidence").l().size());
        assertTrue(epPut.item().get("evidenceTruncated").bool());
        assertEquals("500", epPut.item().get("evidenceCount").n());
    }

    // ── 11. no location fields in any evidence attribute ──────────────────────

    @Test
    public void noLocationFieldsInEvidence() throws Exception {
        FakeDdb fake = new FakeDdb();
        Episode e = episode("V5", "evt_loc", 3);
        store(fake).open(e, 1_000L);
        Put epPut = fake.transactWrites.get(0).transactItems().get(0).put();
        Set<String> forbidden = new HashSet<>(Arrays.asList("lat", "lng", "latitude", "longitude", "heading"));
        for (AttributeValue av : epPut.item().get("evidence").l())
            for (String key : av.m().keySet())
                assertFalse("location field in evidence: " + key, forbidden.contains(key));
    }

    // ── 12. throttling: retries then throws EpisodeStoreException ─────────────

    @Test
    public void throttling_retriesAndThrows() throws Exception {
        FakeDdb fake = new FakeDdb();
        List<Long> sleeps = new ArrayList<>();
        DynamoEpisodeStore s = new DynamoEpisodeStore(fake, TABLE, sleeps::add);
        for (int i = 0; i <= DynamoEpisodeStore.MAX_RETRIES; i++)
            fake.script.add(ProvisionedThroughputExceededException.builder()
                    .awsErrorDetails(AwsErrorDetails.builder()
                            .errorCode("ProvisionedThroughputExceeded").errorMessage("x").build())
                    .build());
        try {
            s.open(episode("VT", "evt_throttle", 1), 1L);
            fail("expected EpisodeStoreException");
        } catch (EpisodeStoreException ex) { /* expected */ }
        assertEquals(DynamoEpisodeStore.MAX_RETRIES, sleeps.size());
    }

    // ── C4. expired-marker cancel: close old episode, retry open ─────────────

    @Test
    public void open_expiredMarkerCancel_closesOldAndReopens() throws Exception {
        FakeDdb fake = new FakeDdb();
        Episode e = episode("V7", "critical_event.tire_fast_leak", 2);
        long now = 5_000_000L;
        String oldEpKey = "EP#critical_event.tire_fast_leak#99000";

        // 1. First open: marker ConditionalCheckFailed (index 1)
        fake.script.add(transactionCancelled("None", "ConditionalCheckFailed"));
        // 2. GetItem returns expired OPEN marker
        Map<String, AttributeValue> mkItem = new LinkedHashMap<>();
        mkItem.put("vehicleId", s("V7"));
        mkItem.put("episodeKey", s("OPEN#critical_event.tire_fast_leak"));
        mkItem.put("openEpisodeKey", s(oldEpKey));
        mkItem.put("status", s("OPEN"));
        mkItem.put("notified", AttributeValue.builder().bool(false).build());
        mkItem.put("expiresAtMs", AttributeValue.builder().n(String.valueOf(now - 1000L)).build()); // expired
        mkItem.put("form", s("per_wheel"));
        mkItem.put("openedAtCarMs", AttributeValue.builder().n("99000").build());
        mkItem.put("ruleVersion", AttributeValue.builder().n("1").build());
        fake.script.add(GetItemResponse.builder().item(mkItem).build());
        // 3. close of old episode: success
        // 4. retry open: success

        EpisodeStore.OpenResult result = store(fake).open(e, now);

        assertEquals(EpisodeStore.OpenOutcome.OPENED, result.outcome);
        // Three transact writes: original open, close of old episode, retry open
        assertEquals(3, fake.transactWrites.size());
        // The close request (index 1) must name the old episode key
        TransactWriteItemsRequest closeReq = fake.transactWrites.get(1);
        // Episode update (item[1]): key targets the old episode key
        Update epUpdate = closeReq.transactItems().get(1).update();
        assertEquals(oldEpKey, epUpdate.key().get("episodeKey").s());
        // Marker update (item[0]): condition checks openEpisodeKey = :epKey
        Update mkUpdate = closeReq.transactItems().get(0).update();
        assertEquals(oldEpKey, mkUpdate.expressionAttributeValues().get(":epKey").s());
    }

    // ── W7. episode key already exists → EPISODE_EXISTS ──────────────────────

    @Test
    public void open_episodeKeyExists_episodeExistsOutcome() throws Exception {
        FakeDdb fake = new FakeDdb();
        Episode e = episode("V8", "critical_event.tire_fast_leak", 1);

        // Episode item ConditionalCheckFailed (index 0), marker None (index 1)
        fake.script.add(transactionCancelled("ConditionalCheckFailed", "None"));

        EpisodeStore.OpenResult result = store(fake).open(e, 1_000L);

        assertEquals(EpisodeStore.OpenOutcome.EPISODE_EXISTS, result.outcome);
        assertNull(result.existing);
        // No GetItem call — EPISODE_EXISTS returns immediately
        assertEquals(0, fake.getItemRequests.size());
        // No retry open
        assertEquals(1, fake.transactWrites.size());
    }

    @Test
    public void open_bothConditionsFail_openUnexpiredMarker_adoptedNotEpisodeExists() throws Exception {
        // Replay after restore while the episode is still open: the episode item exists AND the marker is OPEN.
        // The marker wins: ALREADY_OPEN with the stored marker, so the engine adopts the open episode.
        FakeDdb fake = new FakeDdb();
        Episode e = episode("V9", "critical_event.tire_fast_leak", 1);
        long now = 5_000_000L;
        fake.script.add(transactionCancelled("ConditionalCheckFailed", "ConditionalCheckFailed"));
        Map<String, AttributeValue> mkItem = new LinkedHashMap<>();
        mkItem.put("vehicleId", s("V9"));
        mkItem.put("episodeKey", s("OPEN#critical_event.tire_fast_leak"));
        mkItem.put("openEpisodeKey", s(e.episodeKey));
        mkItem.put("status", s("OPEN"));
        mkItem.put("notified", AttributeValue.builder().bool(true).build());
        mkItem.put("expiresAtMs", AttributeValue.builder().n(String.valueOf(now + 60_000L)).build());
        mkItem.put("form", s("per_wheel"));
        mkItem.put("openedAtCarMs", AttributeValue.builder().n("99000").build());
        mkItem.put("ruleVersion", AttributeValue.builder().n("1").build());
        fake.script.add(GetItemResponse.builder().item(mkItem).build());

        EpisodeStore.OpenResult result = store(fake).open(e, now);

        assertEquals(EpisodeStore.OpenOutcome.ALREADY_OPEN, result.outcome);
        assertNotNull(result.existing);
        assertEquals(e.episodeKey, result.existing.episodeKey);
        assertEquals(1, fake.transactWrites.size());
    }

    // ── W8. SdkClientException wrapped + transient then success ──────────────

    @Test
    public void withRetry_sdkClientException_wrappedAsEpisodeStoreException() throws Exception {
        FakeDdb fake = new FakeDdb();
        for (int i = 0; i <= DynamoEpisodeStore.MAX_RETRIES; i++)
            fake.script.add(software.amazon.awssdk.core.exception.SdkClientException.create("connect timed out"));
        try {
            store(fake).promote("V1", "evt1", Episode.episodeKey("evt1", 100L), 1L);
            fail("expected EpisodeStoreException");
        } catch (EpisodeStoreException ex) { /* expected */ }
        catch (RuntimeException other) { fail("escaped as " + other.getClass().getName()); }
        // All MAX_RETRIES+1 attempts were tried
        assertEquals(DynamoEpisodeStore.MAX_RETRIES + 1, fake.transactWrites.size());
    }

    @Test
    public void withRetry_transientSdkClientException_thenSuccess() throws Exception {
        FakeDdb fake = new FakeDdb();
        // First call: transient failure; second call: success
        fake.script.add(software.amazon.awssdk.core.exception.SdkClientException.create("temporary"));
        // second call will return null → default success response
        boolean r = store(fake).promote("V1", "evt1", Episode.episodeKey("evt1", 100L), 1L);
        assertTrue(r);
        assertEquals(2, fake.transactWrites.size());
    }

    // ── W9. evidenceCount preserved when engine already truncated ─────────────

    @Test
    public void open_evidenceCountPreservedWhenAlreadyTruncated() throws Exception {
        FakeDdb fake = new FakeDdb();
        // 100 readings, evidenceTruncated=true, evidenceCount=120 (pre-truncated by engine)
        List<Episode.EvidenceReading> ev = new ArrayList<>();
        for (int i = 0; i < 100; i++)
            ev.add(new Episode.EvidenceReading(196, "tire_p_fl", 1000L * i, 32.0, "last", 60000L));
        Episode e = new Episode("V9", "critical_event.tire_fast_leak",
                Episode.episodeKey("critical_event.tire_fast_leak", 120000L),
                "EVT_TIRE_FAST_LEAK", 1, "critical-event-engine/1", "per_wheel", "FL",
                false, null, 120000L, System.currentTimeMillis(),
                System.currentTimeMillis() + 86_400_000L, System.currentTimeMillis(),
                null, ev, List.of(), true, 120);
        store(fake).open(e, 1L);
        Put epPut = fake.transactWrites.get(0).transactItems().get(0).put();
        assertEquals("stored evidenceCount must be engine's 120, not list size 100",
                "120", epPut.item().get("evidenceCount").n());
        assertTrue(epPut.item().get("evidenceTruncated").bool());
    }

    // ── S4. inputsHash is order-independent (sorted by signalId then carTime) ─

    @Test
    public void inputsHash_orderIndependent() {
        Episode.EvidenceReading a = new Episode.EvidenceReading(196, "fl", 1000L, 30.0, "last", 0L);
        Episode.EvidenceReading b = new Episode.EvidenceReading(197, "fr", 2000L, 29.0, "last", 0L);
        // Two orderings of the same readings must hash identically
        String h1 = DynamoEpisodeStore.inputsHash(List.of(a, b));
        String h2 = DynamoEpisodeStore.inputsHash(List.of(b, a));
        assertEquals("inputsHash must be order-independent", h1, h2);
        // Also verify same-signal, different carTime ordering
        Episode.EvidenceReading c = new Episode.EvidenceReading(196, "fl", 500L, 31.0, "prev", 0L);
        String h3 = DynamoEpisodeStore.inputsHash(List.of(a, c));
        String h4 = DynamoEpisodeStore.inputsHash(List.of(c, a));
        assertEquals(h3, h4);
    }

    // ── S5. throttle/conflict cancellation is retried ─────────────────────────

    @Test
    public void withRetry_throttleCancelRetried() throws Exception {
        FakeDdb fake = new FakeDdb();
        // First: throttle cancellation (all reasons ThrottlingError/None); second: success
        fake.script.add(transactionCancelled("ThrottlingError", "None"));
        // second call returns default success
        store(fake).promote("V1", "evt1", Episode.episodeKey("evt1", 100L), 1L);
        // Must have retried: two transact writes
        assertEquals(2, fake.transactWrites.size());
    }

    // ── helpers ───────────────────────────────────────────────────────────────

    private static AttributeValue s(String v) { return AttributeValue.builder().s(v).build(); }

    private static TransactionCanceledException transactionCancelled(String... codes) {
        List<CancellationReason> reasons = new ArrayList<>();
        for (String c : codes) reasons.add(CancellationReason.builder().code(c).build());
        return TransactionCanceledException.builder()
                .awsErrorDetails(AwsErrorDetails.builder()
                        .errorCode("TransactionCanceledException").errorMessage("cancelled").build())
                .cancellationReasons(reasons)
                .build();
    }
}
