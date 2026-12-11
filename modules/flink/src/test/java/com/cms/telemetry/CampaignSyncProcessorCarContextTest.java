package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.DecoderManifestOuterClass.*;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;
import software.amazon.awssdk.services.iotdataplane.IotDataPlaneClient;
import software.amazon.awssdk.services.iotdataplane.model.*;

import java.lang.reflect.Field;
import java.util.*;
import java.util.function.LongSupplier;

import static org.junit.Assert.*;

/**
 * Red-phase test for the processor calling the 7-arg
 * {@link SyncStatusSink#writeCarStatus(Map, String, CheckinReconciler.CarState, long, List, List, CarManifestContext)}
 * with a correct {@link CarManifestContext} (decisions 2026-12-03 16:54Z, Warning 2 in
 * review-g1-cycle3.md).
 *
 * <p>Scenario: one {@code all} cross-model row (decoderManifestId = baseline),
 * three cars:
 * <ul>
 *   <li>VIN_AZ — AZIMUTH manifest (published); row is SENT; ctx carries
 *       {@code modelManifestName="MERIDIAN-AZIMUTH"}, {@code decoderManifestSyncId}
 *       from the AZIMUTH binary, no fallback, non-null {@code schemeSyncId}.</li>
 *   <li>VIN_WR — WINDROSE model (not published); resolver falls back to baseline;
 *       ctx carries {@code manifestFallback="meridian-windrose-v1 not published"},
 *       {@code decoderManifestSyncId} from the BASELINE binary, non-null
 *       {@code schemeSyncId} different from VIN_AZ's.</li>
 *   <li>VIN_NS — PHANTOM manifest (signalIds=[100,200]); row signal 1 is not in
 *       PHANTOM → NO_DECODABLE_SIGNALS → NOT_SENT; {@code schemeSyncId == null}.</li>
 * </ul>
 *
 * <p>RED because today the processor calls the 6-arg
 * {@link SyncStatusSink#writeCarStatus} form for all cars;
 * the recording sink's 7-arg override is never reached.
 * Passes once T4.2b integrates {@link PerCarManifestResolver} into the processor
 * and builds {@link CarManifestContext} from each car's {@link PerCarManifestResolver.Resolution}.
 */
public class CampaignSyncProcessorCarContextTest {

    private static final String VIN_AZ  = "VIN-AZIMUTH-CTX-001";
    private static final String VIN_WR  = "VIN-WINDROSE-CTX-001";
    private static final String VIN_NS  = "VIN-PHANTOM-CTX-001";
    private static final String CMP_ID  = "cmp-all-ctx-01";
    private static final String CMP_NAME = "gps-ctx-30s";
    private static final String BASELINE = "cms-fleet-v3";

    // Manifest sync IDs (from campaign_model_routing_vectors.json)
    private static final String AZIMUTH_SYNC_ID  = "meridian-azimuth-v1@3f1c2a9b7e04";
    private static final String BASELINE_SYNC_ID = "cms-fleet-v3@d709385d19c5";
    private static final String PHANTOM_SYNC_ID  = "meridian-phantom-v1@000000000000";

    // S3 keys
    private static final String AZIMUTH_S3_KEY  = "fwe-manifests/meridian-azimuth-v1/azimuth001.bin";
    private static final String PHANTOM_S3_KEY  = "fwe-manifests/meridian-phantom-v1/phantom001.bin";
    private static final String LEGACY_S3_KEY   = PerCarManifestResolver.LEGACY_KEY;

    // ─────────────────────────────────────────────────────────────────────────
    // Recording sink — overrides BOTH writeCarStatus arities so we can
    // distinguish 6-arg-only calls from 7-arg calls.
    // ─────────────────────────────────────────────────────────────────────────

    static final class RecordingCtxSink implements SyncStatusSink {
        /** VIN → CarManifestContext captured from the 7-arg writeCarStatus call. */
        final Map<String, CarManifestContext> ctxByVin = new LinkedHashMap<>();
        /** VINs that received a direct 6-arg call (without a 7-arg call). */
        final List<String> sixArgOnlyVins = new ArrayList<>();

        /** 6-arg form: processor hasn't upgraded to 7-arg yet → records as legacy call. */
        @Override
        public boolean writeCarStatus(Map<String, AttributeValue> row, String vin,
                                       CheckinReconciler.CarState state, long lastCheckinAt,
                                       List<Integer> undecodable, List<Integer> duplicates) {
            sixArgOnlyVins.add(vin);
            return true;
        }

        /**
         * 7-arg form: records {@code ctx}; does NOT delegate to 6-arg so
         * {@link #sixArgOnlyVins} captures only direct 6-arg calls.
         */
        @Override
        public boolean writeCarStatus(Map<String, AttributeValue> row, String vin,
                                       CheckinReconciler.CarState state, long lastCheckinAt,
                                       List<Integer> undecodable, List<Integer> duplicates,
                                       CarManifestContext ctx) {
            ctxByVin.put(vin, ctx);
            return true;
        }

        @Override
        public boolean writeRowSyncId(Map<String, AttributeValue> row, String newSyncId, long now) {
            return true;
        }
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Minimal no-op stubs
    // ─────────────────────────────────────────────────────────────────────────

    private static class NoopDdb implements DynamoDbClient {
        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }

    static class NoopIot implements IotDataPlaneClient {
        /** Records every publish as (topic → payload bytes). Last write wins per topic. */
        final Map<String, byte[]> publishedByTopic = new LinkedHashMap<>();

        @Override public String serviceName() { return "iot-data-plane"; }
        @Override public void close() {}
        @Override public PublishResponse publish(PublishRequest r) {
            publishedByTopic.put(r.topic(), r.payload().asByteArray());
            return PublishResponse.builder().build();
        }
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Manifest builders
    // ─────────────────────────────────────────────────────────────────────────

    private static byte[] manifestBytes(String syncId, int... signalIds) {
        DecoderManifest.Builder dm = DecoderManifest.newBuilder().setSyncId(syncId);
        for (int id : signalIds) dm.addCanSignals(CANSignal.newBuilder().setSignalId(id).build());
        return dm.build().toByteArray();
    }

    private static CampaignSyncProcessor.ManifestInfo makeManifest(String syncId, String baseName,
                                                                    Set<Integer> ids) {
        DecoderManifest.Builder dm = DecoderManifest.newBuilder().setSyncId(syncId);
        for (int id : ids) dm.addCanSignals(CANSignal.newBuilder().setSignalId(id).build());
        return new CampaignSyncProcessor.ManifestInfo(dm.build().toByteArray(), syncId, baseName,
                Collections.unmodifiableSet(ids));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Fake PerCarManifestResolver.Store
    //
    // VIN_AZ  → model=meridian-azimuth-v1, published pointer → AZIMUTH manifest
    // VIN_WR  → model=meridian-windrose-v1, NO pointer       → falls back to baseline
    // VIN_NS  → model=meridian-phantom-v1,  published pointer → PHANTOM manifest
    //           (PHANTOM has signalIds=[100,200]; row signal=1 → NO_DECODABLE_SIGNALS)
    // ─────────────────────────────────────────────────────────────────────────

    private static Map<String, AttributeValue> modelRow(String model, String ref) {
        return Map.of("pk", AttributeValue.fromS("MODEL#" + model + "#1"), "sk", AttributeValue.fromS("MODEL#" + model),
                "modelManifestName", AttributeValue.fromS(model), "modelManifestVersion", AttributeValue.fromS("1"),
                "status", AttributeValue.fromS("ACTIVE"), "decoderManifestRef", AttributeValue.fromS(ref));
    }

    private static PerCarManifestResolver.Store buildFakeStore() {
        // Manifest bytes keyed by S3 key
        Map<String, byte[]> s3Objects = new HashMap<>();
        s3Objects.put(AZIMUTH_S3_KEY, manifestBytes(AZIMUTH_SYNC_ID, 1, 2, 3, 40, 66, 219, 220, 251, 901));
        s3Objects.put(LEGACY_S3_KEY,  manifestBytes(BASELINE_SYNC_ID, 1, 2, 3, 40, 66, 219, 220, 251, 901));
        s3Objects.put(PHANTOM_S3_KEY, manifestBytes(PHANTOM_SYNC_ID, 100, 200));

        // Pointer items keyed by baseName
        Map<String, Map<String, AttributeValue>> pointers = new HashMap<>();
        pointers.put("meridian-azimuth-v1", Map.of(
                "syncId", AttributeValue.fromS(AZIMUTH_SYNC_ID),
                "s3Key",  AttributeValue.fromS(AZIMUTH_S3_KEY)));
        // "meridian-windrose-v1" → NO pointer (not published)
        pointers.put("meridian-phantom-v1", Map.of(
                "syncId", AttributeValue.fromS(PHANTOM_SYNC_ID),
                "s3Key",  AttributeValue.fromS(PHANTOM_S3_KEY)));

        // Vehicle rows keyed by VIN
        Map<String, Map<String, AttributeValue>> vehicles = new HashMap<>();
        vehicles.put(VIN_AZ, Map.of(
                "vehicleId",         AttributeValue.fromS(VIN_AZ),
                "modelManifestName", AttributeValue.fromS("MERIDIAN-AZIMUTH")));
        vehicles.put(VIN_WR, Map.of(
                "vehicleId",         AttributeValue.fromS(VIN_WR),
                "modelManifestName", AttributeValue.fromS("MERIDIAN-WINDROSE")));
        vehicles.put(VIN_NS, Map.of(
                "vehicleId",         AttributeValue.fromS(VIN_NS),
                "modelManifestName", AttributeValue.fromS("MERIDIAN-PHANTOM")));

        // Model manifest rows (one ACTIVE row per model)
        List<Map<String, AttributeValue>> modelRows = Arrays.asList(
                // Real model-manifest shape (fixed by the architect; it used a "name" key and no decoderManifestRef)
                modelRow("MERIDIAN-AZIMUTH", "meridian-azimuth-v1"),
                modelRow("MERIDIAN-WINDROSE", "meridian-windrose-v1"),
                modelRow("MERIDIAN-PHANTOM", "meridian-phantom-v1"));

        return new PerCarManifestResolver.Store() {
            @Override
            public Map<String, AttributeValue> vehicle(String vin) {
                return vehicles.get(vin);
            }
            @Override
            public List<Map<String, AttributeValue>> modelRows() {
                return modelRows;
            }
            @Override
            public Map<String, AttributeValue> pointer(String baseName) {
                return pointers.get(baseName);
            }
            @Override
            public byte[] object(String s3Key) {
                return s3Objects.get(s3Key);
            }
        };
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Campaign row
    // ─────────────────────────────────────────────────────────────────────────

    /**
     * Cross-model {@code all} row: {@code decoderManifestId = baseline}; signal 1
     * is decodable on AZIMUTH and BASELINE but NOT on PHANTOM (signals=[100,200]).
     */
    private static Map<String, AttributeValue> allRow() {
        Map<String, AttributeValue> row = new HashMap<>();
        row.put("campaignId",        AttributeValue.fromS(CMP_ID));
        row.put("campaignName",      AttributeValue.fromS(CMP_NAME));
        row.put("status",            AttributeValue.fromS("RUNNING"));
        row.put("targetArn",         AttributeValue.fromS("all"));
        row.put("decoderManifestId", AttributeValue.fromS(BASELINE));
        row.put("collectionScheme",  AttributeValue.fromM(Map.of(
                "type",     AttributeValue.fromS("TIME_BASED"),
                "periodMs", AttributeValue.fromN("30000"))));
        row.put("signalsToCollect",  AttributeValue.fromL(
                Collections.singletonList(AttributeValue.fromN("1"))));
        return row;
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Processor builder
    // ─────────────────────────────────────────────────────────────────────────

    private static void set(Object target, String fieldName, Object value) throws Exception {
        Field f = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredField(fieldName);
        f.setAccessible(true);
        f.set(target, value);
    }

    private CampaignSyncProcessor.CampaignSyncSink buildSink(
            RecordingCtxSink recorder,
            long[] clockHolder,
            CampaignSyncProcessor.ManifestInfo globalManifest) throws Exception {
        return buildSink(recorder, clockHolder, globalManifest, new NoopIot());
    }

    private CampaignSyncProcessor.CampaignSyncSink buildSink(
            RecordingCtxSink recorder,
            long[] clockHolder,
            CampaignSyncProcessor.ManifestInfo globalManifest,
            NoopIot iotClient) throws Exception {

        CampaignSyncProcessor.CampaignSyncSink sink =
                new CampaignSyncProcessor.CampaignSyncSink(
                        "test-campaigns", "test-bucket", "us-east-2", "", "");
        set(sink, "ddb",     new NoopDdb());
        set(sink, "iotData", iotClient);

        Map<String, CampaignSyncProcessor.ManifestInfo> cache = new HashMap<>();
        cache.put("binary", globalManifest);
        set(sink, "manifestInfoCache", cache);
        set(sink, "cacheTime", System.currentTimeMillis());

        set(sink, "allCampaignsCache",  new ArrayList<>(Collections.singletonList(allRow())));
        set(sink, "campaignsCacheTime", System.currentTimeMillis());

        set(sink, "manifestDelivered",       new HashSet<String>());
        set(sink, "vinToVehicleId",          new HashMap<String, String>());
        set(sink, "lastCheckin",             new HashMap<String, Long>());
        set(sink, "lastStaleCheck",          System.currentTimeMillis());
        set(sink, "syncedVehicles",          new HashSet<String>());
        set(sink, "syncStatusSink",          recorder);
        set(sink, "lastPublishedPlanByVin",  new HashMap<>());
        set(sink, "syncIdFirstPublishedFor", new HashMap<>());
        set(sink, "checkinsSinceSyncId",     new HashMap<>());
        set(sink, "lastCarState",            new HashMap<>());
        set(sink, "lastCarStatusWrite",      new HashMap<>());
        set(sink, "lastWrittenRowSyncId",    new HashMap<>());
        set(sink, "clock", (LongSupplier) () -> clockHolder[0]);

        // T4.2b: inject a PerCarManifestResolver built from the fake store.
        // If the field does not yet exist (pre-T4.2b), silently skip injection;
        // the test will then fail on the assertion that 7-arg is called.
        try {
            PerCarManifestResolver resolver = new PerCarManifestResolver(
                    buildFakeStore(), BASELINE, () -> clockHolder[0]);
            set(sink, "perCarManifestResolver", resolver);
        } catch (NoSuchFieldException e) {
            // interfaces.md: CampaignSyncSink holds the resolver in field `perCarManifestResolver`. Fail loudly, so a
            // rename can't silently leave this test on the stage 1 single-binary path (architect, FG3.2 merge).
            org.junit.Assert.fail("CampaignSyncSink must have field perCarManifestResolver (interfaces.md): " + e);
        }

        return sink;
    }

    private static void swapManifest(CampaignSyncProcessor.CampaignSyncSink sink,
                                      CampaignSyncProcessor.ManifestInfo manifest) throws Exception {
        Field f = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredField("manifestInfoCache");
        f.setAccessible(true);
        @SuppressWarnings("unchecked")
        Map<String, CampaignSyncProcessor.ManifestInfo> cache =
                (Map<String, CampaignSyncProcessor.ManifestInfo>) f.get(sink);
        cache.put("binary", manifest);
        Field ct = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredField("cacheTime");
        ct.setAccessible(true);
        ct.set(sink, System.currentTimeMillis());
    }

    private static String checkinWithEmptyDocs(String vin) throws Exception {
        com.cms.telemetry.proto.CheckinProto.Checkin proto =
                com.cms.telemetry.proto.CheckinProto.Checkin.newBuilder().build();
        String data = java.util.Base64.getEncoder().encodeToString(proto.toByteArray());
        return "{\"thingName\":\"" + vin + "\",\"ts\":0,\"data\":\"" + data + "\"}";
    }

    @SuppressWarnings("unchecked")
    private static Set<String> getSyncedVehicles(CampaignSyncProcessor.CampaignSyncSink sink)
            throws Exception {
        Field f = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredField("syncedVehicles");
        f.setAccessible(true);
        return (Set<String>) f.get(sink);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // MUST 2 (red): one all row, three cars; recording sink overrides 7-arg
    // writeCarStatus; asserts per-car ctx (modelManifestName, decoderManifestSyncId,
    // manifestFallback, schemeSyncId); 6-arg form must not be the only call.
    //
    // RED because: processor currently calls the 6-arg writeCarStatus for every
    // outcome, so RecordingCtxSink.ctxByVin stays empty and
    // sixArgOnlyVins has 3 entries.
    //
    // GREEN once T4.2b:
    //   (a) adds `perCarManifestResolver` field to CampaignSyncSink,
    //   (b) uses it per-car to build CarManifestContext,
    //   (c) calls the 7-arg writeCarStatus with that context.
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void threeCarsMixed_sevArg_writeCarStatus_carriesCorrectCtx() throws Exception {
        long[] clock = {2_000_000L};
        RecordingCtxSink rec = new RecordingCtxSink();

        // Global manifest cache: azimuth (stage-1 fallback; T4.2b will use resolver instead)
        Set<Integer> azSignals = new HashSet<>(Arrays.asList(1, 2, 3, 40, 66, 219, 220, 251, 901));
        CampaignSyncProcessor.ManifestInfo azManifest =
                makeManifest(AZIMUTH_SYNC_ID, "meridian-azimuth-v1", azSignals);

        CampaignSyncProcessor.CampaignSyncSink sink = buildSink(rec, clock, azManifest);

        // ── Three check-ins, one per car ──────────────────────────────────────
        // VIN_AZ: on AZIMUTH
        swapManifest(sink, azManifest);
        sink.invoke(checkinWithEmptyDocs(VIN_AZ), null);
        clock[0] += 1_000L;

        // VIN_WR: on WINDROSE (falls back to baseline in resolver)
        Set<Integer> baseSignals = new HashSet<>(Arrays.asList(1, 2, 3, 40, 66, 219, 220, 251, 901));
        CampaignSyncProcessor.ManifestInfo baseManifest =
                makeManifest(BASELINE_SYNC_ID, BASELINE, baseSignals);
        swapManifest(sink, baseManifest);
        sink.invoke(checkinWithEmptyDocs(VIN_WR), null);
        clock[0] += 1_000L;

        // VIN_NS: on PHANTOM (signalIds=[100,200]); row signal=1 → NOT_SENT
        Set<Integer> phantomSignals = new HashSet<>(Arrays.asList(100, 200));
        CampaignSyncProcessor.ManifestInfo phantomManifest =
                makeManifest(PHANTOM_SYNC_ID, "meridian-phantom-v1", phantomSignals);
        swapManifest(sink, phantomManifest);
        sink.invoke(checkinWithEmptyDocs(VIN_NS), null);

        // ── Assertions ────────────────────────────────────────────────────────

        // MUST: the 6-arg form must not be the only call form used.
        // With current code (6-arg only): sixArgOnlyVins=[VIN_AZ, VIN_WR, VIN_NS] → FAILS.
        assertTrue(
            "6-arg writeCarStatus must not be the only call; "
                + "sixArgOnlyVins=" + rec.sixArgOnlyVins
                + " ctxByVin=" + rec.ctxByVin.keySet(),
            rec.sixArgOnlyVins.isEmpty());

        // All three cars must produce a 7-arg ctx call.
        // VIN_AZ and VIN_WR: row is SENT → schemeSyncId non-null.
        // VIN_NS: NOT_SENT → schemeSyncId null.
        assertEquals("7-arg writeCarStatus must be called for all 3 cars; "
                        + "ctxByVin.keySet()=" + rec.ctxByVin.keySet(),
                3, rec.ctxByVin.size());

        // ── VIN_AZ (AZIMUTH, no fallback) ────────────────────────────────────
        CarManifestContext ctxAz = rec.ctxByVin.get(VIN_AZ);
        assertNotNull("VIN_AZ must have a ctx", ctxAz);
        assertEquals("VIN_AZ modelManifestName (the vehicle row's model, not the decoder manifest)",
                "MERIDIAN-AZIMUTH", ctxAz.modelManifestName);
        assertEquals("VIN_AZ decoderManifestSyncId",
                AZIMUTH_SYNC_ID, ctxAz.decoderManifestSyncId);
        assertNull("VIN_AZ manifestFallback must be null (no fallback)", ctxAz.manifestFallback);
        assertNotNull("VIN_AZ schemeSyncId must be non-null (row is SENT)", ctxAz.schemeSyncId);

        // ── VIN_WR (WINDROSE → BASELINE fallback) ────────────────────────────
        CarManifestContext ctxWr = rec.ctxByVin.get(VIN_WR);
        assertNotNull("VIN_WR must have a ctx", ctxWr);
        assertEquals("VIN_WR decoderManifestSyncId (baseline fallback)",
                BASELINE_SYNC_ID, ctxWr.decoderManifestSyncId);
        assertEquals("VIN_WR manifestFallback",
                "meridian-windrose-v1 not published", ctxWr.manifestFallback);
        assertNotNull("VIN_WR schemeSyncId must be non-null (row is SENT)", ctxWr.schemeSyncId);

        // ── schemeSyncIds differ (different decoder manifests in schemes) ─────
        assertNotEquals("VIN_AZ and VIN_WR must have different schemeSyncIds",
                ctxAz.schemeSyncId, ctxWr.schemeSyncId);

        // ── VIN_NS (PHANTOM, NOT_SENT) ────────────────────────────────────────
        CarManifestContext ctxNs = rec.ctxByVin.get(VIN_NS);
        assertNotNull("VIN_NS must have a ctx (writeCarStatus called even for NOT_SENT)", ctxNs);
        assertNull("VIN_NS schemeSyncId must be null (row NOT_SENT for this car)",
                ctxNs.schemeSyncId);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // MUST 3: each car's decoder_manifests publish equals the bytes the resolver
    // gives that VIN (AZIMUTH bytes ≠ WINDROSE-fallback bytes).
    // Mutant: plan every car with the same manifest → VIN_WR gets AZIMUTH bytes
    // instead of BASELINE bytes → assertArrayEquals fails.
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void threeCarsMixed_decoderManifestPublish_matchesResolverPerVin() throws Exception {
        long[] clock = {2_000_000L};
        RecordingCtxSink rec = new RecordingCtxSink();
        NoopIot iot = new NoopIot();

        // Global manifest cache stays AZIMUTH for all check-ins — intentionally NOT swapped
        // per VIN, so the per-car resolver must diverge from global for VIN_WR (baseline fallback)
        // and VIN_NS (phantom). Mutant detection: if processor uses global for all, VIN_WR gets
        // AZIMUTH bytes ≠ expected BASELINE bytes → assertArrayEquals fails.
        Set<Integer> azSignals = new HashSet<>(Arrays.asList(1, 2, 3, 40, 66, 219, 220, 251, 901));
        CampaignSyncProcessor.ManifestInfo azManifest =
                makeManifest(AZIMUTH_SYNC_ID, "meridian-azimuth-v1", azSignals);

        CampaignSyncProcessor.CampaignSyncSink sink = buildSink(rec, clock, azManifest, iot);

        // ── Three check-ins — global manifest stays AZIMUTH for all ──────────
        sink.invoke(checkinWithEmptyDocs(VIN_AZ), null);
        clock[0] += 1_000L;
        sink.invoke(checkinWithEmptyDocs(VIN_WR), null);
        clock[0] += 1_000L;
        sink.invoke(checkinWithEmptyDocs(VIN_NS), null);

        // ── Expected bytes: what the resolver's store returns for each VIN ────
        PerCarManifestResolver.Store store = buildFakeStore();
        byte[] expectedAz = store.object(AZIMUTH_S3_KEY);
        byte[] expectedWr = store.object(LEGACY_S3_KEY);    // WINDROSE falls back to baseline
        byte[] expectedNs = store.object(PHANTOM_S3_KEY);

        String topicAz = "cms/fleetwise/vehicles/" + VIN_AZ + "/decoder_manifests";
        String topicWr = "cms/fleetwise/vehicles/" + VIN_WR + "/decoder_manifests";
        String topicNs = "cms/fleetwise/vehicles/" + VIN_NS + "/decoder_manifests";

        assertTrue("VIN_AZ decoder_manifests must have been published",
                iot.publishedByTopic.containsKey(topicAz));
        assertTrue("VIN_WR decoder_manifests must have been published",
                iot.publishedByTopic.containsKey(topicWr));
        assertTrue("VIN_NS decoder_manifests must have been published",
                iot.publishedByTopic.containsKey(topicNs));

        assertArrayEquals("VIN_AZ payload must equal AZIMUTH bytes from resolver",
                expectedAz, iot.publishedByTopic.get(topicAz));
        assertArrayEquals("VIN_WR payload must equal BASELINE bytes from resolver (fallback; not global AZIMUTH)",
                expectedWr, iot.publishedByTopic.get(topicWr));
        assertArrayEquals("VIN_NS payload must equal PHANTOM bytes from resolver",
                expectedNs, iot.publishedByTopic.get(topicNs));

        // AZIMUTH and WINDROSE-fallback bytes differ (different syncId → different binary)
        assertFalse("VIN_AZ and VIN_WR decoder_manifests payloads must differ (different manifest syncIds)",
                Arrays.equals(iot.publishedByTopic.get(topicAz), iot.publishedByTopic.get(topicWr)));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // C4: SKIP car (pointer's S3 object missing) publishes nothing and is not
    // added to syncedVehicles. A later check-in (object now present) syncs.
    //
    // Mutant (reviewer's mut2): on SKIP use getManifestInfo() and publish.
    // With the mutant, the first check-in publishes the global binary and adds
    // VIN_SK to syncedVehicles → assertFalse("no decoder_manifests on SKIP") FAILS.
    // ─────────────────────────────────────────────────────────────────────────

    private static final String VIN_SK  = "VIN-SKIP-CTX-001";
    private static final String SKIP_BASE = "meridian-skip-v1";
    private static final String SKIP_SYNC_ID = "meridian-skip-v1@skip0abc1234";
    private static final String SKIP_S3_KEY  = "fwe-manifests/meridian-skip-v1/skip001.bin";

    private static PerCarManifestResolver.Store buildSkipStore(boolean[] objectAvailable) {
        Map<String, byte[]> s3Objects = new HashMap<>();
        // Start with no object for SKIP_S3_KEY; becomes available when objectAvailable[0]=true
        s3Objects.put(LEGACY_S3_KEY, manifestBytes(BASELINE_SYNC_ID));  // baseline present

        Map<String, Map<String, AttributeValue>> pointers = new HashMap<>();
        pointers.put(SKIP_BASE, Map.of(
                "syncId", AttributeValue.fromS(SKIP_SYNC_ID),
                "s3Key",  AttributeValue.fromS(SKIP_S3_KEY)));
        pointers.put(BASELINE, Map.of(
                "syncId", AttributeValue.fromS(BASELINE_SYNC_ID),
                "s3Key",  AttributeValue.fromS(LEGACY_S3_KEY)));

        Map<String, Map<String, AttributeValue>> vehicles = new HashMap<>();
        vehicles.put(VIN_SK, Map.of(
                "vehicleId",         AttributeValue.fromS(VIN_SK),
                "modelManifestName", AttributeValue.fromS("MERIDIAN-SKIP")));

        List<Map<String, AttributeValue>> modelRows = Collections.singletonList(
                modelRow("MERIDIAN-SKIP", SKIP_BASE));

        byte[] skipBytes = manifestBytes(SKIP_SYNC_ID, 1, 2, 3);

        return new PerCarManifestResolver.Store() {
            @Override public Map<String, AttributeValue> vehicle(String vin) { return vehicles.get(vin); }
            @Override public List<Map<String, AttributeValue>> modelRows()   { return modelRows; }
            @Override public Map<String, AttributeValue> pointer(String b)   { return pointers.get(b); }
            @Override public byte[] object(String s3Key) {
                if (SKIP_S3_KEY.equals(s3Key)) {
                    return objectAvailable[0] ? skipBytes : null;  // null = object missing
                }
                return s3Objects.get(s3Key);
            }
        };
    }

    @Test
    public void skipVin_missingObject_noPublish_retrySucceeds() throws Exception {
        long[] clock = {5_000_000L};
        NoopIot iot = new NoopIot();
        boolean[] objectAvailable = {false};

        // Global cache = BASELINE (a DIFFERENT binary than SKIP_SYNC_ID)
        Set<Integer> baseSignals = new HashSet<>(Arrays.asList(1, 2, 3));
        CampaignSyncProcessor.ManifestInfo globalManifest =
                makeManifest(BASELINE_SYNC_ID, BASELINE, baseSignals);

        RecordingCtxSink rec = new RecordingCtxSink();
        CampaignSyncProcessor.CampaignSyncSink sink = buildSink(rec, clock, globalManifest, iot);

        // Replace the resolver with one using the skip store
        PerCarManifestResolver skipResolver = new PerCarManifestResolver(
                buildSkipStore(objectAvailable), BASELINE, () -> clock[0]);
        set(sink, "perCarManifestResolver", skipResolver);

        // ── First check-in: S3 object missing → resolver returns SKIP ────────
        sink.invoke(checkinWithEmptyDocs(VIN_SK), null);

        String decoderTopic = "cms/fleetwise/vehicles/" + VIN_SK + "/decoder_manifests";
        String schemesTopic  = "cms/fleetwise/vehicles/" + VIN_SK + "/collection_schemes";

        // C4 assertion: nothing published for VIN_SK on SKIP
        assertFalse("VIN_SK must NOT receive a decoder_manifests publish on SKIP",
                iot.publishedByTopic.containsKey(decoderTopic));
        assertFalse("VIN_SK must NOT receive a collection_schemes publish on SKIP",
                iot.publishedByTopic.containsKey(schemesTopic));

        // C4 assertion: VIN_SK not in syncedVehicles (so retry fires on the next check-in)
        assertFalse("VIN_SK must not be in syncedVehicles on SKIP",
                getSyncedVehicles(sink).contains(VIN_SK));

        // ── Make the object available; second check-in should sync ────────────
        objectAvailable[0] = true;
        clock[0] += 1_000L;

        sink.invoke(checkinWithEmptyDocs(VIN_SK), null);

        assertTrue("VIN_SK must receive a decoder_manifests publish once object is available",
                iot.publishedByTopic.containsKey(decoderTopic));
        assertTrue("VIN_SK must be in syncedVehicles after successful sync",
                getSyncedVehicles(sink).contains(VIN_SK));
    }

    /** IoT fake whose collection_schemes publish can be made to fail. */
    static final class FailingSchemesIot extends NoopIot {
        boolean failSchemes = false;
        @Override public PublishResponse publish(PublishRequest r) {
            if (failSchemes && r.topic().endsWith("/collection_schemes")) {
                throw new RuntimeException("simulated IoT publish failure");
            }
            return super.publish(r);
        }
    }

    @SuppressWarnings("unchecked")
    private static Map<String, PerCarManifestResolver.Resolution> getLastResolutions(
            CampaignSyncProcessor.CampaignSyncSink sink) throws Exception {
        Field f = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredField("lastResolutionByVin");
        f.setAccessible(true);
        return (Map<String, PerCarManifestResolver.Resolution>) f.get(sink);
    }

    /**
     * Review g4 cycle 2 W-2: a SKIP stops the publish, not the check-in. The 60-s campaign refresh clears
     * {@code syncedVehicles}, so a synced car re-resolves every minute; if the resolver SKIPs (read error, broken
     * pointer) the car's previous plan must still be reconciled and its status written.
     * Mutant caught: {@code return} from {@code invoke()} on {@code resolution.skip}.
     */
    @Test
    public void skipAfterSync_stillReconcilesPreviousPlan_noPublish() throws Exception {
        long[] clock = {6_000_000L};
        NoopIot iot = new NoopIot();
        CampaignSyncProcessor.ManifestInfo globalManifest =
                makeManifest(BASELINE_SYNC_ID, BASELINE, new HashSet<>(Arrays.asList(1, 2, 3)));
        RecordingCtxSink rec = new RecordingCtxSink();
        CampaignSyncProcessor.CampaignSyncSink sink = buildSink(rec, clock, globalManifest, iot);
        set(sink, "perCarManifestResolver",
                new PerCarManifestResolver(buildSkipStore(new boolean[]{true}), BASELINE, () -> clock[0]));

        sink.invoke(checkinWithEmptyDocs(VIN_SK), null);            // syncs and reconciles
        assertTrue(getSyncedVehicles(sink).contains(VIN_SK));
        assertTrue("first check-in writes status", rec.ctxByVin.containsKey(VIN_SK));

        // The campaign refresh clears syncedVehicles; the next resolve SKIPs (object missing, fresh resolver cache).
        getSyncedVehicles(sink).clear();
        set(sink, "perCarManifestResolver",
                new PerCarManifestResolver(buildSkipStore(new boolean[]{false}), BASELINE, () -> clock[0]));
        rec.ctxByVin.clear();
        iot.publishedByTopic.clear();
        clock[0] += 61_000L;                                         // past the 60-s status heartbeat

        sink.invoke(checkinWithEmptyDocs(VIN_SK), null);

        assertTrue("a SKIP must still reconcile the previous plan (status written)",
                rec.ctxByVin.containsKey(VIN_SK));
        assertFalse("a SKIP publishes no decoder manifest",
                iot.publishedByTopic.containsKey("cms/fleetwise/vehicles/" + VIN_SK + "/decoder_manifests"));
        assertFalse("a SKIP publishes no schemes",
                iot.publishedByTopic.containsKey("cms/fleetwise/vehicles/" + VIN_SK + "/collection_schemes"));
    }

    /**
     * Review g4 cycle 2 S-1 (S6 timing): the resolution is recorded only after both publishes succeed, so an IoT
     * failure leaves the earlier resolution paired with the earlier plan.
     * Mutant caught: resolution recorded before the publishes.
     */
    @Test
    public void schemesPublishFails_keepsEarlierResolution() throws Exception {
        long[] clock = {7_000_000L};
        FailingSchemesIot iot = new FailingSchemesIot();
        CampaignSyncProcessor.ManifestInfo globalManifest =
                makeManifest(BASELINE_SYNC_ID, BASELINE, new HashSet<>(Arrays.asList(1, 2, 3)));
        RecordingCtxSink rec = new RecordingCtxSink();
        CampaignSyncProcessor.CampaignSyncSink sink = buildSink(rec, clock, globalManifest, iot);
        set(sink, "perCarManifestResolver",
                new PerCarManifestResolver(buildSkipStore(new boolean[]{true}), BASELINE, () -> clock[0]));

        sink.invoke(checkinWithEmptyDocs(VIN_SK), null);
        PerCarManifestResolver.Resolution first = getLastResolutions(sink).get(VIN_SK);
        assertNotNull("first sync records its resolution", first);

        getSyncedVehicles(sink).clear();
        set(sink, "perCarManifestResolver",
                new PerCarManifestResolver(buildSkipStore(new boolean[]{true}), BASELINE, () -> clock[0]));
        iot.failSchemes = true;
        clock[0] += 1_000L;
        sink.invoke(checkinWithEmptyDocs(VIN_SK), null);

        assertSame("a failed schemes publish must not replace the recorded resolution",
                first, getLastResolutions(sink).get(VIN_SK));
        assertFalse("the car is not synced after a failed publish", getSyncedVehicles(sink).contains(VIN_SK));
    }
}