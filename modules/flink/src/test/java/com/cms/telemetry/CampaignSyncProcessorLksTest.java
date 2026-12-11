// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
/*
 * Tests for T3.2b / FG3.4: the guarded LKS state-template sync call in CampaignSyncProcessor.
 *
 * Uses reflection-based sink builder (same pattern as CampaignSyncProcessorStatusTest)
 * to inject fakes without requiring network calls.
 *
 * Covers:
 *   1. Flag false → no LKS config publish; lksStore stays null (never touches DDB for LKS).
 *   2. First check-in with lksEnabled=true → SYNC written, then config published.
 *   3. Isolation: LKS store scan throws → rest of invoke still runs (lastCheckin updated).
 *   A-C1: full UpdateItemRequest recorded; lastVersion equals published message version;
 *         sent map holds every ID in state_templates_to_add.
 *   A-W7: injected clock; SYNC at t=0 and t=60 s, none at t=30 s; status on change and
 *         at 5-min heartbeat only; MISSING at the third check-in without the template ID.
 *   R8  : disabled with injected recording store → zero store calls.
 *   W3  : manifest published when check-in lacks manifest syncId; 15 s rate-limiter.
 *   W2  : final NOT_SENT written once for a template that left the desired set.
 *   W5  : previous state and check-in counter seeded from readStatus on first observation.
 */
package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.DecoderManifestOuterClass.*;
import com.cms.telemetry.proto.StateTemplatesProto;
import org.junit.Test;
import software.amazon.awssdk.core.SdkBytes;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;
import software.amazon.awssdk.services.iotdataplane.IotDataPlaneClient;
import software.amazon.awssdk.services.iotdataplane.model.*;

import java.lang.reflect.Field;
import java.util.*;
import java.util.concurrent.atomic.AtomicLong;
import java.util.function.LongSupplier;

import static org.junit.Assert.*;

public class CampaignSyncProcessorLksTest {

    private static final String VIN      = "1HGBH41JXMN109186";
    private static final String MANIFEST = "lks-test-m@abc123def456";

    // ═════════════════════════════════════════════════════════════════════════
    // DynamoDB fakes
    // ═════════════════════════════════════════════════════════════════════════

    /**
     * DynamoDB fake that records all UpdateItemRequests in full (A-C1).
     * scan()     — returns one built-in DEF (vehicle-status, signal 66)
     * query()    — returns empty (no per-car assignments)
     * getItem()  — returns empty (no prior SYNC item, no stored status)
     * updateItem — records the full UpdateItemRequest
     */
    static class FakeLksDdb implements DynamoDbClient {
        /** Full UpdateItemRequests recorded in call order. */
        final List<UpdateItemRequest> updateCalls = new ArrayList<>();
        /** Scan, Query and GetItem calls made on this fake (the base implementations count). */
        int readCalls = 0;

        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}

        @Override
        public ScanResponse scan(ScanRequest r) {
            readCalls++;
            // Built-in DEF row; autoDeploy=true ensures desiredFor() returns it.
            Map<String, AttributeValue> def = new LinkedHashMap<>();
            def.put("pk",        AttributeValue.fromS("TEMPLATE#vehicle-status"));
            def.put("sk",        AttributeValue.fromS("DEF"));
            def.put("name",      AttributeValue.fromS("vehicle-status"));
            def.put("signalIds", AttributeValue.fromL(
                    Collections.singletonList(AttributeValue.fromN("66"))));
            def.put("builtIn",    AttributeValue.fromBool(true));
            def.put("autoDeploy", AttributeValue.fromBool(true));
            def.put("defaultStrategy", AttributeValue.fromM(Map.of(
                    "periodic", AttributeValue.fromM(Map.of(
                            "periodMs", AttributeValue.fromN("5000"))))));
            return ScanResponse.builder().items(Collections.singletonList(def)).build();
        }

        @Override
        public QueryResponse query(QueryRequest r) {
            readCalls++;
            return QueryResponse.builder().items(Collections.emptyList()).count(0).build();
        }

        @Override
        public GetItemResponse getItem(GetItemRequest r) {
            readCalls++;
            return GetItemResponse.builder().item(Collections.emptyMap()).build();
        }

        @Override
        public UpdateItemResponse updateItem(UpdateItemRequest r) {
            updateCalls.add(r);
            return UpdateItemResponse.builder().build();
        }

        /** True if at least one UpdateItem with sk = "SYNC" was recorded. */
        boolean syncWasWritten() {
            for (UpdateItemRequest r : updateCalls) {
                AttributeValue sk = r.key().get(LksSyncStore.STATE_SK);
                if (sk != null && LksSyncStore.SYNC_SK.equals(sk.s())) return true;
            }
            return false;
        }

        /** Returns the first SYNC UpdateItemRequest, or null if none recorded. */
        UpdateItemRequest getSyncUpdate() {
            for (UpdateItemRequest r : updateCalls) {
                AttributeValue sk = r.key().get(LksSyncStore.STATE_SK);
                if (sk != null && LksSyncStore.SYNC_SK.equals(sk.s())) return r;
            }
            return null;
        }

        /** Returns the first TEMPLATE#{name} UpdateItemRequest, or null. */
        UpdateItemRequest getStatusUpdate(String name) {
            String wantSk = LksSyncStore.STATUS_SK_PREFIX + name;
            for (UpdateItemRequest r : updateCalls) {
                AttributeValue sk = r.key().get(LksSyncStore.STATE_SK);
                if (sk != null && wantSk.equals(sk.s())) return r;
            }
            return null;
        }

        /** Count UpdateItem calls with sk = "SYNC". */
        long syncWriteCount() {
            return updateCalls.stream()
                    .map(r -> r.key().get(LksSyncStore.STATE_SK))
                    .filter(sk -> sk != null && LksSyncStore.SYNC_SK.equals(sk.s()))
                    .count();
        }

        /** Count UpdateItem calls for TEMPLATE#{name} status. */
        long statusWriteCount(String name) {
            String wantSk = LksSyncStore.STATUS_SK_PREFIX + name;
            return updateCalls.stream()
                    .map(r -> r.key().get(LksSyncStore.STATE_SK))
                    .filter(sk -> sk != null && wantSk.equals(sk.s()))
                    .count();
        }
    }

    /**
     * DynamoDB fake that throws on scan() — simulates desiredFor() failure so the
     * LKS try/catch is exercised.
     */
    static class FailingScanDdb extends FakeLksDdb {
        @Override
        public ScanResponse scan(ScanRequest r) {
            throw new RuntimeException("simulated LKS scan failure");
        }
    }

    /**
     * No-op DynamoDB stub for the sink's main {@code ddb} field (campaign path).
     */
    static class NoopCampaignDdb implements DynamoDbClient {
        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
        @Override public ScanResponse scan(ScanRequest r) {
            return ScanResponse.builder().items(Collections.emptyList()).build();
        }
        @Override public GetItemResponse getItem(GetItemRequest r) {
            return GetItemResponse.builder().item(Collections.emptyMap()).build();
        }
    }

    /**
     * FakeLksDdb variant whose getItem() returns a stored MISSING status for
     * "vehicle-status" (used in A-W5 seeding tests).
     */
    static class MissingStatusDdb extends FakeLksDdb {
        private final String syncIdForMissing;

        MissingStatusDdb(String syncIdForMissing) {
            this.syncIdForMissing = syncIdForMissing;
        }

        @Override
        public GetItemResponse getItem(GetItemRequest r) {
            AttributeValue skAv = r.key().get(LksSyncStore.STATE_SK);
            if (skAv != null && skAv.s() != null
                    && skAv.s().equals(LksSyncStore.STATUS_SK_PREFIX + "vehicle-status")) {
                Map<String, AttributeValue> item = new LinkedHashMap<>();
                item.put(LksSyncStore.STATE_SK, AttributeValue.fromS(skAv.s()));
                item.put(LksSyncStore.F_SYNC_STATUS,
                        AttributeValue.fromS(CheckinReconciler.Status.MISSING.name()));
                item.put(LksSyncStore.F_SYNC_ID, AttributeValue.fromS(syncIdForMissing));
                return GetItemResponse.builder().item(item).build();
            }
            return GetItemResponse.builder().item(Collections.emptyMap()).build();
        }
    }

    /**
     * FakeLksDdb variant whose desiredFor() returns a reduced set that EXCLUDES
     * "vehicle-status" (used in A-W2 departed-template tests).
     */
    static class EmptyDesiredDdb extends FakeLksDdb {
        @Override
        public ScanResponse scan(ScanRequest r) {
            // Return no built-ins → desired set is empty.
            return ScanResponse.builder().items(Collections.emptyList()).build();
        }
    }

    // ═════════════════════════════════════════════════════════════════════════
    // IoT fakes
    // ═════════════════════════════════════════════════════════════════════════

    /** Records all publish topics and payloads in call order. */
    static class RecordingIot implements IotDataPlaneClient {
        final List<String> publishedTopics = new ArrayList<>();
        final List<byte[]>  publishedPayloads = new ArrayList<>();

        @Override public String serviceName() { return "iot-data-plane"; }
        @Override public void close() {}

        @Override
        public PublishResponse publish(PublishRequest r) {
            publishedTopics.add(r.topic());
            publishedPayloads.add(r.payload() == null ? new byte[0]
                    : r.payload().asByteArray());
            return PublishResponse.builder().build();
        }

        boolean publishedConfigTopic() {
            return publishedTopics.stream().anyMatch(t -> t.endsWith("/last_known_states/config"));
        }

        boolean publishedManifestTopic() {
            return publishedTopics.stream().anyMatch(t -> t.endsWith("/decoder_manifests"));
        }

        long manifestPublishCount() {
            return publishedTopics.stream()
                    .filter(t -> t.endsWith("/decoder_manifests")).count();
        }

        /** Returns the payload bytes published to .../last_known_states/config, or null. */
        byte[] getConfigPayload() {
            for (int i = 0; i < publishedTopics.size(); i++) {
                if (publishedTopics.get(i).endsWith("/last_known_states/config"))
                    return publishedPayloads.get(i);
            }
            return null;
        }
    }

    /**
     * IoT fake that THROWS on the last_known_states/config topic.
     * Used in the ordering test: with correct code (SYNC written first), the
     * SYNC write completes before the exception fires.
     */
    static class ThrowingOnConfigIot extends RecordingIot {
        @Override
        public PublishResponse publish(PublishRequest r) {
            if (r.topic() != null && r.topic().endsWith("/last_known_states/config")) {
                throw new RuntimeException("simulated IoT publish failure");
            }
            return super.publish(r);
        }
    }

    /** No-op IoT stub. */
    static class NoopIot implements IotDataPlaneClient {
        @Override public String serviceName() { return "iot-data-plane"; }
        @Override public void close() {}
        @Override
        public PublishResponse publish(PublishRequest r) {
            return PublishResponse.builder().build();
        }
    }

    // ═════════════════════════════════════════════════════════════════════════
    // ManifestInfo helper
    // ═════════════════════════════════════════════════════════════════════════

    /** ManifestInfo whose signal set includes signal 66 (the built-in DEF's signal). */
    private static CampaignSyncProcessor.ManifestInfo lksManifest() {
        DecoderManifest.Builder dm = DecoderManifest.newBuilder().setSyncId(MANIFEST);
        dm.addCanSignals(CANSignal.newBuilder().setSignalId(66).build());
        byte[] bytes = dm.build().toByteArray();
        Set<Integer> sigs = Collections.singleton(66);
        return new CampaignSyncProcessor.ManifestInfo(
                bytes, MANIFEST, SyncIds.baseName(MANIFEST),
                Collections.unmodifiableSet(sigs));
    }

    // ═════════════════════════════════════════════════════════════════════════
    // Sink builder (reflection-based, same pattern as CampaignSyncProcessorStatusTest)
    // ═════════════════════════════════════════════════════════════════════════

    private CampaignSyncProcessor.CampaignSyncSink buildSink(
            boolean lksEnabled,
            DynamoDbClient campaignDdb,
            DynamoDbClient lksDdb,
            IotDataPlaneClient iotData,
            LongSupplier clock) throws Exception {

        CampaignSyncProcessor.CampaignSyncSink sink;
        if (lksEnabled) {
            sink = new CampaignSyncProcessor.CampaignSyncSink(
                    "test-campaigns", "test-bucket", "us-east-2", "", "",
                    true, "test-templates", "test-vehicle-state");
        } else {
            sink = new CampaignSyncProcessor.CampaignSyncSink(
                    "test-campaigns", "test-bucket", "us-east-2", "", "");
        }

        set(sink, "ddb",       campaignDdb);
        set(sink, "iotData",   iotData);
        set(sink, "manifestInfoCache", makeManifestCache(lksManifest()));
        set(sink, "manifestDelivered", new HashSet<String>());
        set(sink, "vinToVehicleId",    new HashMap<String, String>());
        set(sink, "lastCheckin",       new HashMap<String, Long>());
        set(sink, "syncedVehicles",    new HashSet<String>());

        // Non-empty campaigns cache (one no-match dummy) prevents getCachedCampaignsForVehicle
        // from calling refreshCampaignsCache() on the first invoke.
        Map<String, AttributeValue> dummy = new HashMap<>();
        dummy.put("targetArn", AttributeValue.fromS("vehicle:OTHER_VIN"));
        dummy.put("status", AttributeValue.fromS("RUNNING"));
        dummy.put("campaignId", AttributeValue.fromS("dummy-noop"));
        set(sink, "allCampaignsCache", new ArrayList<>(Collections.singletonList(dummy)));
        set(sink, "campaignsCacheTime", System.currentTimeMillis());
        set(sink, "cacheTime",         System.currentTimeMillis());
        set(sink, "lastStaleCheck",    System.currentTimeMillis());

        set(sink, "syncStatusSink",         new CampaignSyncProcessorStatusTest.RecordingSink());
        set(sink, "lastPublishedPlanByVin",  new HashMap<>());
        set(sink, "syncIdFirstPublishedFor", new HashMap<>());
        set(sink, "checkinsSinceSyncId",     new HashMap<>());
        set(sink, "lastCarState",            new HashMap<>());
        set(sink, "lastCarStatusWrite",      new HashMap<>());
        set(sink, "lastWrittenRowSyncId",    new HashMap<>());
        set(sink, "clock", clock);

        if (lksEnabled) {
            LksSyncStore store = new LksSyncStore(lksDdb, "test-templates", "test-vehicle-state");
            set(sink, "lksStore",                store);
            set(sink, "lksSyncByVin",            new HashMap<>());
            set(sink, "lksSyncReadDone",         new HashSet<>());
            set(sink, "lksPrevStateByKey",       new HashMap<>());
            set(sink, "lksCheckinCountByKey",    new HashMap<>());
            set(sink, "lksSyncIdForKey",         new HashMap<>());
            set(sink, "lksLastSyncWriteAt",      new HashMap<>());
            set(sink, "lksLastStatusWriteAt",    new HashMap<>());
            set(sink, "lksLastManifestPublishAt", new HashMap<>());
            set(sink, "lksNotSentWrittenByKey",  new HashSet<>());
            set(sink, "lksManifestPublishCountByVin", new HashMap<>());
        }

        return sink;
    }

    private static Map<String, CampaignSyncProcessor.ManifestInfo> makeManifestCache(
            CampaignSyncProcessor.ManifestInfo manifest) {
        Map<String, CampaignSyncProcessor.ManifestInfo> cache = new HashMap<>();
        if (manifest != null) cache.put("binary", manifest);
        return cache;
    }

    private static void set(Object target, String fieldName, Object value) throws Exception {
        Field f = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredField(fieldName);
        f.setAccessible(true);
        f.set(target, value);
    }

    /** Sets every null {@code lks*} Map/Set field of the sink to an empty HashMap/HashSet. */
    private static void initAllLksCollections(Object sink) throws Exception {
        for (Field f : CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredFields()) {
            if (!f.getName().startsWith("lks")) continue;
            f.setAccessible(true);
            if (f.get(sink) != null) continue;
            if (Map.class.isAssignableFrom(f.getType())) f.set(sink, new HashMap<>());
            else if (Set.class.isAssignableFrom(f.getType())) f.set(sink, new HashSet<>());
        }
    }

    @SuppressWarnings("unchecked")
    private static <T> T get(Object target, String fieldName) throws Exception {
        Field f = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredField(fieldName);
        f.setAccessible(true);
        return (T) f.get(target);
    }

    // ═════════════════════════════════════════════════════════════════════════
    // Check-in helpers
    // ═════════════════════════════════════════════════════════════════════════

    /** JSON check-in with documentsParsed=true and no existing LKS doc IDs. */
    private static String checkinWithNoDocs(String vin) throws Exception {
        com.cms.telemetry.proto.CheckinProto.Checkin proto =
                com.cms.telemetry.proto.CheckinProto.Checkin.newBuilder().build();
        String data = Base64.getEncoder().encodeToString(proto.toByteArray());
        return "{\"thingName\":\"" + vin + "\",\"ts\":0,\"data\":\"" + data + "\"}";
    }

    /** JSON check-in that includes the given docIds in documentSyncIds. */
    private static String checkinWithDocs(String vin, String... docIds) throws Exception {
        com.cms.telemetry.proto.CheckinProto.Checkin.Builder b =
                com.cms.telemetry.proto.CheckinProto.Checkin.newBuilder();
        for (String id : docIds) b.addDocumentSyncIds(id);
        String data = Base64.getEncoder().encodeToString(b.build().toByteArray());
        return "{\"thingName\":\"" + vin + "\",\"ts\":0,\"data\":\"" + data + "\"}";
    }

    // ═════════════════════════════════════════════════════════════════════════
    // Helper: extract numeric attribute value from an UpdateItemRequest's :key
    // ═════════════════════════════════════════════════════════════════════════

    private static long extractLong(UpdateItemRequest r, String placeholder) {
        AttributeValue av = r.expressionAttributeValues().get(placeholder);
        assertNotNull("placeholder " + placeholder + " not in expression attribute values", av);
        return Long.parseLong(av.n());
    }

    private static Map<String, AttributeValue> extractMap(UpdateItemRequest r, String placeholder) {
        AttributeValue av = r.expressionAttributeValues().get(placeholder);
        assertNotNull("placeholder " + placeholder + " not in expression attribute values", av);
        return av.m();
    }

    // ═════════════════════════════════════════════════════════════════════════
    // Test 1 — flag false → no LKS config publish; lksStore is null
    // ═════════════════════════════════════════════════════════════════════════

    @Test
    public void flagDisabled_noConfigPublish() throws Exception {
        RecordingIot iot = new RecordingIot();
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(false, new NoopCampaignDdb(), new FakeLksDdb(),
                          iot, System::currentTimeMillis);

        Set<String> sv = get(sink, "syncedVehicles");
        sv.add(VIN);

        sink.invoke(checkinWithNoDocs(VIN), null);

        assertFalse("no last_known_states/config publish when disabled",
                iot.publishedConfigTopic());
        assertNull("lksStore must be null when LKS is disabled",
                get(sink, "lksStore"));
    }

    // ═════════════════════════════════════════════════════════════════════════
    // Test 2 — first check-in: SYNC written BEFORE config published
    // ═════════════════════════════════════════════════════════════════════════

    @Test
    public void firstCheckin_syncWrittenBeforeConfigPublished() throws Exception {
        FakeLksDdb lksDdb = new FakeLksDdb();
        ThrowingOnConfigIot throwOnConfig = new ThrowingOnConfigIot();

        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(true, new NoopCampaignDdb(), lksDdb, throwOnConfig,
                          System::currentTimeMillis);

        Set<String> sv = get(sink, "syncedVehicles");
        sv.add(VIN);

        sink.invoke(checkinWithNoDocs(VIN), null);

        assertTrue("SYNC must be written to DynamoDB before the config publish fires",
                lksDdb.syncWasWritten());
    }

    // ═════════════════════════════════════════════════════════════════════════
    // Test 3 — isolation: LKS store throws → rest of invoke still runs
    // ═════════════════════════════════════════════════════════════════════════

    @Test
    public void lksStoreThrows_restOfInvokeStillRuns() throws Exception {
        FailingScanDdb failingScan = new FailingScanDdb();

        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(true, new NoopCampaignDdb(), failingScan, new NoopIot(),
                          System::currentTimeMillis);

        Set<String> sv = get(sink, "syncedVehicles");
        sv.add(VIN);

        sink.invoke(checkinWithNoDocs(VIN), null);

        Map<String, Long> lastCheckin = get(sink, "lastCheckin");
        assertTrue("lastCheckin must be updated after LKS failure", lastCheckin.containsKey(VIN));
    }

    // ═════════════════════════════════════════════════════════════════════════
    // A-C1 — full UpdateItemRequest recorded; lastVersion and sent map pinned
    // Mutants caught:
    //   R9 : lastVersion = 0 → extractLong(:lv) != version → FAIL
    //   R9c: sent = {} → sentMap.isEmpty() → FAIL
    // ═════════════════════════════════════════════════════════════════════════

    @Test
    public void syncUpdate_lastVersionAndSentMapPinned() throws Exception {
        FakeLksDdb lksDdb = new FakeLksDdb();
        RecordingIot iot   = new RecordingIot();

        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(true, new NoopCampaignDdb(), lksDdb, iot,
                          System::currentTimeMillis);

        Set<String> sv = get(sink, "syncedVehicles");
        sv.add(VIN);

        sink.invoke(checkinWithNoDocs(VIN), null);

        // 1. SYNC item must have been written.
        UpdateItemRequest syncUpdate = lksDdb.getSyncUpdate();
        assertNotNull("SYNC UpdateItemRequest must be recorded", syncUpdate);

        // 2. Published config payload must be present.
        byte[] configBytes = iot.getConfigPayload();
        assertNotNull("config payload must have been published", configBytes);

        // 3. Parse the published StateTemplates message.
        StateTemplatesProto.StateTemplates msg =
                StateTemplatesProto.StateTemplates.parseFrom(configBytes);
        long publishedVersion = msg.getVersion();

        // 4. The stored lastVersion (:lv) must equal the published version.
        long storedLastVersion = extractLong(syncUpdate, ":lv");
        assertEquals("stored lastVersion must equal the published message version",
                publishedVersion, storedLastVersion);

        // 5. The stored sent map (:st) must hold every sync ID in state_templates_to_add.
        Map<String, AttributeValue> sentMap = extractMap(syncUpdate, ":st");
        assertFalse("sent map must be non-empty after a send", sentMap.isEmpty());

        Set<String> addedIds = new HashSet<>();
        for (StateTemplatesProto.StateTemplateInformation sti : msg.getStateTemplatesToAddList()) {
            addedIds.add(sti.getStateTemplateSyncId());
        }
        assertFalse("state_templates_to_add must be non-empty", addedIds.isEmpty());
        for (String id : addedIds) {
            assertTrue("sent map must contain sync ID '" + id + "'", sentMap.containsKey(id));
        }
    }

    // ═════════════════════════════════════════════════════════════════════════
    // A-W7 — clock-driven SYNC and status write timing, plus MISSING at 3 rd check-in
    // Mutants caught:
    //   R10: 60 s heartbeat → 1 h: syncWriteCount at t=60 s = 1, not 2 → FAIL
    //   R11: status every check-in: statusWriteCount at t=15 s = 2, not 1 → FAIL
    //   R12: 5-min status heartbeat dropped: statusWriteCount at t=300 s unchanged → FAIL
    //   R13: counter never advances: MISSING never reached at 3rd check-in → FAIL
    // ═════════════════════════════════════════════════════════════════════════

    @Test
    public void clockDriven_syncAndStatusTimingAndMissing() throws Exception {
        // Build the syncId the planner uses for the built-in template so we can
        // include both syncId AND the manifest's syncId in check-in docs to reach HEALTHY.
        String syncId = StateTemplateSyncIds.syncId(
                "vehicle-status", Collections.singletonList(66), 5_000L);
        // MANIFEST = "lks-test-m@abc123def456" is the manifest syncId used by lksManifest().
        final String STATUS_NAME = "vehicle-status";

        // ── Part 1: SYNC heartbeat timing (R10) ──────────────────────────────
        // Car arrives already holding both syncId and MANIFEST, so the plan sends
        // once (noRecord → manifest change forces a full re-add) but then reaches
        // a stable state.  After that only the 60-s heartbeat should write SYNC.
        AtomicLong clk1 = new AtomicLong(0L);
        FakeLksDdb ddb1 = new FakeLksDdb();
        CampaignSyncProcessor.CampaignSyncSink sink1 =
                buildSink(true, new NoopCampaignDdb(), ddb1, new NoopIot(), clk1::get);
        Set<String> sv1 = get(sink1, "syncedVehicles");
        sv1.add(VIN);

        // t=0: first check-in; car holds syncId+MANIFEST → plan sends (noRecord),
        // SYNC written, unconfirmedSends=0 (held==kept after the send).
        clk1.set(0L);
        sink1.invoke(checkinWithDocs(VIN, syncId, MANIFEST), null);
        assertEquals("SYNC write at t=0 (first time)", 1L, ddb1.syncWriteCount());

        // t=15 s, t=30 s: stable (no change, within 60-s window) → no SYNC.
        clk1.set(15_000L);
        sink1.invoke(checkinWithDocs(VIN, syncId, MANIFEST), null);
        assertEquals("no SYNC write at t=15 s (within 60-s heartbeat window)",
                1L, ddb1.syncWriteCount());

        clk1.set(30_000L);
        sink1.invoke(checkinWithDocs(VIN, syncId, MANIFEST), null);
        assertEquals("no SYNC write at t=30 s (within 60-s heartbeat window)",
                1L, ddb1.syncWriteCount());

        // t=60 s: 60-s heartbeat → SYNC written.
        clk1.set(60_000L);
        sink1.invoke(checkinWithDocs(VIN, syncId, MANIFEST), null);
        assertEquals("SYNC write at t=60 s (60-s heartbeat)", 2L, ddb1.syncWriteCount());

        // ── Part 2: status heartbeat timing (R11, R12) ───────────────────────
        // Same steady-state setup: car holds syncId+MANIFEST → HEALTHY from the
        // first check-in.  Status must not be written again until the 5-min heartbeat.
        AtomicLong clk2 = new AtomicLong(0L);
        FakeLksDdb ddb2 = new FakeLksDdb();
        CampaignSyncProcessor.CampaignSyncSink sink2 =
                buildSink(true, new NoopCampaignDdb(), ddb2, new NoopIot(), clk2::get);
        Set<String> sv2 = get(sink2, "syncedVehicles");
        sv2.add(VIN);

        // t=0: HEALTHY, previous=null → changed=true → status written (count=1).
        clk2.set(0L);
        sink2.invoke(checkinWithDocs(VIN, syncId, MANIFEST), null);
        assertEquals("status write at t=0 (changed: null→HEALTHY)", 1L,
                ddb2.statusWriteCount(STATUS_NAME));

        // t=15 s: same HEALTHY, no change, 15 s < 300 s → no status write.
        clk2.set(15_000L);
        sink2.invoke(checkinWithDocs(VIN, syncId, MANIFEST), null);
        assertEquals("no status write at t=15 s (no change, not at 5-min heartbeat)", 1L,
                ddb2.statusWriteCount(STATUS_NAME));

        // t=60 s: SYNC heartbeat fires but status still not at 5-min → no status write.
        clk2.set(60_000L);
        sink2.invoke(checkinWithDocs(VIN, syncId, MANIFEST), null);
        assertEquals("no status write at t=60 s (no change, not at 5-min heartbeat)", 1L,
                ddb2.statusWriteCount(STATUS_NAME));

        // t=300 s: 300-0 = 300 s ≥ 300 s → 5-min heartbeat → status written (count=2).
        clk2.set(300_000L);
        sink2.invoke(checkinWithDocs(VIN, syncId, MANIFEST), null);
        assertEquals("status write at t=300 s (5-min heartbeat)", 2L,
                ddb2.statusWriteCount(STATUS_NAME));

        // ── Part 3: MISSING at the third check-in without the template ID (R13) ──
        // Three consecutive check-ins with no held docs.  The planner sends on each
        // (cooldown satisfied), so the check-in counter reaches 3 on the third call.
        AtomicLong clk3 = new AtomicLong(0L);
        FakeLksDdb ddb3 = new FakeLksDdb();
        CampaignSyncProcessor.CampaignSyncSink sink3 =
                buildSink(true, new NoopCampaignDdb(), ddb3, new NoopIot(), clk3::get);
        Set<String> sv3 = get(sink3, "syncedVehicles");
        sv3.add(VIN);

        clk3.set(0L);       sink3.invoke(checkinWithNoDocs(VIN), null); // counter=1 → PENDING
        clk3.set(300_100L); sink3.invoke(checkinWithNoDocs(VIN), null); // counter=2 → PENDING
        clk3.set(600_200L); sink3.invoke(checkinWithNoDocs(VIN), null); // counter=3 → MISSING

        String lastStatus = null;
        String wantSk = LksSyncStore.STATUS_SK_PREFIX + STATUS_NAME;
        for (UpdateItemRequest r : ddb3.updateCalls) {
            AttributeValue sk = r.key().get(LksSyncStore.STATE_SK);
            if (sk != null && wantSk.equals(sk.s())) {
                AttributeValue ss = r.expressionAttributeValues().get(":ss");
                if (ss != null) lastStatus = ss.s();
            }
        }
        assertEquals("status must be MISSING at the third check-in without the template ID",
                CheckinReconciler.Status.MISSING.name(), lastStatus);
    }

    // ═════════════════════════════════════════════════════════════════════════
    // R8 — disabled with injected recording store → zero store calls
    // Mutant caught: drop `lksEnabled &&` from guard → store.desiredFor() called → FAIL
    // ═════════════════════════════════════════════════════════════════════════

    @Test
    public void disabled_injectedStore_zeroLksCalls() throws Exception {
        RecordingIot iot = new RecordingIot();
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(false, new NoopCampaignDdb(), new FakeLksDdb(),
                          iot, System::currentTimeMillis);

        // Inject a recording store into the disabled sink via reflection.
        FakeLksDdb recordingDdb = new FakeLksDdb();
        LksSyncStore recordingStore =
                new LksSyncStore(recordingDdb, "test-templates", "test-vehicle-state");
        // The LKS maps are null when disabled. Initialise every lks* Map/Set field by type, so a field
        // added later can't be missed and the LKS block would run cleanly if the guard were removed
        // (review G3 part A cycle 3 W1: a missed map made R8 survive through a swallowed NPE).
        set(sink, "lksStore", recordingStore);
        initAllLksCollections(sink);

        Set<String> sv = get(sink, "syncedVehicles");
        sv.add(VIN);

        sink.invoke(checkinWithNoDocs(VIN), null);

        // The recording DDB must have received zero calls (no scan, query, getItem or updateItem).
        assertEquals("no DDB reads when LKS is disabled", 0, recordingDdb.readCalls);
        assertTrue("no DDB writes when LKS is disabled", recordingDdb.updateCalls.isEmpty());
        assertFalse("no config publish when LKS is disabled", iot.publishedConfigTopic());
        assertFalse("no LKS manifest publish when LKS is disabled", iot.publishedManifestTopic());
    }

    // ═════════════════════════════════════════════════════════════════════════
    // A-W3 — manifest published when check-in lacks manifest syncId; 15 s rate-limiter
    // Mutant caught: drop manifest-publish guard → manifest published at t=5 s → FAIL
    // ═════════════════════════════════════════════════════════════════════════

    @Test
    public void manifestPublishedWhenCheckinLacksSyncId_rateLimited() throws Exception {
        AtomicLong clockMs = new AtomicLong(0L);
        FakeLksDdb lksDdb  = new FakeLksDdb();
        RecordingIot iot    = new RecordingIot();

        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(true, new NoopCampaignDdb(), lksDdb, iot, clockMs::get);

        Set<String> sv = get(sink, "syncedVehicles");
        sv.add(VIN);

        // t=0: first check-in; car has no docs → manifest must be published.
        clockMs.set(0L);
        sink.invoke(checkinWithNoDocs(VIN), null);
        assertEquals("manifest published at t=0 (first check-in, no existing syncId)",
                1L, iot.manifestPublishCount());

        // t=5 s: within the 15-s cooldown → manifest NOT published again.
        clockMs.set(5_000L);
        sink.invoke(checkinWithNoDocs(VIN), null);
        assertEquals("manifest NOT published at t=5 s (within 15-s cooldown)",
                1L, iot.manifestPublishCount());

        // t=15 s: exactly at cooldown → manifest published again.
        clockMs.set(15_000L);
        sink.invoke(checkinWithNoDocs(VIN), null);
        assertEquals("manifest published at t=15 s (cooldown elapsed)",
                2L, iot.manifestPublishCount());

        // t=20 s: within the 15-s cooldown → manifest NOT published again.
        clockMs.set(20_000L);
        sink.invoke(checkinWithNoDocs(VIN), null);
        assertEquals("manifest NOT published at t=20 s (within 15-s cooldown)",
                2L, iot.manifestPublishCount());

        // t=30 s: check-in WITH the manifest syncId, OUTSIDE the 15-s cooldown window.
        // The docs guard must prevent the publish — not just the rate limiter.
        // Mutant P1 (drop !existingDocs.contains(mInfo.syncId)): at t=30 s the cooldown
        // is elapsed (30-15=15 s ≥ 15 s), so the rate limiter alone would not catch it.
        clockMs.set(30_000L);
        sink.invoke(checkinWithDocs(VIN, MANIFEST), null);
        assertEquals("manifest NOT published when check-in already holds the manifest syncId (P1)",
                2L, iot.manifestPublishCount());
    }

    // ═════════════════════════════════════════════════════════════════════════
    // A-W2 — final NOT_SENT written once for a departed template; reset on return
    // Mutant caught: skip NOT_SENT write → no TEMPLATE#vehicle-status NOT_SENT → FAIL
    // ═════════════════════════════════════════════════════════════════════════

    @Test
    public void notSentWrittenOnce_forDepartedTemplate() throws Exception {
        AtomicLong clockMs = new AtomicLong(0L);

        // Phase 1: sink with vehicle-status in the desired set.
        FakeLksDdb lksDdb = new FakeLksDdb();
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(true, new NoopCampaignDdb(), lksDdb, new NoopIot(), clockMs::get);
        Set<String> sv = get(sink, "syncedVehicles");
        sv.add(VIN);

        // First check-in: vehicle-status is kept and sent → goes into SYNC sent map.
        clockMs.set(0L);
        sink.invoke(checkinWithNoDocs(VIN), null);

        // Verify the template was sent (SYNC has a sent map entry).
        UpdateItemRequest syncUpd = lksDdb.getSyncUpdate();
        assertNotNull("SYNC must have been written", syncUpd);
        Map<String, AttributeValue> sentMap = extractMap(syncUpd, ":st");
        assertFalse("sent map must be non-empty after first send", sentMap.isEmpty());

        // Phase 2: replace lksDdb with an EmptyDesiredDdb (no built-ins) so
        // "vehicle-status" is no longer desired, while the in-memory SYNC record
        // still has it in its sent map.
        EmptyDesiredDdb emptyDdb = new EmptyDesiredDdb();
        LksSyncStore emptyStore = new LksSyncStore(emptyDdb, "test-templates", "test-vehicle-state");
        set(sink, "lksStore", emptyStore);

        // Second check-in: template absent from desired → NOT_SENT must be written.
        clockMs.set(70_000L); // past 60-s SYNC heartbeat so SYNC also writes
        sink.invoke(checkinWithNoDocs(VIN), null);
        long notSentCount = emptyDdb.updateCalls.stream()
                .map(r -> r.key().get(LksSyncStore.STATE_SK))
                .filter(sk -> sk != null
                        && sk.s().equals(LksSyncStore.STATUS_SK_PREFIX + "vehicle-status"))
                .count();
        assertTrue("NOT_SENT write must be recorded for the departed template", notSentCount >= 1);
        // Verify the status value is NOT_SENT.
        String notSentStatus = null;
        for (UpdateItemRequest r : emptyDdb.updateCalls) {
            AttributeValue sk = r.key().get(LksSyncStore.STATE_SK);
            if (sk != null && sk.s().equals(LksSyncStore.STATUS_SK_PREFIX + "vehicle-status")) {
                AttributeValue ss = r.expressionAttributeValues().get(":ss");
                if (ss != null) notSentStatus = ss.s();
            }
        }
        assertEquals("NOT_SENT status must be written",
                CheckinReconciler.Status.NOT_SENT.name(), notSentStatus);

        // Third check-in: NOT_SENT must NOT be written a second time (once-per guard).
        clockMs.set(140_000L);
        int callsBefore = emptyDdb.updateCalls.size();
        sink.invoke(checkinWithNoDocs(VIN), null);
        // Any TEMPLATE#vehicle-status updates added must still be 0 (the SYNC heartbeat
        // writes are for the SYNC sk, not TEMPLATE#, so this is specific to status).
        long statusCallsAfter = emptyDdb.updateCalls.stream()
                .skip(callsBefore)
                .map(r -> r.key().get(LksSyncStore.STATE_SK))
                .filter(sk -> sk != null
                        && sk.s().equals(LksSyncStore.STATUS_SK_PREFIX + "vehicle-status"))
                .count();
        assertEquals("NOT_SENT must NOT be written a second time (once-per guard)",
                0L, statusCallsAfter);
    }

    // ═════════════════════════════════════════════════════════════════════════
    // A-W5 — previous state and counter seeded from readStatus on first observation
    // Mutants caught:
    //   M-prev: skip lksPrevStateByKey.put → prevStateByName empty → MISSING on first check-in
    //   M-seed: seedCount=0 always → counter starts at 1, reaches MISSING at check-in 3
    //           (but here we assert MISSING at check-in 1 when seeded at 3 → FAIL)
    // ═════════════════════════════════════════════════════════════════════════

    @Test
    public void restartSeeding_prevStateAndCounterFromReadStatus() throws Exception {
        // Build a sync ID matching what vehicle-status with signal 66 / periodic 5000 would produce.
        String syncId = StateTemplateSyncIds.syncId(
                "vehicle-status", Collections.singletonList(66), 5_000L);

        // The DDB has a stored MISSING status for this template, with the same syncId.
        // AND the DDB has a stored SYNC record with a sent entry for this syncId.
        MissingStatusDdb ddb = new MissingStatusDdb(syncId) {
            // Override getItem to also return a SYNC record with the sent entry.
            @Override
            public GetItemResponse getItem(GetItemRequest r) {
                AttributeValue skAv = r.key().get(LksSyncStore.STATE_SK);
                if (skAv == null) return GetItemResponse.builder().item(Collections.emptyMap()).build();
                String sk = skAv.s();
                if (sk == null) return GetItemResponse.builder().item(Collections.emptyMap()).build();

                if (LksSyncStore.SYNC_SK.equals(sk)) {
                    // Return a SYNC record that has a sent entry for the vehicle-status syncId.
                    Map<String, AttributeValue> sentEntry = new LinkedHashMap<>();
                    sentEntry.put(LksSyncStore.SENT_TEMPLATE, AttributeValue.fromS("vehicle-status"));
                    sentEntry.put(LksSyncStore.SENT_SIGNAL_IDS, AttributeValue.fromL(
                            Collections.singletonList(AttributeValue.fromN("66"))));
                    sentEntry.put(LksSyncStore.SENT_MANIFEST, AttributeValue.fromS(MANIFEST));
                    sentEntry.put(LksSyncStore.SENT_AT, AttributeValue.fromN("100"));
                    Map<String, AttributeValue> sentMap = new LinkedHashMap<>();
                    sentMap.put(syncId, AttributeValue.fromM(sentEntry));

                    Map<String, AttributeValue> syncItem = new LinkedHashMap<>();
                    syncItem.put(LksSyncStore.F_LAST_VERSION,      AttributeValue.fromN("100"));
                    syncItem.put(LksSyncStore.F_LAST_SENT_AT,      AttributeValue.fromN("100"));
                    syncItem.put(LksSyncStore.F_LAST_SENT_MANIFEST, AttributeValue.fromS(MANIFEST));
                    syncItem.put(LksSyncStore.F_HELD_IDS,          AttributeValue.fromL(Collections.emptyList()));
                    syncItem.put(LksSyncStore.F_HELD_SINCE,        AttributeValue.fromN("0"));
                    syncItem.put(LksSyncStore.UNCONFIRMED_SENDS,   AttributeValue.fromN("2"));
                    syncItem.put(LksSyncStore.F_SENT,              AttributeValue.fromM(sentMap));
                    syncItem.put(LksSyncStore.F_LAST_CHECKIN_AT,   AttributeValue.fromN("100"));
                    return GetItemResponse.builder().item(syncItem).build();
                }
                // Status item for vehicle-status.
                return super.getItem(r);
            }
        };

        AtomicLong clockMs = new AtomicLong(1_000L);
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(true, new NoopCampaignDdb(), ddb, new NoopIot(), clockMs::get);
        Set<String> sv = get(sink, "syncedVehicles");
        sv.add(VIN);

        // Single check-in after the "restart" (first observation of VIN:vehicle-status).
        // With seeding at counter=3 and no held doc, derive() must produce MISSING.
        sink.invoke(checkinWithNoDocs(VIN), null);

        // The first (and only) status update for vehicle-status must be MISSING.
        String status = null;
        String wantSk = LksSyncStore.STATUS_SK_PREFIX + "vehicle-status";
        for (UpdateItemRequest r : ddb.updateCalls) {
            AttributeValue sk = r.key().get(LksSyncStore.STATE_SK);
            if (sk != null && wantSk.equals(sk.s())) {
                AttributeValue ss = r.expressionAttributeValues().get(":ss");
                if (ss != null) status = ss.s();
            }
        }
        assertEquals("status must be MISSING on first post-restart check-in when counter seeded at 3",
                CheckinReconciler.Status.MISSING.name(), status);
    }

    // ═════════════════════════════════════════════════════════════════════════
    // A-W4 — leave → return → leave produces a SECOND NOT_SENT (P8)
    // Mutant P8 (drop lksNotSentWrittenByKey.remove): guard not cleared on return →
    //   second check-in after second leave writes no NOT_SENT → notSentCount stays 1 → FAIL
    // ═════════════════════════════════════════════════════════════════════════

    @Test
    public void notSentWrittenTwice_leaveReturnLeave() throws Exception {
        AtomicLong clockMs = new AtomicLong(0L);

        // Phase 1: template in desired set → first check-in → sent, in SYNC sent map.
        FakeLksDdb lksDdb1 = new FakeLksDdb();
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(true, new NoopCampaignDdb(), lksDdb1, new NoopIot(), clockMs::get);
        Set<String> sv = get(sink, "syncedVehicles");
        sv.add(VIN);
        clockMs.set(0L);
        sink.invoke(checkinWithNoDocs(VIN), null);
        // Confirm template is now in SYNC sent map (in-memory).
        UpdateItemRequest syncUpd = lksDdb1.getSyncUpdate();
        assertNotNull("SYNC must have been written", syncUpd);
        Map<String, AttributeValue> sentMap = syncUpd.expressionAttributeValues().get(":st").m();
        assertFalse("sent map must be non-empty after first send", sentMap.isEmpty());

        // Phase 2: template out of desired set → NOT_SENT written (count = 1).
        EmptyDesiredDdb empty1 = new EmptyDesiredDdb();
        LksSyncStore emptyStore1 = new LksSyncStore(empty1, "test-templates", "test-vehicle-state");
        set(sink, "lksStore", emptyStore1);
        clockMs.set(70_000L);
        sink.invoke(checkinWithNoDocs(VIN), null);
        long notSentCount1 = empty1.updateCalls.stream()
                .map(r -> r.key().get(LksSyncStore.STATE_SK))
                .filter(sk -> sk != null
                        && sk.s().equals(LksSyncStore.STATUS_SK_PREFIX + "vehicle-status"))
                .count();
        assertEquals("first NOT_SENT must be written after first departure", 1L, notSentCount1);

        // Phase 3: template returns to desired set → guard must be cleared.
        FakeLksDdb lksDdb3 = new FakeLksDdb();
        LksSyncStore store3 = new LksSyncStore(lksDdb3, "test-templates", "test-vehicle-state");
        set(sink, "lksStore", store3);
        clockMs.set(140_000L);
        sink.invoke(checkinWithNoDocs(VIN), null);
        // Template is desired again → its entry in plan.next.sent triggers guard clear.

        // Phase 4: template leaves again → second NOT_SENT must be written.
        EmptyDesiredDdb empty2 = new EmptyDesiredDdb();
        LksSyncStore emptyStore2 = new LksSyncStore(empty2, "test-templates", "test-vehicle-state");
        set(sink, "lksStore", emptyStore2);
        clockMs.set(210_000L);
        sink.invoke(checkinWithNoDocs(VIN), null);
        long notSentCount2 = empty2.updateCalls.stream()
                .map(r -> r.key().get(LksSyncStore.STATE_SK))
                .filter(sk -> sk != null
                        && sk.s().equals(LksSyncStore.STATUS_SK_PREFIX + "vehicle-status"))
                .count();
        assertEquals(
                "second NOT_SENT must be written after return + second departure (P8: guard not cleared)",
                1L, notSentCount2);
    }

    // ═════════════════════════════════════════════════════════════════════════
    // A-W1 / A-W2 processor wiring: undecodable built-in → NOT_SENT, no config publish
    // Mutant P0 (call 5-arg plan with null decodableSignalIds): template is sent →
    //   config published → assertFalse(publishedConfigTopic()) fails → FAIL
    // Mutant P15 (pass null for keptPeriodMs.get(name)): strategy is onChange not periodic →
    //   strat map has no "periodic" key → FAIL
    // ═════════════════════════════════════════════════════════════════════════

    /**
     * DDB fake with a built-in template whose signal (999) is NOT in the manifest (which
     * has signal 66).  With the 6-arg plan overload the template is added to notSent;
     * with P0 (5-arg / null signalIds) it would be sent and config published.
     */
    static class UndecodableBuiltInDdb extends FakeLksDdb {
        @Override
        public ScanResponse scan(ScanRequest r) {
            Map<String, AttributeValue> def = new LinkedHashMap<>();
            def.put("pk",        AttributeValue.fromS("TEMPLATE#vehicle-undecodable"));
            def.put("sk",        AttributeValue.fromS("DEF"));
            def.put("name",      AttributeValue.fromS("vehicle-undecodable"));
            def.put("signalIds", AttributeValue.fromL(
                    Collections.singletonList(AttributeValue.fromN("999")))); // not in manifest
            def.put("builtIn",    AttributeValue.fromBool(true));
            def.put("autoDeploy", AttributeValue.fromBool(true));
            def.put("defaultStrategy", AttributeValue.fromM(Map.of(
                    "periodic", AttributeValue.fromM(Map.of(
                            "periodMs", AttributeValue.fromN("5000"))))));
            return ScanResponse.builder().items(Collections.singletonList(def)).build();
        }
    }

    @Test
    public void undecodableBuiltIn_notSentNoConfigPublish() throws Exception {
        // Template signal 999 is not in the manifest (which only has signal 66).
        // Expected: plan.notSent has the template → no config publish.
        // P0: would call plan without decodableSignalIds → template sent → config published.
        UndecodableBuiltInDdb lksDdb = new UndecodableBuiltInDdb();
        RecordingIot iot = new RecordingIot();
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(true, new NoopCampaignDdb(), lksDdb, iot,
                          System::currentTimeMillis);
        Set<String> sv = get(sink, "syncedVehicles");
        sv.add(VIN);

        sink.invoke(checkinWithNoDocs(VIN), null);

        assertFalse("no config publish when all signals are undecodable (P0)",
                iot.publishedConfigTopic());

        // The TEMPLATE# status update must have NOT_SENT.
        String status = null;
        String wantSk = LksSyncStore.STATUS_SK_PREFIX + "vehicle-undecodable";
        for (UpdateItemRequest r : lksDdb.updateCalls) {
            AttributeValue sk = r.key().get(LksSyncStore.STATE_SK);
            if (sk != null && wantSk.equals(sk.s())) {
                AttributeValue ss = r.expressionAttributeValues().get(":ss");
                if (ss != null) status = ss.s();
            }
        }
        assertEquals("TEMPLATE# status must be NOT_SENT for undecodable template (P0)",
                CheckinReconciler.Status.NOT_SENT.name(), status);
    }

    @Test
    public void healthyWrite_strategyIsPeriodicFiveSeconds() throws Exception {
        // Template vehicle-status has signal 66 (in manifest) and periodic 5000 ms.
        // After a check-in where the car holds the syncId → HEALTHY.
        // The status UpdateItemRequest must have :strat = {"periodic": {"periodMs": 5000}}.
        // P15 (pass null for keptPeriodMs.get(name)): strategy is REMOVEd → item has no
        //   strategy or onChange → assertion on periodMs fails → FAIL.
        String syncId = StateTemplateSyncIds.syncId(
                "vehicle-status", Collections.singletonList(66), 5_000L);

        FakeLksDdb lksDdb = new FakeLksDdb();
        RecordingIot iot   = new RecordingIot();
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(true, new NoopCampaignDdb(), lksDdb, iot,
                          System::currentTimeMillis);
        Set<String> sv = get(sink, "syncedVehicles");
        sv.add(VIN);

        // Car holds syncId + MANIFEST → HEALTHY.
        sink.invoke(checkinWithDocs(VIN, syncId, MANIFEST), null);

        // Find the TEMPLATE#vehicle-status UpdateItemRequest.
        UpdateItemRequest statusUpd = lksDdb.getStatusUpdate("vehicle-status");
        assertNotNull("TEMPLATE#vehicle-status UpdateItemRequest must be recorded", statusUpd);

        AttributeValue stratAv = statusUpd.expressionAttributeValues().get(":strat");
        assertNotNull("strategy must be set for HEALTHY periodic template (P15)", stratAv);
        Map<String, AttributeValue> strat = stratAv.m();
        assertNotNull("strategy map must exist", strat);
        AttributeValue periodicAv = strat.get("periodic");
        assertNotNull("strategy must have 'periodic' key (not onChange)", periodicAv);
        AttributeValue pmAv = periodicAv.m().get("periodMs");
        assertNotNull("periodic must have 'periodMs'", pmAv);
        assertEquals("periodMs must be 5000 (P15)", "5000", pmAv.n());
    }

    // ═════════════════════════════════════════════════════════════════════════
    // A-W1 restart-seeding tests (P10, P11/P14, P16)
    // ═════════════════════════════════════════════════════════════════════════

    /**
     * DDB fake: stored HEALTHY with carSyncSince and syncId for "vehicle-status".
     * Returns a SYNC item so plan has the template in its sent map.
     */
    static class HealthyStoredDdb extends FakeLksDdb {
        private final String syncId;
        private final long carSyncSince;

        HealthyStoredDdb(String syncId, long carSyncSince) {
            this.syncId = syncId;
            this.carSyncSince = carSyncSince;
        }

        @Override
        public GetItemResponse getItem(GetItemRequest r) {
            AttributeValue skAv = r.key().get(LksSyncStore.STATE_SK);
            if (skAv == null) return GetItemResponse.builder().item(Collections.emptyMap()).build();
            String sk = skAv.s();
            if (sk == null) return GetItemResponse.builder().item(Collections.emptyMap()).build();

            if (LksSyncStore.SYNC_SK.equals(sk)) {
                // Return a SYNC record with the sent entry so plan.kept has the template.
                Map<String, AttributeValue> sentEntry = new LinkedHashMap<>();
                sentEntry.put(LksSyncStore.SENT_TEMPLATE, AttributeValue.fromS("vehicle-status"));
                sentEntry.put(LksSyncStore.SENT_SIGNAL_IDS, AttributeValue.fromL(
                        Collections.singletonList(AttributeValue.fromN("66"))));
                sentEntry.put(LksSyncStore.SENT_MANIFEST, AttributeValue.fromS(MANIFEST));
                sentEntry.put(LksSyncStore.SENT_AT, AttributeValue.fromN("100"));
                Map<String, AttributeValue> sentMap = new LinkedHashMap<>();
                sentMap.put(syncId, AttributeValue.fromM(sentEntry));

                Map<String, AttributeValue> syncItem = new LinkedHashMap<>();
                syncItem.put(LksSyncStore.F_LAST_VERSION,       AttributeValue.fromN("100"));
                syncItem.put(LksSyncStore.F_LAST_SENT_AT,       AttributeValue.fromN("100"));
                syncItem.put(LksSyncStore.F_LAST_SENT_MANIFEST, AttributeValue.fromS(MANIFEST));
                syncItem.put(LksSyncStore.F_HELD_IDS,           AttributeValue.fromL(
                        Collections.singletonList(AttributeValue.fromS(syncId))));
                syncItem.put(LksSyncStore.F_HELD_SINCE,         AttributeValue.fromN("100"));
                syncItem.put(LksSyncStore.UNCONFIRMED_SENDS,    AttributeValue.fromN("0"));
                syncItem.put(LksSyncStore.F_SENT,               AttributeValue.fromM(sentMap));
                syncItem.put(LksSyncStore.F_LAST_CHECKIN_AT,    AttributeValue.fromN("100"));
                return GetItemResponse.builder().item(syncItem).build();
            }
            if (sk.equals(LksSyncStore.STATUS_SK_PREFIX + "vehicle-status")) {
                Map<String, AttributeValue> item = new LinkedHashMap<>();
                item.put(LksSyncStore.F_SYNC_STATUS,  AttributeValue.fromS("HEALTHY"));
                item.put(LksSyncStore.F_SYNC_ID,      AttributeValue.fromS(syncId));
                item.put(LksSyncStore.F_CAR_SYNC_ID,  AttributeValue.fromS(syncId));
                item.put(LksSyncStore.F_CAR_SYNC_SINCE,
                        AttributeValue.fromN(Long.toString(carSyncSince)));
                return GetItemResponse.builder().item(item).build();
            }
            return GetItemResponse.builder().item(Collections.emptyMap()).build();
        }
    }

    /**
     * P11/P14: stored HEALTHY with carSyncSince=1234; car holds the syncId.
     * Correct code: previous=HEALTHY(css=1234) seeded → carSyncSince preserved.
     * P11 (drop prevStateByKey.put): previous=null → carSyncSince=clock time ≠ 1234 → FAIL.
     * P14 (seed only MISSING rows): same effect for HEALTHY rows.
     */
    @Test
    public void restartSeeding_storedHealthy_keepsCss() throws Exception {
        String syncId = StateTemplateSyncIds.syncId(
                "vehicle-status", Collections.singletonList(66), 5_000L);
        final long STORED_CSS = 1_234_567_890L;

        HealthyStoredDdb ddb = new HealthyStoredDdb(syncId, STORED_CSS);
        AtomicLong clockMs = new AtomicLong(2_000_000L);  // distinct from STORED_CSS
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(true, new NoopCampaignDdb(), ddb, new NoopIot(), clockMs::get);
        Set<String> sv = get(sink, "syncedVehicles");
        sv.add(VIN);

        // Car holds syncId + MANIFEST → HEALTHY on first observation.
        sink.invoke(checkinWithDocs(VIN, syncId, MANIFEST), null);

        // Find the TEMPLATE#vehicle-status status write.
        UpdateItemRequest statusUpd = ddb.getStatusUpdate("vehicle-status");
        assertNotNull("TEMPLATE#vehicle-status must be written", statusUpd);

        // :css must be STORED_CSS, not clock time (P11/P14: carSyncSince reset).
        long css = Long.parseLong(
                statusUpd.expressionAttributeValues().get(":css").n());
        assertEquals("carSyncSince must be preserved from stored HEALTHY state (P11/P14)",
                STORED_CSS, css);
    }

    /**
     * P10: stored MISSING with a DIFFERENT syncId → counter must NOT be seeded at 3.
     * First check-in with no docs must produce PENDING (counter=1), not MISSING (counter=4).
     */
    @Test
    public void restartSeeding_storedMissingDifferentSyncId_firstCheckinPending() throws Exception {
        String syncId = StateTemplateSyncIds.syncId(
                "vehicle-status", Collections.singletonList(66), 5_000L);
        // Store a MISSING status under a DIFFERENT syncId.
        MissingStatusDdb ddb = new MissingStatusDdb("lks:different-id@old");

        AtomicLong clockMs = new AtomicLong(0L);
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(true, new NoopCampaignDdb(), ddb, new NoopIot(), clockMs::get);
        Set<String> sv = get(sink, "syncedVehicles");
        sv.add(VIN);

        // First check-in with no docs.
        sink.invoke(checkinWithNoDocs(VIN), null);

        // With P10 (seed 3 regardless of syncId): counter=4 → MISSING.
        // Correct code: syncId mismatch → counter=0+1=1 → PENDING.
        String status = null;
        String wantSk = LksSyncStore.STATUS_SK_PREFIX + "vehicle-status";
        for (UpdateItemRequest r : ddb.updateCalls) {
            AttributeValue sk = r.key().get(LksSyncStore.STATE_SK);
            if (sk != null && wantSk.equals(sk.s())) {
                AttributeValue ss = r.expressionAttributeValues().get(":ss");
                if (ss != null) status = ss.s();
            }
        }
        assertEquals("first check-in with mismatched stored syncId must be PENDING, not MISSING (P10)",
                CheckinReconciler.Status.PENDING.name(), status);
    }

    /**
     * P16: stored HEALTHY, counter must NOT be seeded at 3.
     * First check-in with no docs must produce PENDING (counter=1), not MISSING (counter=4).
     */
    @Test
    public void restartSeeding_storedHealthy_firstCheckinPending() throws Exception {
        String syncId = StateTemplateSyncIds.syncId(
                "vehicle-status", Collections.singletonList(66), 5_000L);
        HealthyStoredDdb ddb = new HealthyStoredDdb(syncId, 1_234L);

        AtomicLong clockMs = new AtomicLong(0L);
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(true, new NoopCampaignDdb(), ddb, new NoopIot(), clockMs::get);
        Set<String> sv = get(sink, "syncedVehicles");
        sv.add(VIN);

        // First check-in with no docs.
        sink.invoke(checkinWithNoDocs(VIN), null);

        // With P16 (seed 3 for any status): counter=4 → MISSING.
        // Correct: stored HEALTHY, no seed → counter=0+1=1 → PENDING.
        String status = null;
        String wantSk = LksSyncStore.STATUS_SK_PREFIX + "vehicle-status";
        for (UpdateItemRequest r : ddb.updateCalls) {
            AttributeValue sk = r.key().get(LksSyncStore.STATE_SK);
            if (sk != null && wantSk.equals(sk.s())) {
                AttributeValue ss = r.expressionAttributeValues().get(":ss");
                if (ss != null) status = ss.s();
            }
        }
        assertEquals("first check-in with stored HEALTHY but no held docs must be PENDING (P16)",
                CheckinReconciler.Status.PENDING.name(), status);
    }

    // ═════════════════════════════════════════════════════════════════════════
    // A-S1 — departed write updates in-memory previous state and timestamp
    // Mutant A-S1 (drop lksPrevStateByKey.put + lksLastStatusWriteAt.put after NOT_SENT
    //   departure write): on quick return, derive() sees stale HEALTHY → unchanged →
    //   shouldWriteStatus=false → no HEALTHY write → test fails
    // ═════════════════════════════════════════════════════════════════════════

    @Test
    public void departedThenReturned_healthyWrittenOnReturn() throws Exception {
        AtomicLong clockMs = new AtomicLong(0L);
        String syncId = StateTemplateSyncIds.syncId(
                "vehicle-status", Collections.singletonList(66), 5_000L);

        // Phase 1: template in desired set, first check-in → HEALTHY written.
        FakeLksDdb lksDdb1 = new FakeLksDdb();
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(true, new NoopCampaignDdb(), lksDdb1, new NoopIot(), clockMs::get);
        Set<String> sv = get(sink, "syncedVehicles");
        sv.add(VIN);
        clockMs.set(0L);
        sink.invoke(checkinWithDocs(VIN, syncId, MANIFEST), null);

        // Phase 2: template out of desired set at t=10s → NOT_SENT written.
        // A-S1 fix also updates lksPrevStateByKey → NOT_SENT, lksLastStatusWriteAt → 10s.
        EmptyDesiredDdb empty1 = new EmptyDesiredDdb();
        LksSyncStore emptyStore1 = new LksSyncStore(empty1, "test-templates", "test-vehicle-state");
        set(sink, "lksStore", emptyStore1);
        clockMs.set(10_000L);
        sink.invoke(checkinWithNoDocs(VIN), null);

        // Phase 3: template returns at t=11s (within 5-min heartbeat window from last write).
        // Car holds syncId → derive(previous=NOT_SENT → HEALTHY) → changed=true → HEALTHY written.
        // With A-S1 mutant (drop update): previous=stale HEALTHY → unchanged → shouldWriteStatus=false
        //   → no write in phase 3 → assertion fails → mutant caught.
        FakeLksDdb lksDdb3 = new FakeLksDdb();
        LksSyncStore store3 = new LksSyncStore(lksDdb3, "test-templates", "test-vehicle-state");
        set(sink, "lksStore", store3);
        clockMs.set(11_000L);
        sink.invoke(checkinWithDocs(VIN, syncId, MANIFEST), null);

        // Assert: TEMPLATE#vehicle-status has at least one write with HEALTHY status.
        boolean healthyWritten = false;
        String wantSk = LksSyncStore.STATUS_SK_PREFIX + "vehicle-status";
        for (UpdateItemRequest r : lksDdb3.updateCalls) {
            AttributeValue sk = r.key().get(LksSyncStore.STATE_SK);
            if (sk != null && wantSk.equals(sk.s())) {
                AttributeValue ss = r.expressionAttributeValues().get(":ss");
                if (ss != null && CheckinReconciler.Status.HEALTHY.name().equals(ss.s())) {
                    healthyWritten = true;
                }
            }
        }
        assertTrue(
                "HEALTHY must be written on return after departure (A-S1: in-memory state updated to NOT_SENT)",
                healthyWritten);
    }

    // ═════════════════════════════════════════════════════════════════════════
    // A-S2 — no duplicate manifest when campaign path published it in same invoke
    // ═════════════════════════════════════════════════════════════════════════

    @Test
    public void campaignPathPublished_lksBlockSkipsManifest() throws Exception {
        // Build a sink where needsSync=true and there IS a campaign for the VIN,
        // so the campaign path publishes the manifest.
        // The LKS block also wants to publish (kept templates, no manifest in check-in),
        // but must not because campaignPathPublishedManifest=true.
        AtomicLong clockMs = new AtomicLong(0L);
        FakeLksDdb lksDdb = new FakeLksDdb();
        RecordingIot iot   = new RecordingIot();

        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(true, new NoopCampaignDdb(), lksDdb, iot, clockMs::get);

        // Don't add VIN to syncedVehicles so needsSync=true (campaign path runs).
        // Add a matching campaign to the cache so campaigns.isEmpty()=false.
        // The campaign needs targetArn matching VIN, but it only needs to pass
        // the getCachedCampaignsForVehicle() filter — it may fail planForCar validation.
        Map<String, AttributeValue> campaign = new HashMap<>();
        campaign.put("targetArn",   AttributeValue.fromS("vehicle:" + VIN));
        campaign.put("status",      AttributeValue.fromS("RUNNING"));
        campaign.put("campaignId",  AttributeValue.fromS("lks-s2-campaign"));
        campaign.put("campaignName", AttributeValue.fromS("lks-s2-campaign"));
        set(sink, "allCampaignsCache",  new java.util.ArrayList<>(
                Collections.singletonList(campaign)));
        // Use a far-future campaignsCacheTime so the 60-s refresh does NOT fire during invoke,
        // which would call refreshCampaignsCache() on the NoopCampaignDdb (empty result) and
        // wipe our seeded campaign before getCachedCampaignsForVehicle() returns it.
        set(sink, "campaignsCacheTime", System.currentTimeMillis() + 300_000L);

        // First check-in: car has no docs → LKS block wants manifest, campaign path also publishes.
        // With A-S2 guard: manifest published exactly once (by campaign path only).
        // With A-S2 mutant (drop guard): manifest published twice.
        sink.invoke(checkinWithNoDocs(VIN), null);

        // Count total decoder_manifests publishes.
        long manifestCount = iot.manifestPublishCount();
        // Campaign path always publishes the manifest when needsSync and campaigns not empty.
        // LKS block must NOT add a second publish (A-S2).
        assertEquals(
                "decoder manifest must be published exactly once (campaign path only, A-S2)",
                1L, manifestCount);
    }

    // ═════════════════════════════════════════════════════════════════════════
    // A-S3 — manifest back-off: once per 5 min after 3 unconfirmed publishes
    // Mutant A-S3 (always use 15-s cooldown): at t=46 s the cooldown is elapsed →
    //   manifest published for a 4th time → count=4, not 3 → FAIL
    // ═════════════════════════════════════════════════════════════════════════

    @Test
    public void manifestPublish_backsOffAfterThreeTries() throws Exception {
        AtomicLong clockMs = new AtomicLong(0L);
        FakeLksDdb lksDdb  = new FakeLksDdb();
        RecordingIot iot    = new RecordingIot();

        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(true, new NoopCampaignDdb(), lksDdb, iot, clockMs::get);
        Set<String> sv = get(sink, "syncedVehicles");
        sv.add(VIN);

        // t=0: first check-in; car has no docs → manifest published (count=1).
        clockMs.set(0L);
        sink.invoke(checkinWithNoDocs(VIN), null);
        assertEquals("manifest published at t=0 (try 1)", 1L, iot.manifestPublishCount());

        // t=15 s: cooldown elapsed (15s ≥ 15s) → published (count=2).
        clockMs.set(15_000L);
        sink.invoke(checkinWithNoDocs(VIN), null);
        assertEquals("manifest published at t=15 s (try 2)", 2L, iot.manifestPublishCount());

        // t=30 s: cooldown elapsed → published (count=3).
        clockMs.set(30_000L);
        sink.invoke(checkinWithNoDocs(VIN), null);
        assertEquals("manifest published at t=30 s (try 3)", 3L, iot.manifestPublishCount());

        // t=46 s: 16 s since last publish — past the 15-s cooldown, but now count=3 ≥ 3
        // so the cooldown switches to 5 min; 16 s < 300 s → NOT published.
        clockMs.set(46_000L);
        sink.invoke(checkinWithNoDocs(VIN), null);
        assertEquals(
                "manifest NOT published at t=46 s (back-off: 5-min cooldown active, A-S3)",
                3L, iot.manifestPublishCount());
    }

    // ═════════════════════════════════════════════════════════════════════════
    // FG17.1 MUST 2 — per-car non-baseline manifest: LKS uses its syncId, bytes, signals
    // Mutant fg17_1_lks_back_to_getManifestInfo: manifestForLks uses getManifestInfo() (legacy,
    //   signal 66) instead of resolver (custom, signal 201) → template (signal 201) undecodable
    //   → no config publish → assertTrue(publishedConfigTopic()) fails.
    //   Also: manifest bytes are legacy bytes ≠ customBytes → assertArrayEquals fails.
    // ═════════════════════════════════════════════════════════════════════════

    @Test
    public void perCarManifest_nonBaseline_lksPlanUsesItsSyncIdAndBytes() throws Exception {
        // Build custom manifest bytes: syncId "meridian-azimuth-v1@abc123def456", signal 201.
        final String CUSTOM_SYNC_ID = "meridian-azimuth-v1@abc123def456";
        DecoderManifest.Builder customDm = DecoderManifest.newBuilder().setSyncId(CUSTOM_SYNC_ID);
        customDm.addCanSignals(CANSignal.newBuilder().setSignalId(201).build());
        final byte[] customBytes = customDm.build().toByteArray();

        // FakeLksDdb variant: returns a template whose signal (201) is in the custom manifest.
        FakeLksDdb signal201Ddb = new FakeLksDdb() {
            @Override
            public ScanResponse scan(ScanRequest r) {
                Map<String, AttributeValue> def = new LinkedHashMap<>();
                def.put("pk",        AttributeValue.fromS("TEMPLATE#vehicle-custom"));
                def.put("sk",        AttributeValue.fromS("DEF"));
                def.put("name",      AttributeValue.fromS("vehicle-custom"));
                def.put("signalIds", AttributeValue.fromL(
                        Collections.singletonList(AttributeValue.fromN("201"))));
                def.put("builtIn",    AttributeValue.fromBool(true));
                def.put("autoDeploy", AttributeValue.fromBool(true));
                def.put("defaultStrategy", AttributeValue.fromM(Map.of(
                        "periodic", AttributeValue.fromM(Map.of(
                                "periodMs", AttributeValue.fromN("5000"))))));
                return ScanResponse.builder().items(Collections.singletonList(def)).build();
            }
        };

        RecordingIot iot = new RecordingIot();
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(true, new NoopCampaignDdb(), signal201Ddb, iot,
                          System::currentTimeMillis);

        // Build a PerCarManifestResolver.Store that returns the custom manifest.
        PerCarManifestResolver resolver = new PerCarManifestResolver(
                new PerCarManifestResolver.Store() {
                    @Override
                    public Map<String, AttributeValue> vehicle(String vin) {
                        return Map.of("modelManifestName",
                                AttributeValue.fromS("meridian-azimuth-v1"));
                    }
                    @Override
                    public List<Map<String, AttributeValue>> modelRows() {
                        Map<String, AttributeValue> row = new LinkedHashMap<>();
                        row.put("modelManifestName",    AttributeValue.fromS("meridian-azimuth-v1"));
                        row.put("decoderManifestRef",   AttributeValue.fromS("meridian-azimuth-v1"));
                        row.put("status",               AttributeValue.fromS("ACTIVE"));
                        row.put("modelManifestVersion", AttributeValue.fromS("1"));
                        return Collections.singletonList(row);
                    }
                    @Override
                    public Map<String, AttributeValue> pointer(String baseName) {
                        if ("meridian-azimuth-v1".equals(baseName)) {
                            return Map.of(
                                    "syncId", AttributeValue.fromS(CUSTOM_SYNC_ID),
                                    "s3Key",  AttributeValue.fromS("fwe-config/ma-v1.bin"));
                        }
                        return Collections.emptyMap();
                    }
                    @Override
                    public byte[] object(String s3Key) {
                        if ("fwe-config/ma-v1.bin".equals(s3Key)) return customBytes;
                        return null;
                    }
                },
                "cms-fleet-v3",
                System::currentTimeMillis);

        set(sink, "perCarManifestResolver", resolver);

        // VIN not in syncedVehicles → campaign path runs first.
        // Campaigns for VIN = empty → publishes empty collection_schemes, adds VIN to syncedVehicles.
        // LKS block then runs with manifestForLks(VIN) → resolver → custom manifest.
        sink.invoke(checkinWithNoDocs(VIN), null);

        // LKS manifest publish must use custom bytes (not the legacy manifest's bytes).
        byte[] manifestPayload = null;
        for (int i = 0; i < iot.publishedTopics.size(); i++) {
            if (iot.publishedTopics.get(i).endsWith("/decoder_manifests")) {
                manifestPayload = iot.publishedPayloads.get(i);
            }
        }
        assertNotNull(
                "LKS must publish to /decoder_manifests (mutant: manifestForLks → getManifestInfo)",
                manifestPayload);
        assertArrayEquals(
                "LKS manifest bytes must be the custom manifest, not the legacy binary (mutant: getManifestInfo)",
                customBytes, manifestPayload);

        // LKS config must be published (template signal 201 is in custom manifest, not legacy signal 66).
        assertTrue(
                "LKS config must be published (mutant: legacy manifest signal 66 ≠ template signal 201 → undecodable → no config)",
                iot.publishedConfigTopic());

        // Config payload decoderManifestSyncId must reference the custom manifest.
        byte[] configPayload = iot.getConfigPayload();
        assertNotNull("config payload must be present", configPayload);
        StateTemplatesProto.StateTemplates msg =
                StateTemplatesProto.StateTemplates.parseFrom(configPayload);
        assertEquals("StateTemplates.decoderManifestSyncId must equal the custom manifest's syncId",
                CUSTOM_SYNC_ID, msg.getDecoderManifestSyncId());
    }

    // ═════════════════════════════════════════════════════════════════════════
    // FG17.1 MUST 3 — SKIP resolution: no LKS config or manifest publish
    // Mutant fg17_1_skip_fallback: SKIP ignored, falls back to getManifestInfo() →
    //   manifest and config published → assertFalse(publishedManifestTopic()) fails.
    // ═════════════════════════════════════════════════════════════════════════

    @Test
    public void perCarManifest_skipResolution_lksSkipsCheckin() throws Exception {
        RecordingIot iot = new RecordingIot();
        // FakeLksDdb: template with signal 66 (matches legacy lksManifest signal 66).
        FakeLksDdb lksDdb = new FakeLksDdb();
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(true, new NoopCampaignDdb(), lksDdb, iot, System::currentTimeMillis);

        // Store that returns null from object() → PerCarManifestResolver resolves to SKIP.
        PerCarManifestResolver skipResolver = new PerCarManifestResolver(
                new PerCarManifestResolver.Store() {
                    @Override
                    public Map<String, AttributeValue> vehicle(String vin) {
                        return Map.of("modelManifestName",
                                AttributeValue.fromS("meridian-azimuth-v1"));
                    }
                    @Override
                    public List<Map<String, AttributeValue>> modelRows() {
                        Map<String, AttributeValue> row = new LinkedHashMap<>();
                        row.put("modelManifestName",    AttributeValue.fromS("meridian-azimuth-v1"));
                        row.put("decoderManifestRef",   AttributeValue.fromS("meridian-azimuth-v1"));
                        row.put("status",               AttributeValue.fromS("ACTIVE"));
                        row.put("modelManifestVersion", AttributeValue.fromS("1"));
                        return Collections.singletonList(row);
                    }
                    @Override
                    public Map<String, AttributeValue> pointer(String baseName) {
                        if ("meridian-azimuth-v1".equals(baseName)) {
                            return Map.of(
                                    "syncId", AttributeValue.fromS("meridian-azimuth-v1@abc123def456"),
                                    "s3Key",  AttributeValue.fromS("fwe-config/ma-v1.bin"));
                        }
                        return Collections.emptyMap();
                    }
                    @Override
                    public byte[] object(String s3Key) {
                        return null;  // → "object missing" → SKIP
                    }
                },
                "cms-fleet-v3",
                System::currentTimeMillis);

        set(sink, "perCarManifestResolver", skipResolver);

        // VIN already in syncedVehicles so campaign path is skipped; only LKS block runs.
        Set<String> sv = get(sink, "syncedVehicles");
        sv.add(VIN);

        sink.invoke(checkinWithNoDocs(VIN), null);

        assertFalse(
                "LKS must NOT publish /decoder_manifests for a SKIP resolution (mutant: falls back to legacy)",
                iot.publishedManifestTopic());
        assertFalse(
                "LKS must NOT publish /last_known_states/config for a SKIP resolution (mutant: falls back to legacy)",
                iot.publishedConfigTopic());
    }

    // ═════════════════════════════════════════════════════════════════════════
    // FG17.1 MUST 4 — campaign path published manifest: LKS does not publish again
    // Mutant fg17_1_no_campaignPathPublishedManifest: the assignment
    //   campaignPathPublishedManifest = true is removed → LKS also publishes the manifest
    //   → manifestPublishCount() == 2 → assertEquals(1) fails.
    // ═════════════════════════════════════════════════════════════════════════

    @Test
    public void campaignPathPublishedManifest_lksDoesNotPublishAgain() throws Exception {
        RecordingIot iot = new RecordingIot();
        FakeLksDdb lksDdb = new FakeLksDdb();  // template: vehicle-status, signal 66

        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(true, new NoopCampaignDdb(), lksDdb, iot, System::currentTimeMillis);

        // Add a campaign for VIN so the campaign path takes the non-empty branch.
        // No decoderManifestId → D5 rule 2 does not trigger.
        // Signal 66 is in lksManifest (signal 66) → passes content validation.
        Map<String, AttributeValue> campaign = new LinkedHashMap<>();
        campaign.put("campaignId",    AttributeValue.fromS("fg171-cmp-must4"));
        campaign.put("campaignName",  AttributeValue.fromS("fg171-must4"));
        campaign.put("status",        AttributeValue.fromS("RUNNING"));
        campaign.put("targetArn",     AttributeValue.fromS("vehicle:" + VIN));
        campaign.put("collectionScheme", AttributeValue.fromM(Map.of(
                "type",     AttributeValue.fromS("TIME_BASED"),
                "periodMs", AttributeValue.fromN("60000"))));
        campaign.put("signalsToCollect", AttributeValue.fromL(
                Collections.singletonList(AttributeValue.fromN("66"))));
        set(sink, "allCampaignsCache", new ArrayList<>(Collections.singletonList(campaign)));

        // VIN not in syncedVehicles → needsSync=true → campaign path runs.
        // No perCarManifestResolver → getManifestInfo() returns lksManifest() from cache.
        // Campaign path: publish decoder_manifests → campaignPathPublishedManifest = true
        //                publish collection_schemes
        // LKS block: !campaignPathPublishedManifest is false → skips manifest publish.
        sink.invoke(checkinWithNoDocs(VIN), null);

        // The manifest must have been published exactly once — by the campaign path.
        // If campaignPathPublishedManifest is never set, the LKS block also publishes → count = 2.
        assertEquals(
                "decoder_manifests must be published exactly once (campaign path only); " +
                "count=2 means LKS published again (mutant: campaignPathPublishedManifest never set)",
                1L, iot.manifestPublishCount());
    }
}
