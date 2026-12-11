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
import java.util.stream.Collectors;

import static org.junit.Assert.*;

/**
 * Red-phase test for the processor's {@code writeRowSyncId} cache key (decisions
 * 2026-12-03 16:00Z W2: "cache key campaignId|base").
 *
 * <p>Scenario: one {@code all} row, two cars on different manifests (AZIMUTH and
 * WINDROSE), checking in alternately four times.  With the fixed code, each base gets
 * exactly ONE {@link SyncStatusSink#writeRowSyncId(java.util.Map, String, String, long)}
 * call (the 4-arg per-model overload) — two in total.  With the current code the
 * processor calls the 3-arg overload keyed by {@code campaignId} only, so either the
 * count is wrong or the calls carry no base.
 *
 * <p>Fails only on assertion: compile and import must succeed.
 */
public class CampaignSyncProcessorRowSyncIdTest {

    private static final String VIN_AZ  = "VIN-AZIMUTH-RSI-001";
    private static final String VIN_WR  = "VIN-WINDROSE-RSI-001";
    private static final String CMP_ID  = "cmp-all-rsi-01";
    private static final String CMP_NAME = "gps-30s";
    private static final String BASELINE = "cms-fleet-v3";

    // ── Recording sink ────────────────────────────────────────────────────────

    /**
     * Records 3-arg and 4-arg {@code writeRowSyncId} calls separately.
     * The test asserts only 4-arg (per-model) calls, each with its own base.
     * With current code the processor calls only the 3-arg overload,
     * so {@code perModelCalls} stays empty → size assertion fails.
     */
    static final class RecordingPerModelSink implements SyncStatusSink {
        /** [manifestBase, newSyncId] from the 4-arg per-model overload. */
        final List<String[]> perModelCalls = new ArrayList<>();
        /** newSyncId from the 3-arg legacy overload (base = null). */
        final List<String>   legacyCalls   = new ArrayList<>();

        @Override
        public boolean writeCarStatus(Map<String, AttributeValue> row, String vin,
                                      CheckinReconciler.CarState state, long lastCheckinAt,
                                      List<Integer> undecodable, List<Integer> duplicates) {
            return true;
        }

        /** 3-arg: no base information — records but does NOT feed perModelCalls. */
        @Override
        public boolean writeRowSyncId(Map<String, AttributeValue> row, String newSyncId, long now) {
            legacyCalls.add(newSyncId);
            return true;
        }

        /** 4-arg per-model overload — records [manifestBase, newSyncId]. */
        @Override
        public boolean writeRowSyncId(Map<String, AttributeValue> row, String manifestBase,
                                      String newSyncId, long now) {
            perModelCalls.add(new String[]{manifestBase, newSyncId});
            return true;
        }
    }

    // ── Minimal stubs ─────────────────────────────────────────────────────────

    private static class NoopDdb implements DynamoDbClient {
        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }

    private static class NoopIot implements IotDataPlaneClient {
        @Override public String serviceName() { return "iot-data-plane"; }
        @Override public void close() {}
        @Override public PublishResponse publish(PublishRequest r) {
            return PublishResponse.builder().build();
        }
    }

    // ── Manifest builders ─────────────────────────────────────────────────────

    private static CampaignSyncProcessor.ManifestInfo makeManifest(
            String syncId, String baseName, Set<Integer> canIds) {
        DecoderManifest.Builder dm = DecoderManifest.newBuilder().setSyncId(syncId);
        for (int id : canIds) dm.addCanSignals(CANSignal.newBuilder().setSignalId(id).build());
        byte[] bytes = dm.build().toByteArray();
        return new CampaignSyncProcessor.ManifestInfo(
                bytes, syncId, baseName, Collections.unmodifiableSet(new HashSet<>(canIds)));
    }

    /** AZIMUTH manifest: same signals as baseline for this test campaign. */
    private static CampaignSyncProcessor.ManifestInfo azimuthManifest() {
        return makeManifest(
                "meridian-azimuth-v1@3f1c2a9b7e04",
                "meridian-azimuth-v1",
                new HashSet<>(Arrays.asList(1, 2, 3, 40, 66)));
    }

    /** WINDROSE manifest: same signals as AZIMUTH for this test campaign. */
    private static CampaignSyncProcessor.ManifestInfo windroseManifest() {
        return makeManifest(
                "meridian-windrose-v1@9d2e55c0a1b7",
                "meridian-windrose-v1",
                new HashSet<>(Arrays.asList(1, 2, 3, 40, 66)));
    }

    // ── Campaign row builder ──────────────────────────────────────────────────

    /**
     * Returns a cross-model {@code all} row: {@code decoderManifestId} = baseline so
     * the new routing (D5) sends it to any car regardless of its manifest base.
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
                Arrays.asList(AttributeValue.fromN("1"), AttributeValue.fromN("2"))));
        return row;
    }

    // ── Sink builder ──────────────────────────────────────────────────────────

    private CampaignSyncProcessor.CampaignSyncSink buildSink(
            RecordingPerModelSink recorder,
            long[] clockHolder,
            List<Map<String, AttributeValue>> campaignRows,
            CampaignSyncProcessor.ManifestInfo initialManifest) throws Exception {

        CampaignSyncProcessor.CampaignSyncSink sink =
                new CampaignSyncProcessor.CampaignSyncSink(
                        "test-campaigns", "test-bucket", "us-east-2", "", "");

        // Replace live clients with no-ops
        set(sink, "ddb",     new NoopDdb());
        set(sink, "iotData", new NoopIot());

        // Pre-populate manifest cache so getManifestInfo() returns the right manifest
        Map<String, CampaignSyncProcessor.ManifestInfo> cache = new HashMap<>();
        cache.put("binary", initialManifest);
        set(sink, "manifestInfoCache", cache);
        set(sink, "cacheTime", System.currentTimeMillis()); // prevent stale refresh

        // Pre-populate campaign cache to avoid DDB calls
        set(sink, "allCampaignsCache",  new ArrayList<>(campaignRows));
        set(sink, "campaignsCacheTime", System.currentTimeMillis());

        // Required transient fields
        set(sink, "manifestDelivered",       new HashSet<String>());
        set(sink, "vinToVehicleId",          new HashMap<String, String>());
        set(sink, "lastCheckin",             new HashMap<String, Long>());
        set(sink, "lastStaleCheck",          System.currentTimeMillis());
        set(sink, "syncedVehicles",          new HashSet<String>());

        // T3.1a fields
        set(sink, "syncStatusSink",          recorder);
        set(sink, "lastPublishedPlanByVin",  new HashMap<>());
        set(sink, "syncIdFirstPublishedFor", new HashMap<>());
        set(sink, "checkinsSinceSyncId",     new HashMap<>());
        set(sink, "lastCarState",            new HashMap<>());
        set(sink, "lastCarStatusWrite",      new HashMap<>());
        set(sink, "lastWrittenRowSyncId",    new HashMap<>());
        set(sink, "clock", (LongSupplier) () -> clockHolder[0]);
        return sink;
    }

    private static void set(Object target, String fieldName, Object value) throws Exception {
        Field f = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredField(fieldName);
        f.setAccessible(true);
        f.set(target, value);
    }

    /** Swaps the manifest cache to a new manifest so the next invoke uses it. */
    private static void swapManifest(CampaignSyncProcessor.CampaignSyncSink sink,
                                      CampaignSyncProcessor.ManifestInfo manifest) throws Exception {
        Field f = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredField("manifestInfoCache");
        f.setAccessible(true);
        @SuppressWarnings("unchecked")
        Map<String, CampaignSyncProcessor.ManifestInfo> cache =
                (Map<String, CampaignSyncProcessor.ManifestInfo>) f.get(sink);
        cache.put("binary", manifest);
        // Reset cacheTime so the cache is considered fresh for this window
        Field ct = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredField("cacheTime");
        ct.setAccessible(true);
        ct.set(sink, System.currentTimeMillis());
    }

    // ── Check-in JSON builders ────────────────────────────────────────────────

    /**
     * JSON check-in with a valid (empty) document list so {@code documentsParsed = true}
     * and {@code reconcileCheckin} is triggered.  {@code ts=0} prevents the 30-second
     * stale-check-in guard from dropping the message.
     */
    private static String checkinWithEmptyDocs(String vin) throws Exception {
        com.cms.telemetry.proto.CheckinProto.Checkin proto =
                com.cms.telemetry.proto.CheckinProto.Checkin.newBuilder().build();
        String data = java.util.Base64.getEncoder().encodeToString(proto.toByteArray());
        return "{\"thingName\":\"" + vin + "\",\"ts\":0,\"data\":\"" + data + "\"}";
    }

    // ─────────────────────────────────────────────────────────────────────────
    // MUST 3: one `all` row, two cars on AZIMUTH and WINDROSE manifests,
    // checking in alternately four times → exactly ONE per-model writeRowSyncId
    // call per base (two total), each with its own base.
    //
    // RED because: current code calls the 3-arg writeRowSyncId keyed by campaignId
    // only, so (a) perModelCalls stays empty (0 ≠ 2) and (b) any calls recorded
    // in legacyCalls carry no base.
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void twoManifests_alternatingCheckins_exactlyOneCallPerBase() throws Exception {
        long[] clock = {1_000_000L};
        RecordingPerModelSink rec = new RecordingPerModelSink();
        CampaignSyncProcessor.ManifestInfo azManifest = azimuthManifest();
        CampaignSyncProcessor.ManifestInfo wrManifest = windroseManifest();
        List<Map<String, AttributeValue>> rows = Collections.singletonList(allRow());

        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, rows, azManifest);

        // ── Four alternating check-ins: AZ, WR, AZ, WR ───────────────────────
        // Check-in 1: Car AZ (AZIMUTH manifest) — first visit, publishes plan
        swapManifest(sink, azManifest);
        sink.invoke(checkinWithEmptyDocs(VIN_AZ), null);
        clock[0] += 1_000L;

        // Check-in 2: Car WR (WINDROSE manifest) — first visit, publishes plan
        swapManifest(sink, wrManifest);
        sink.invoke(checkinWithEmptyDocs(VIN_WR), null);
        clock[0] += 1_000L;

        // Check-in 3: Car AZ again — with new code: same base→same syncId → no-op
        swapManifest(sink, azManifest);
        sink.invoke(checkinWithEmptyDocs(VIN_AZ), null);
        clock[0] += 1_000L;

        // Check-in 4: Car WR again — with new code: same base→same syncId → no-op
        swapManifest(sink, wrManifest);
        sink.invoke(checkinWithEmptyDocs(VIN_WR), null);

        // ── Assertions ────────────────────────────────────────────────────────

        // Exactly two 4-arg (per-model) writeRowSyncId calls: one per base.
        // With current code (3-arg only): perModelCalls is empty → fails here.
        assertEquals(
                "exactly two per-model writeRowSyncId calls expected (one per base); " +
                "legacy (3-arg) calls recorded: " + rec.legacyCalls,
                2, rec.perModelCalls.size());

        // Collect bases from the two calls
        Set<String> bases = rec.perModelCalls.stream()
                .map(c -> c[0])
                .collect(Collectors.toSet());

        assertTrue("AZIMUTH base must have exactly one writeRowSyncId call",
                bases.contains("meridian-azimuth-v1"));
        assertTrue("WINDROSE base must have exactly one writeRowSyncId call",
                bases.contains("meridian-windrose-v1"));
    }
}
