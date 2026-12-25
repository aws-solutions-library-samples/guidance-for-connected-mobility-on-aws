package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.DecoderManifestOuterClass.*;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;
import software.amazon.awssdk.services.iotdataplane.IotDataPlaneClient;
import software.amazon.awssdk.services.iotdataplane.model.PublishRequest;
import software.amazon.awssdk.services.iotdataplane.model.PublishResponse;

import java.lang.reflect.Field;
import java.util.*;
import java.util.LinkedHashMap;
import java.util.function.LongSupplier;

import static org.junit.Assert.*;

/**
 * Tests for T3.1a: CampaignSyncProcessor status wiring.
 *
 * <p>Uses a recording {@link SyncStatusSink}, a pre-populated campaign cache, and an injected
 * clock to verify:
 * <ol>
 *   <li>HEALTHY after a check-in listing the sent IDs.</li>
 *   <li>OUTDATED for a legacy bare name.</li>
 *   <li>Counter not reset by a 60-s re-publish (MISSING after 3 check-ins).</li>
 *   <li>No write on an unchanged check-in.</li>
 *   <li>Heartbeat write after 5 minutes of silence.</li>
 *   <li>Unparsed check-in → no reconcile.</li>
 *   <li>{@code writeRowSyncId} called once per new ID.</li>
 * </ol>
 */
public class CampaignSyncProcessorStatusTest {

    private static final String VIN       = "1HGBH41JXMN109186";
    private static final String SYNC_ID   = "meridian-zephyr-v1@d709385d19c5";
    private static final String BASE_NAME = "meridian-zephyr-v1";
    private static final String CAMPAIGN_ID   = "c-001";
    private static final String CAMPAIGN_NAME = "gps-30s";

    // ── Recording fake ────────────────────────────────────────────────────────

    static final class RecordingSink implements SyncStatusSink {
        final List<CheckinReconciler.CarState> carStatusCalls = new ArrayList<>();
        final List<String> carStatusRowIds = new ArrayList<>(); // campaignId of each carStatusCalls entry
        final List<String[]> rowSyncIdCalls = new ArrayList<>(); // [newSyncId]
        boolean failNext = false; // set true to simulate a write failure
        boolean failNextRowSyncId = false; // fails only the next writeRowSyncId

        @Override
        public boolean writeCarStatus(Map<String, AttributeValue> row, String vin,
                                   CheckinReconciler.CarState state, long lastCheckinAt,
                                   List<Integer> undecodable, List<Integer> duplicates) {
            if (failNext) { failNext = false; return false; }
            carStatusCalls.add(state);
            carStatusRowIds.add(row.get("campaignId").s());
            return true;
        }

        @Override
        public boolean writeRowSyncId(Map<String, AttributeValue> row, String newSyncId, long now) {
            if (failNext) { failNext = false; return false; }
            if (failNextRowSyncId) { failNextRowSyncId = false; return false; }
            rowSyncIdCalls.add(new String[]{newSyncId});
            return true;
        }
    }

    // ── Minimal stubs ─────────────────────────────────────────────────────────

    private static class NoopDdb implements DynamoDbClient {
        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }

    /**
     * DDB that returns a canned status-table item for a given (vehicleId, sk) key.
     * All other GetItem calls and writes are no-ops.
     */
    private static class StatusTableDdb extends NoopDdb {
        private final Map<String, Map<String, AttributeValue>> items = new LinkedHashMap<>();
        int statusGetItems = 0; // GetItem calls against the status table

        void putStatusItem(String vin, String sk, Map<String, AttributeValue> item) {
            items.put(vin + "\0" + sk, item);
        }

        @Override
        public software.amazon.awssdk.services.dynamodb.model.GetItemResponse getItem(
                software.amazon.awssdk.services.dynamodb.model.GetItemRequest req) {
            if ("test-status".equals(req.tableName())) statusGetItems++;
            Map<String, AttributeValue> k = req.key();
            String vin = k.containsKey("vehicleId") ? k.get("vehicleId").s() : "";
            String sk  = k.containsKey("sk")        ? k.get("sk").s()        : "";
            Map<String, AttributeValue> item = items.get(vin + "\0" + sk);
            return software.amazon.awssdk.services.dynamodb.model.GetItemResponse.builder()
                    .item(item != null ? item : null).build();
        }
    }

    private static class NoopIot implements IotDataPlaneClient {
        @Override public String serviceName() { return "iot-data-plane"; }
        @Override public void close() {}
        @Override public PublishResponse publish(PublishRequest r) { return PublishResponse.builder().build(); }
    }

    // ── ManifestInfo builder ──────────────────────────────────────────────────

    private static CampaignSyncProcessor.ManifestInfo makeManifest(String syncId,
                                                                     Set<Integer> canIds) {
        DecoderManifest.Builder dm = DecoderManifest.newBuilder().setSyncId(syncId);
        for (int id : canIds) {
            dm.addCanSignals(CANSignal.newBuilder().setSignalId(id).build());
        }
        byte[] bytes = dm.build().toByteArray();
        return new CampaignSyncProcessor.ManifestInfo(
                bytes, syncId, SyncIds.baseName(syncId),
                Collections.unmodifiableSet(new HashSet<>(canIds)));
    }

    private static CampaignSyncProcessor.ManifestInfo defaultManifest() {
        return makeManifest(SYNC_ID, new HashSet<>(Arrays.asList(1, 2, 3)));
    }

    // ── Row builder ───────────────────────────────────────────────────────────

    private static Map<String, AttributeValue> campaignRow(String campaignId, String name,
                                                             String targetArn) {
        Map<String, AttributeValue> row = new HashMap<>();
        row.put("campaignId",        AttributeValue.fromS(campaignId));
        row.put("campaignName",      AttributeValue.fromS(name));
        row.put("status",            AttributeValue.fromS("RUNNING"));
        row.put("targetArn",         AttributeValue.fromS(targetArn));
        row.put("collectionScheme",  AttributeValue.fromM(Map.of(
                "type",     AttributeValue.fromS("TIME_BASED"),
                "periodMs", AttributeValue.fromN("30000"))));
        row.put("signalsToCollect",  AttributeValue.fromL(
                Arrays.asList(AttributeValue.fromN("1"),
                              AttributeValue.fromN("2"))));
        return row;
    }

    // ── Sink builder ──────────────────────────────────────────────────────────

    /**
     * Builds a CampaignSyncSink with all transient fields pre-injected.
     * Pre-populates the campaign cache with the given rows so the first invoke
     * goes straight to planForCar without hitting DDB.
     */
    private CampaignSyncProcessor.CampaignSyncSink buildSink(
            RecordingSink recorder,
            long[] clockHolder,
            List<Map<String, AttributeValue>> campaignRows,
            CampaignSyncProcessor.ManifestInfo manifest) throws Exception {

        CampaignSyncProcessor.CampaignSyncSink sink =
                new CampaignSyncProcessor.CampaignSyncSink(
                        "test-campaigns", "test-bucket", "us-east-2", "", "");

        set(sink, "ddb",              new NoopDdb());
        set(sink, "iotData",          new NoopIot());
        // retire D3: the resolver is required; it resolves every car to currentManifest (null → SKIP)
        currentManifest.set(manifest);
        set(sink, "perCarManifestResolver", TestManifestResolvers.of(currentManifest::get));
        set(sink, "manifestDelivered", new HashSet<String>());
        set(sink, "vinToVehicleId",    new HashMap<String, String>());
        set(sink, "lastCheckin",       new HashMap<String, Long>());
        set(sink, "syncedVehicles",    new HashSet<String>());
        set(sink, "allCampaignsCache", new ArrayList<>(campaignRows));
        set(sink, "campaignsCacheTime", System.currentTimeMillis()); // prevent cache refresh
        set(sink, "lastStaleCheck",    System.currentTimeMillis());
        // T3.1a fields
        set(sink, "syncStatusSink",         recorder);
        set(sink, "lastPublishedPlanByVin",  new HashMap<>());
        set(sink, "syncIdFirstPublishedFor", new HashMap<>());
        set(sink, "checkinsSinceSyncId",     new HashMap<>());
        set(sink, "lastCarState",            new HashMap<>());
        set(sink, "lastCarStatusWrite",      new HashMap<>());
        set(sink, "lastWrittenRowSyncId",    new HashMap<>());
        set(sink, "clock", (LongSupplier) () -> clockHolder[0]);
        return sink;
    }

    /** The manifest the test resolver hands every car; swapped by tests that change the car's build. */
    private final java.util.concurrent.atomic.AtomicReference<CampaignSyncProcessor.ManifestInfo> currentManifest =
            new java.util.concurrent.atomic.AtomicReference<>();

    /** Writes {@code syncIdByManifest.{base}.syncId} on an {@code all} row (retire D4: no top-level syncId). */
    private static void putManifestSyncId(Map<String, AttributeValue> row, String base, String syncId) {
        row.put("syncIdByManifest", AttributeValue.fromM(Map.of(
                base, AttributeValue.fromM(Map.of("syncId", AttributeValue.fromS(syncId))))));
    }

    private static void set(Object target, String fieldName, Object value) throws Exception {
        Field f = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredField(fieldName);
        f.setAccessible(true);
        f.set(target, value);
    }

    // ── Check-in JSON builders ────────────────────────────────────────────────

    /** JSON checkin with document sync IDs encoded as a protobuf Checkin. */
    private static String checkinWithDocs(String vin, String... docIds) throws Exception {
        com.cms.telemetry.proto.CheckinProto.Checkin proto =
                com.cms.telemetry.proto.CheckinProto.Checkin.newBuilder()
                        .addAllDocumentSyncIds(Arrays.asList(docIds))
                        .build();
        String data = Base64.getEncoder().encodeToString(proto.toByteArray());
        return "{\"thingName\":\"" + vin + "\",\"ts\":0,\"data\":\"" + data + "\"}";
    }

    /** JSON checkin with an unparseable data field. */
    private static String checkinUnparsed(String vin) {
        return "{\"thingName\":\"" + vin + "\",\"ts\":0,\"data\":\"not!!valid!!base64!!\"}";
    }

    /** JSON checkin with no data field (documentsParsed stays false). */
    private static String checkinNoData(String vin) {
        return "{\"thingName\":\"" + vin + "\",\"ts\":0}";
    }

    // ── Helper: get the scheme syncId that planForCar would produce ───────────

    private String schemeSyncIdFor(String campaignName)
            throws Exception {
        // Build a plan for the default row to get the expected syncId.
        List<Map<String, AttributeValue>> rows =
                Collections.singletonList(campaignRow(CAMPAIGN_ID, campaignName, "vehicle:" + VIN));
        CampaignSyncProcessor.CampaignSyncSink scratch =
                new CampaignSyncProcessor.CampaignSyncSink(
                        "t", "b", "us-east-2", "", "");
        // We only need planForCar — no clients needed for that.
        return scratch.planForCar(VIN, rows, defaultManifest())
                .outcomes.get(0).syncId;
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 1. HEALTHY after a check-in that lists both the scheme ID and manifest ID
    // ─────────────────────────────────────────────────────────────────────────
    @Test
    public void healthy_whenCheckInListsBothIds() throws Exception {
        long[] clock = {1_000_000L};
        RecordingSink rec = new RecordingSink();
        List<Map<String, AttributeValue>> rows =
                Collections.singletonList(campaignRow(CAMPAIGN_ID, CAMPAIGN_NAME, "vehicle:" + VIN));
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, rows, defaultManifest());

        // First invoke: publish happens, plan stored. No data → no reconcile.
        sink.invoke(checkinNoData(VIN), null);
        // No writeCarStatus yet (documentsParsed = false).
        assertEquals(0, rec.carStatusCalls.size());

        // Compute the scheme syncId that would have been published.
        String schemeSyncId = schemeSyncIdFor(CAMPAIGN_NAME);

        // Second invoke with both IDs in the check-in.
        sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);

        assertEquals("writeCarStatus should be called once", 1, rec.carStatusCalls.size());
        assertEquals(CheckinReconciler.Status.HEALTHY, rec.carStatusCalls.get(0).status);
    }

    /** A DUPLICATE loser is NOT_SENT and records no carSyncId (the held id is the winner's). */
    @Test
    public void duplicateLoser_recordsNoCarSyncId() throws Exception {
        long[] clock = {1_000_000L};
        RecordingSink rec = new RecordingSink();
        List<Map<String, AttributeValue>> rows = Arrays.asList(
                campaignRow("a-vehicle", CAMPAIGN_NAME, "vehicle:" + VIN),
                campaignRow("b-all", CAMPAIGN_NAME, "all"));
        CampaignSyncProcessor.CampaignSyncSink sink = buildSink(rec, clock, rows, defaultManifest());
        sink.invoke(checkinNoData(VIN), null);
        sink.invoke(checkinWithDocs(VIN, schemeSyncIdFor(CAMPAIGN_NAME), SYNC_ID), null);
        boolean sawLoser = false;
        for (CheckinReconciler.CarState st : rec.carStatusCalls) {
            if (st.status == CheckinReconciler.Status.NOT_SENT) {
                sawLoser = true;
                assertNull("loser must not record the winner's id", st.carSyncId);
            }
        }
        assertTrue("the all row is reported NOT_SENT", sawLoser);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 2. OUTDATED when the car holds only the bare legacy name (no @hash)
    // ─────────────────────────────────────────────────────────────────────────
    @Test
    public void outdated_forLegacyBareName() throws Exception {
        long[] clock = {1_000_000L};
        RecordingSink rec = new RecordingSink();
        List<Map<String, AttributeValue>> rows =
                Collections.singletonList(campaignRow(CAMPAIGN_ID, CAMPAIGN_NAME, "vehicle:" + VIN));
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, rows, defaultManifest());

        // First invoke: publish + store plan.
        sink.invoke(checkinNoData(VIN), null);

        // Second invoke: car holds the bare name (no @hash) — OUTDATED.
        sink.invoke(checkinWithDocs(VIN, CAMPAIGN_NAME), null);

        assertEquals(1, rec.carStatusCalls.size());
        assertEquals(CheckinReconciler.Status.OUTDATED, rec.carStatusCalls.get(0).status);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 3. Counter NOT reset by a 60-s re-publish → MISSING after 3 check-ins
    //    (not reset to PENDING each time the plan is re-published)
    // ─────────────────────────────────────────────────────────────────────────
    @Test
    public void counter_notResetByRepublish_missingAfterThree() throws Exception {
        long[] clock = {1_000_000L};
        RecordingSink rec = new RecordingSink();
        List<Map<String, AttributeValue>> rows =
                Collections.singletonList(campaignRow(CAMPAIGN_ID, CAMPAIGN_NAME, "vehicle:" + VIN));
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, rows, defaultManifest());

        // Invoke 1: publish + checkin (no docs) → checkins=1 → PENDING.
        sink.invoke(checkinWithDocs(VIN /*, no IDs */), null);
        // Invoke 2: no-publish checkin → checkins=2 → PENDING.
        clock[0] += 1000;
        sink.invoke(checkinWithDocs(VIN), null);

        // Simulate 60-s re-publish by clearing syncedVehicles.
        @SuppressWarnings("unchecked")
        Set<String> sv = (Set<String>) get(sink, "syncedVehicles");
        sv.clear();

        // Invoke 3: re-publish happens, then checkins=3 → MISSING (not reset to 1→PENDING).
        clock[0] += 1000;
        sink.invoke(checkinWithDocs(VIN), null);

        // The last status recorded must be MISSING.
        assertFalse("at least one writeCarStatus call expected", rec.carStatusCalls.isEmpty());
        assertEquals(CheckinReconciler.Status.MISSING,
                rec.carStatusCalls.get(rec.carStatusCalls.size() - 1).status);
    }

    private static Object get(Object target, String fieldName) throws Exception {
        Field f = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredField(fieldName);
        f.setAccessible(true);
        return f.get(target);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 4. No write on an unchanged check-in (changed=false, heartbeat not due)
    // ─────────────────────────────────────────────────────────────────────────
    @Test
    public void noWrite_whenUnchanged() throws Exception {
        long[] clock = {1_000_000L};
        RecordingSink rec = new RecordingSink();
        List<Map<String, AttributeValue>> rows =
                Collections.singletonList(campaignRow(CAMPAIGN_ID, CAMPAIGN_NAME, "vehicle:" + VIN));
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, rows, defaultManifest());

        String schemeSyncId = schemeSyncIdFor(CAMPAIGN_NAME);

        // First invoke: publishes + reconciles HEALTHY (changed=true → write).
        sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);
        int callsAfterFirst = rec.carStatusCalls.size();
        assertTrue("first check-in should produce at least one write", callsAfterFirst >= 1);

        // Second invoke: same HEALTHY state, heartbeat not due (clock unchanged).
        sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);
        assertEquals("no write on identical unchanged check-in",
                callsAfterFirst, rec.carStatusCalls.size());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 5. Heartbeat write fires after 60 seconds (not 5 min — D7 amended)
    // ─────────────────────────────────────────────────────────────────────────
    @Test
    public void heartbeat_writesAfterSixtySeconds() throws Exception {
        long[] clock = {1_000_000L};
        RecordingSink rec = new RecordingSink();
        List<Map<String, AttributeValue>> rows =
                Collections.singletonList(campaignRow(CAMPAIGN_ID, CAMPAIGN_NAME, "vehicle:" + VIN));
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, rows, defaultManifest());

        String schemeSyncId = schemeSyncIdFor(CAMPAIGN_NAME);

        // First invoke: publish + write (changed=true).
        sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);
        int callsAfterFirst = rec.carStatusCalls.size();

        // Second invoke: same state, same clock → no write.
        sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);
        assertEquals(callsAfterFirst, rec.carStatusCalls.size());

        // Advance clock by 60 s + 1 ms (not 5 min).
        clock[0] += 60_001L;
        sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);
        assertEquals("heartbeat write expected after 60 s",
                callsAfterFirst + 1, rec.carStatusCalls.size());
        assertEquals(CheckinReconciler.Status.HEALTHY,
                rec.carStatusCalls.get(rec.carStatusCalls.size() - 1).status);
    }

    /** Guard: 59 s is NOT enough — heartbeat fires only at or after 60 s. */
    @Test
    public void heartbeat_doesNotFireBefore60s() throws Exception {
        long[] clock = {1_000_000L};
        RecordingSink rec = new RecordingSink();
        List<Map<String, AttributeValue>> rows =
                Collections.singletonList(campaignRow(CAMPAIGN_ID, CAMPAIGN_NAME, "vehicle:" + VIN));
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, rows, defaultManifest());
        String schemeSyncId = schemeSyncIdFor(CAMPAIGN_NAME);

        sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);
        int callsAfterFirst = rec.carStatusCalls.size();

        clock[0] += 59_999L;
        sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);
        assertEquals("heartbeat must not fire before 60 s", callsAfterFirst, rec.carStatusCalls.size());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 6. Unparsed check-in (bad data field) → reconcile skipped
    // ─────────────────────────────────────────────────────────────────────────
    @Test
    public void unparsedCheckin_noReconcile() throws Exception {
        long[] clock = {1_000_000L};
        RecordingSink rec = new RecordingSink();
        List<Map<String, AttributeValue>> rows =
                Collections.singletonList(campaignRow(CAMPAIGN_ID, CAMPAIGN_NAME, "vehicle:" + VIN));
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, rows, defaultManifest());

        // First invoke: publish happens, no data → no reconcile.
        sink.invoke(checkinNoData(VIN), null);
        assertEquals("no writes on first checkin (no data)", 0, rec.carStatusCalls.size());

        // Second invoke: data field present but unparseable → still no reconcile.
        clock[0] += 1000;
        sink.invoke(checkinUnparsed(VIN), null);
        assertEquals("unparsed check-in must not trigger reconcile",
                0, rec.carStatusCalls.size());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 6b. Reconciliation uses the STORED published plan, not a freshly built one.
    //     Mutant: replace lastPublishedPlanByVin.get(vin) with planForCar(fresh).
    //     Catch: publish with manifest M1; then inject M2 into the cache;
    //     car reports M1 IDs → HEALTHY only when stored plan (M1) is used.
    //     With a fresh plan built from M2, the manifest syncId is M2 → NOT HEALTHY.
    // ─────────────────────────────────────────────────────────────────────────
    @Test
    public void reconcileUsesStoredPlan_notFreshPlan() throws Exception {
        long[] clock = {1_000_000L};
        RecordingSink rec = new RecordingSink();
        List<Map<String, AttributeValue>> rows =
                Collections.singletonList(campaignRow(CAMPAIGN_ID, CAMPAIGN_NAME, "vehicle:" + VIN));
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, rows, defaultManifest());

        // Invoke 1: publish with SYNC_ID = "meridian-zephyr-v1@d709385d19c5"; plan stored.
        sink.invoke(checkinNoData(VIN), null);
        String schemeSyncId = schemeSyncIdFor(CAMPAIGN_NAME);

        // Now inject a DIFFERENT manifest into the manifest cache.
        // A fresh planForCar would use M2's syncId for the manifest, which the car never got.
        String altManifestSyncId = "meridian-zephyr-v1@99999999ffff";
        currentManifest.set(makeManifest(altManifestSyncId, new HashSet<>(Arrays.asList(1, 2, 3))));

        // Invoke 2: car reports the scheme ID from M1 AND M1's manifest syncId.
        sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);

        // Stored plan has manifestSyncId = SYNC_ID → HEALTHY.
        // Fresh plan would have manifestSyncId = altManifestSyncId → NOT HEALTHY.
        assertFalse("at least one write expected", rec.carStatusCalls.isEmpty());
        assertEquals("must be HEALTHY using stored plan (M1)",
                CheckinReconciler.Status.HEALTHY,
                rec.carStatusCalls.get(rec.carStatusCalls.size() - 1).status);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 7. writeRowSyncId called once per new syncId (not on subsequent same-id check-ins)
    // ─────────────────────────────────────────────────────────────────────────
    @Test
    public void writeRowSyncId_calledOncePerNewId() throws Exception {
        long[] clock = {1_000_000L};
        RecordingSink rec = new RecordingSink();
        List<Map<String, AttributeValue>> rows =
                Collections.singletonList(campaignRow(CAMPAIGN_ID, CAMPAIGN_NAME, "vehicle:" + VIN));
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, rows, defaultManifest());

        String schemeSyncId = schemeSyncIdFor(CAMPAIGN_NAME);

        // First invoke: publish happens (syncId first seen), documents parsed → writeRowSyncId.
        sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);
        assertEquals("writeRowSyncId called once on first observation",
                1, rec.rowSyncIdCalls.size());
        assertEquals(schemeSyncId, rec.rowSyncIdCalls.get(0)[0]);

        // Second invoke: same syncId → writeRowSyncId must NOT be called again.
        clock[0] += 1000;
        sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);
        assertEquals("writeRowSyncId must not repeat for the same id",
                1, rec.rowSyncIdCalls.size());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 8. Restart: per-vehicle row with stored status preserves carSyncSince,
    //    no writeRowSyncId (the syncId hasn't changed from the row's stored value)
    // ─────────────────────────────────────────────────────────────────────────

    private static Map<String, AttributeValue> campaignRowWithStoredStatus(
            String campaignId, String name, String targetArn,
            String syncStatus, String carSyncId, long carSyncSince, String syncId) {
        Map<String, AttributeValue> row = campaignRow(campaignId, name, targetArn);
        row.put("syncStatus",   AttributeValue.fromS(syncStatus));
        row.put("carSyncId",    AttributeValue.fromS(carSyncId));
        row.put("carSyncSince", AttributeValue.fromN(Long.toString(carSyncSince)));
        row.put("syncId",       AttributeValue.fromS(syncId));
        return row;
    }

    @Test
    public void restart_vehicleRow_keepsSince_noWriteRowSyncId() throws Exception {
        long[] clock = {2_000_000L};
        RecordingSink rec = new RecordingSink();
        String schemeSyncId = schemeSyncIdFor(CAMPAIGN_NAME);
        long storedSince = 999_000L;

        // Row carries stored HEALTHY + carSyncId + carSyncSince + syncId == planned schemeSyncId.
        List<Map<String, AttributeValue>> rows = Collections.singletonList(
                campaignRowWithStoredStatus(CAMPAIGN_ID, CAMPAIGN_NAME, "vehicle:" + VIN,
                        "HEALTHY", schemeSyncId, storedSince, schemeSyncId));

        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, rows, defaultManifest());

        // Invoke 1: publish; invoke 2: check-in with both IDs → HEALTHY using stored since.
        sink.invoke(checkinNoData(VIN), null);
        sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);

        assertFalse("at least one writeCarStatus call expected", rec.carStatusCalls.isEmpty());
        assertEquals("carSyncSince must be the seeded stored value, not the restart time",
                storedSince,
                rec.carStatusCalls.get(rec.carStatusCalls.size() - 1).carSyncSince);

        assertEquals("writeRowSyncId must NOT be called (syncId unchanged)", 0, rec.rowSyncIdCalls.size());
    }

    @Test
    public void restart_allRow_keepsSince_noWriteRowSyncId() throws Exception {
        long[] clock = {2_000_000L};
        RecordingSink rec = new RecordingSink();
        String schemeSyncId = schemeSyncIdFor(CAMPAIGN_NAME);
        long storedSince = 777_000L;

        // Build an `all` row with carSync.{vin} carrying stored HEALTHY fields.
        Map<String, AttributeValue> allRow = campaignRow(CAMPAIGN_ID, CAMPAIGN_NAME, "all");
        putManifestSyncId(allRow, BASE_NAME, schemeSyncId);  // retire D4: all rows carry only syncIdByManifest
        Map<String, AttributeValue> vinMap = new LinkedHashMap<>();
        vinMap.put("syncStatus",   AttributeValue.fromS("HEALTHY"));
        vinMap.put("carSyncId",    AttributeValue.fromS(schemeSyncId));
        vinMap.put("carSyncSince", AttributeValue.fromN(Long.toString(storedSince)));
        Map<String, AttributeValue> carSyncMap = new LinkedHashMap<>();
        carSyncMap.put(VIN, AttributeValue.builder().m(vinMap).build());
        allRow.put("carSync", AttributeValue.builder().m(carSyncMap).build());

        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, Collections.singletonList(allRow), defaultManifest());

        sink.invoke(checkinNoData(VIN), null);
        sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);

        assertFalse("at least one writeCarStatus call expected", rec.carStatusCalls.isEmpty());
        assertEquals("carSyncSince from carSync.{vin} must be preserved",
                storedSince,
                rec.carStatusCalls.get(rec.carStatusCalls.size() - 1).carSyncSince);

        assertEquals("writeRowSyncId must NOT be called (syncId unchanged)", 0, rec.rowSyncIdCalls.size());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 9. Restart: stored MISSING + stored syncId == planned → stays MISSING
    //    (counter seeded at 3; restart does not re-trigger PENDING → MISSING cycle)
    // ─────────────────────────────────────────────────────────────────────────
    @Test
    public void restart_missingStaysMissing() throws Exception {
        long[] clock = {3_000_000L};
        RecordingSink rec = new RecordingSink();
        String schemeSyncId = schemeSyncIdFor(CAMPAIGN_NAME);

        // Row stored as MISSING with the same syncId the processor will plan.
        List<Map<String, AttributeValue>> rows = Collections.singletonList(
                campaignRowWithStoredStatus(CAMPAIGN_ID, CAMPAIGN_NAME, "vehicle:" + VIN,
                        "MISSING", null, 0L, schemeSyncId));

        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, rows, defaultManifest());

        // Publish on invoke 1; check-in without the scheme (car still missing) on invoke 2.
        sink.invoke(checkinNoData(VIN), null);
        sink.invoke(checkinWithDocs(VIN /*, car hasn't picked up the scheme */), null);

        // The last status must be MISSING, not PENDING (counter was seeded at 3).
        assertFalse("at least one writeCarStatus call expected", rec.carStatusCalls.isEmpty());
        assertEquals("MISSING restart must stay MISSING, not revert to PENDING",
                CheckinReconciler.Status.MISSING,
                rec.carStatusCalls.get(rec.carStatusCalls.size() - 1).status);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 10. Stale plan dropped: when campaigns.isEmpty() the stored plan is removed
    //     → subsequent check-ins produce no writes for the removed rows
    // ─────────────────────────────────────────────────────────────────────────
    @Test
    public void stalePlanDropped_whenCampaignsEmpty() throws Exception {
        long[] clock = {4_000_000L};
        RecordingSink rec = new RecordingSink();
        List<Map<String, AttributeValue>> rows =
                new ArrayList<>(Collections.singletonList(campaignRow(CAMPAIGN_ID, CAMPAIGN_NAME, "vehicle:" + VIN)));
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, rows, defaultManifest());

        String schemeSyncId = schemeSyncIdFor(CAMPAIGN_NAME);
        // First pair: publish + reconcile.
        sink.invoke(checkinNoData(VIN), null);
        sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);
        int callsBeforeSuspend = rec.carStatusCalls.size();
        assertTrue("expected at least one write before suspend", callsBeforeSuspend >= 1);

        // Simulate campaign suspension: empty the cache and force a re-publish.
        rows.clear();
        @SuppressWarnings("unchecked")
        List<Map<String, AttributeValue>> cache =
                (List<Map<String, AttributeValue>>) get(sink, "allCampaignsCache");
        cache.clear();
        @SuppressWarnings("unchecked")
        Set<String> sv = (Set<String>) get(sink, "syncedVehicles");
        sv.clear();

        // Advance clock past heartbeat threshold to prove no heartbeat write happens.
        clock[0] += 70_000L;

        // Invoke: re-publish sends empty list, plan must be dropped.
        sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);

        // With plan dropped → no reconciliation → no writes.
        // With stale plan kept → heartbeat (clock advanced > 60s) would write.
        assertEquals("no further writes after plan is dropped", callsBeforeSuspend, rec.carStatusCalls.size());
    }

    /** A row that is suspended and resumed is PENDING on its first check-in back, not MISSING (review G3 c2 W1). */
    @Test
    public void resumedRow_isPendingNotMissing() throws Exception {
        long[] clock = {5_000_000L};
        RecordingSink rec = new RecordingSink();
        Map<String, AttributeValue> row = campaignRow(CAMPAIGN_ID, CAMPAIGN_NAME, "vehicle:" + VIN);
        List<Map<String, AttributeValue>> rows = new ArrayList<>(Collections.singletonList(row));
        CampaignSyncProcessor.CampaignSyncSink sink = buildSink(rec, clock, rows, defaultManifest());
        String schemeSyncId = schemeSyncIdFor(CAMPAIGN_NAME);
        sink.invoke(checkinNoData(VIN), null);
        for (int i = 0; i < 5; i++) {
            clock[0] += 5_000L;
            sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);
        }
        @SuppressWarnings("unchecked")
        Set<String> sv = (Set<String>) get(sink, "syncedVehicles");
        // Suspend: the car is re-published an empty list and drops the scheme. A one-row stand-in keeps the cache
        // non-empty (an empty cache triggers a refresh against the no-op DDB) without targeting this car.
        Map<String, AttributeValue> other = campaignRow("other-row", "other-campaign", "vehicle:OTHERVIN");
        set(sink, "allCampaignsCache", new ArrayList<>(Collections.singletonList(other)));
        sv.clear();
        clock[0] += 5_000L;
        sink.invoke(checkinWithDocs(VIN, SYNC_ID), null);
        // Resume: the triggering check-in predates the re-publish, so it doesn't list the scheme yet.
        set(sink, "allCampaignsCache", new ArrayList<>(Arrays.asList(other, row)));
        sv.clear();
        int before = rec.carStatusCalls.size();
        clock[0] += 5_000L;
        sink.invoke(checkinWithDocs(VIN, SYNC_ID), null);
        assertTrue("a status is written on resume", rec.carStatusCalls.size() > before);
        assertEquals(CheckinReconciler.Status.PENDING,
                rec.carStatusCalls.get(rec.carStatusCalls.size() - 1).status);
    }

    /**
     * A row that was MISSING when it was suspended is PENDING on its first check-in after resume: the resume is a
     * first publish, not a restart, so the stored MISSING must not seed the counter (review G3 c2 W1).
     */
    @Test
    public void resumedMissingRow_isPendingNotSeededMissing() throws Exception {
        long[] clock = {6_000_000L};
        RecordingSink rec = new RecordingSink();
        String schemeSyncId = schemeSyncIdFor(CAMPAIGN_NAME);
        Map<String, AttributeValue> row = campaignRowWithStoredStatus(CAMPAIGN_ID, CAMPAIGN_NAME, "vehicle:" + VIN,
                "MISSING", null, 0L, schemeSyncId);
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, new ArrayList<>(Collections.singletonList(row)), defaultManifest());
        sink.invoke(checkinNoData(VIN), null);
        clock[0] += 5_000L;
        sink.invoke(checkinWithDocs(VIN, SYNC_ID), null);
        assertEquals("precondition: the restart seed keeps the row MISSING", CheckinReconciler.Status.MISSING,
                rec.carStatusCalls.get(rec.carStatusCalls.size() - 1).status);
        @SuppressWarnings("unchecked")
        Set<String> sv = (Set<String>) get(sink, "syncedVehicles");
        Map<String, AttributeValue> other = campaignRow("other-row", "other-campaign", "vehicle:OTHERVIN");
        set(sink, "allCampaignsCache", new ArrayList<>(Collections.singletonList(other)));
        sv.clear();
        clock[0] += 5_000L;
        sink.invoke(checkinWithDocs(VIN, SYNC_ID), null);
        set(sink, "allCampaignsCache", new ArrayList<>(Arrays.asList(other, row)));
        sv.clear();
        int before = rec.carStatusCalls.size();
        clock[0] += 5_000L;
        sink.invoke(checkinWithDocs(VIN, SYNC_ID), null);
        assertTrue("a status is written on resume", rec.carStatusCalls.size() > before);
        assertEquals(CheckinReconciler.Status.PENDING,
                rec.carStatusCalls.get(rec.carStatusCalls.size() - 1).status);
    }

    /**
     * Restart after an edit: the row is stored MISSING for an older sync ID. The new ID is a first publish, so the
     * first check-in without it is PENDING (review G3 c2 M2: the seed must compare the stored syncId).
     */
    @Test
    public void restart_missingForOlderSyncId_isPending() throws Exception {
        long[] clock = {3_000_000L};
        RecordingSink rec = new RecordingSink();
        List<Map<String, AttributeValue>> rows = Collections.singletonList(
                campaignRowWithStoredStatus(CAMPAIGN_ID, CAMPAIGN_NAME, "vehicle:" + VIN,
                        "MISSING", null, 0L, CAMPAIGN_NAME + "@99999999ffff"));
        CampaignSyncProcessor.CampaignSyncSink sink = buildSink(rec, clock, rows, defaultManifest());
        sink.invoke(checkinNoData(VIN), null);
        sink.invoke(checkinWithDocs(VIN /*, car hasn't picked up the new scheme */), null);
        assertFalse("at least one writeCarStatus call expected", rec.carStatusCalls.isEmpty());
        assertEquals(CheckinReconciler.Status.PENDING,
                rec.carStatusCalls.get(rec.carStatusCalls.size() - 1).status);
    }

    /**
     * A row removed from a car's plan while other rows stay (unassign) is PENDING on its first check-in after it
     * comes back (review G3 c2 W1, the non-empty-plan path).
     */
    @Test
    public void rowLeavingNonEmptyPlan_isPendingOnReturn() throws Exception {
        long[] clock = {8_000_000L};
        RecordingSink rec = new RecordingSink();
        Map<String, AttributeValue> row = campaignRow(CAMPAIGN_ID, CAMPAIGN_NAME, "vehicle:" + VIN);
        Map<String, AttributeValue> stays = campaignRow("stays-row", "other-campaign", "vehicle:" + VIN);
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, new ArrayList<>(Arrays.asList(row, stays)), defaultManifest());
        String schemeSyncId = schemeSyncIdFor(CAMPAIGN_NAME);
        sink.invoke(checkinNoData(VIN), null);
        for (int i = 0; i < 5; i++) {
            clock[0] += 5_000L;
            sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);
        }
        @SuppressWarnings("unchecked")
        Set<String> sv = (Set<String>) get(sink, "syncedVehicles");
        set(sink, "allCampaignsCache", new ArrayList<>(Collections.singletonList(stays)));
        sv.clear();
        clock[0] += 5_000L;
        sink.invoke(checkinWithDocs(VIN, SYNC_ID), null);
        set(sink, "allCampaignsCache", new ArrayList<>(Arrays.asList(row, stays)));
        sv.clear();
        int before = rec.carStatusCalls.size();
        clock[0] += 5_000L;
        sink.invoke(checkinWithDocs(VIN, SYNC_ID), null);
        CheckinReconciler.CarState returning = null;
        for (int i = before; i < rec.carStatusCalls.size(); i++) {
            if (CAMPAIGN_ID.equals(rec.carStatusRowIds.get(i))) returning = rec.carStatusCalls.get(i);
        }
        assertNotNull("a status is written for the returning row", returning);
        assertEquals(CheckinReconciler.Status.PENDING, returning.status);
    }

    /**
     * Unassign then reassign with an unchanged template: the fresh row (same {@code {name}-{vin}} campaignId, no
     * stored {@code syncId}) gets its {@code syncId} written again (review G3 c3).
     */
    @Test
    public void reassignedRow_getsRowSyncIdAgain() throws Exception {
        long[] clock = {9_000_000L};
        RecordingSink rec = new RecordingSink();
        Map<String, AttributeValue> other = campaignRow("other-row", "other-campaign", "vehicle:OTHERVIN");
        CampaignSyncProcessor.CampaignSyncSink sink = buildSink(rec, clock,
                new ArrayList<>(Arrays.asList(other, campaignRow(CAMPAIGN_ID, CAMPAIGN_NAME, "vehicle:" + VIN))),
                defaultManifest());
        String schemeSyncId = schemeSyncIdFor(CAMPAIGN_NAME);
        sink.invoke(checkinNoData(VIN), null);
        clock[0] += 5_000L;
        sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);
        assertEquals("precondition: one row syncId write", 1, rec.rowSyncIdCalls.size());
        @SuppressWarnings("unchecked")
        Set<String> sv = (Set<String>) get(sink, "syncedVehicles");
        set(sink, "allCampaignsCache", new ArrayList<>(Collections.singletonList(other)));
        sv.clear();
        clock[0] += 5_000L;
        sink.invoke(checkinWithDocs(VIN, SYNC_ID), null);
        set(sink, "allCampaignsCache",
                new ArrayList<>(Arrays.asList(other, campaignRow(CAMPAIGN_ID, CAMPAIGN_NAME, "vehicle:" + VIN))));
        sv.clear();
        clock[0] += 5_000L;
        sink.invoke(checkinWithDocs(VIN, SYNC_ID), null);
        clock[0] += 5_000L;
        sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);
        assertEquals("the reassigned row gets its syncId written", 2, rec.rowSyncIdCalls.size());
        assertEquals(schemeSyncId, rec.rowSyncIdCalls.get(1)[0]);
    }

    /** A failed writeRowSyncId is retried on the next check-in (review G3 c2 F2). */
    @Test
    public void failedRowSyncIdWrite_retriedNextCheckin() throws Exception {
        long[] clock = {7_000_000L};
        RecordingSink rec = new RecordingSink();
        List<Map<String, AttributeValue>> rows =
                Collections.singletonList(campaignRow(CAMPAIGN_ID, CAMPAIGN_NAME, "vehicle:" + VIN));
        CampaignSyncProcessor.CampaignSyncSink sink = buildSink(rec, clock, rows, defaultManifest());
        String schemeSyncId = schemeSyncIdFor(CAMPAIGN_NAME);
        sink.invoke(checkinNoData(VIN), null);
        rec.failNextRowSyncId = true;
        clock[0] += 5_000L;
        sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);
        assertEquals("the failed write is not recorded", 0, rec.rowSyncIdCalls.size());
        clock[0] += 5_000L;
        sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);
        assertEquals("the row syncId write is retried", 1, rec.rowSyncIdCalls.size());
        assertEquals(schemeSyncId, rec.rowSyncIdCalls.get(0)[0]);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 11. Failed write: state not updated → next check-in retries the write
    // ─────────────────────────────────────────────────────────────────────────
    @Test
    public void failedWrite_stateRetriedNextCheckin() throws Exception {
        long[] clock = {5_000_000L};
        RecordingSink rec = new RecordingSink();
        List<Map<String, AttributeValue>> rows =
                Collections.singletonList(campaignRow(CAMPAIGN_ID, CAMPAIGN_NAME, "vehicle:" + VIN));
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, rows, defaultManifest());

        String schemeSyncId = schemeSyncIdFor(CAMPAIGN_NAME);
        // First invoke: publish happens (needsSync=true).
        sink.invoke(checkinNoData(VIN), null);

        // Second invoke: sink fails → no state recorded.
        rec.failNext = true;
        sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);
        assertEquals("failed write must not be recorded in carStatusCalls", 0, rec.carStatusCalls.size());

        // Third invoke: same HEALTHY state; because the previous write failed and state was not
        // recorded, the processor sees changed=true and retries.
        clock[0] += 1000;
        sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);
        assertEquals("state should be retried after a failed write", 1, rec.carStatusCalls.size());
        assertEquals(CheckinReconciler.Status.HEALTHY, rec.carStatusCalls.get(0).status);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // W2: Restart — all row with no carSync, status table stores MISSING +
    // carSyncSince.  seedFromRow reads from the status table → counter is seeded
    // at 3 → reconcile stays MISSING; carSyncSince survives.
    //
    // Mutant: seed from carSync (absent) → seeded = null → seedCount = 0 →
    // checkins = 1 after invoke 2 → reconcile returns PENDING → assertEquals
    // MISSING vs PENDING FAILS.
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void restart_allRow_noCarSync_seedsFromStatusTable() throws Exception {
        long[] clock = {2_000_000L};
        RecordingSink rec = new RecordingSink();
        String schemeSyncId = schemeSyncIdFor(CAMPAIGN_NAME);
        long storedSince = 888_000L;

        // all row: NO carSync map; syncId = schemeSyncId (so seedCount=3 logic fires on match)
        Map<String, AttributeValue> allRow = campaignRow(CAMPAIGN_ID, CAMPAIGN_NAME, "all");
        putManifestSyncId(allRow, BASE_NAME, schemeSyncId);  // retire D4: all rows carry only syncIdByManifest
        // No carSync map added — 2c no longer writes it

        // Status table DDB returns MISSING for VIN + CAMPAIGN_ID
        StatusTableDdb statusDdb = new StatusTableDdb();
        Map<String, AttributeValue> statusItem = new LinkedHashMap<>();
        statusItem.put("vehicleId",    AttributeValue.fromS(VIN));
        statusItem.put("sk",           AttributeValue.fromS("CAMPAIGN#" + CAMPAIGN_ID));
        statusItem.put("syncStatus",   AttributeValue.fromS("MISSING"));
        statusItem.put("carSyncSince", AttributeValue.fromN(Long.toString(storedSince)));
        statusDdb.putStatusItem(VIN, "CAMPAIGN#" + CAMPAIGN_ID, statusItem);

        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, Collections.singletonList(allRow), defaultManifest());
        // Replace ddb with the status-aware fake; set vehicleCampaignStatusTable
        set(sink, "ddb",                       statusDdb);
        set(sink, "vehicleCampaignStatusTable", "test-status");

        // Invoke 1: publish (needsSync=true); invoke 2: check-in without the scheme (car still MISSING)
        sink.invoke(checkinNoData(VIN), null);
        sink.invoke(checkinWithDocs(VIN), null);  // empty doc list → scheme not found

        assertFalse("at least one writeCarStatus call expected", rec.carStatusCalls.isEmpty());
        CheckinReconciler.CarState last = rec.carStatusCalls.get(rec.carStatusCalls.size() - 1);
        assertEquals("W2 restart must stay MISSING, not revert to PENDING",
                CheckinReconciler.Status.MISSING, last.status);
        assertEquals("carSyncSince must be the seeded stored value from the status table",
                storedSince, last.carSyncSince);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // FG8.4b MUST 1: D7 restart rule uses storedRowSyncIdFor (per-manifest syncId).
    //
    // All row: top-level syncId = baseline scheme ID; syncIdByManifest.meridian-azimuth-v1
    // .syncId = altSchemeSyncId (what planForCar gives under the meridian-azimuth-v1 manifest).
    // Status table MISSING + carSyncSince → sink must stay MISSING (seedCount=3 fires via
    // per-manifest syncId match, not the top-level baseline syncId which differs).
    //
    // Mutant: replace storedRowSyncIdFor with getStr(row,"syncId",null) (top-level only).
    // Top-level syncId = baselineSchemeSyncId ≠ altSchemeSyncId = outcome.syncId →
    // no match → seedCount=0 → checkins=1 → reconcile returns PENDING →
    // assertEquals MISSING vs PENDING FAILS.
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void restart_allRow_perManifestSyncId_staysMissing() throws Exception {
        // Build a non-baseline manifest; altSchemeSyncId differs from baselineSchemeSyncId
        // because the CollectionScheme proto embeds decoderManifestSyncId in the hash.
        String altManifestSyncId = "meridian-azimuth-v1@3f1c2a9b7e04";
        String altBase           = SyncIds.baseName(altManifestSyncId); // "meridian-azimuth-v1"
        CampaignSyncProcessor.ManifestInfo altManifest =
                makeManifest(altManifestSyncId, new HashSet<>(Arrays.asList(1, 2, 3)));

        // altSchemeSyncId: what planForCar gives when the manifest is altManifest
        String altSchemeSyncId;
        {
            CampaignSyncProcessor.CampaignSyncSink scratch =
                    new CampaignSyncProcessor.CampaignSyncSink("t", "b", "us-east-2", "", "");
            List<Map<String, AttributeValue>> rows = Collections.singletonList(
                    campaignRow(CAMPAIGN_ID, CAMPAIGN_NAME, "vehicle:" + VIN));
            altSchemeSyncId = scratch.planForCar(VIN, rows, altManifest).outcomes.get(0).syncId;
        }
        String baselineSchemeSyncId = schemeSyncIdFor(CAMPAIGN_NAME);
        assertNotEquals("scheme IDs for different manifests must differ (sanity check)",
                baselineSchemeSyncId, altSchemeSyncId);

        // all row: top-level syncId = baseline; syncIdByManifest.meridian-azimuth-v1 = alt
        Map<String, AttributeValue> allRow = campaignRow(CAMPAIGN_ID, CAMPAIGN_NAME, "all");
        allRow.put("syncId", AttributeValue.fromS(baselineSchemeSyncId));
        Map<String, AttributeValue> bmapEntry = new LinkedHashMap<>();
        bmapEntry.put("syncId", AttributeValue.fromS(altSchemeSyncId));
        bmapEntry.put("since",  AttributeValue.fromN("1000000"));
        allRow.put("syncIdByManifest", AttributeValue.fromM(
                Collections.singletonMap(altBase, AttributeValue.fromM(bmapEntry))));

        long storedSince = 777_000L;
        StatusTableDdb statusDdb = new StatusTableDdb();
        Map<String, AttributeValue> statusItem = new LinkedHashMap<>();
        statusItem.put("vehicleId",    AttributeValue.fromS(VIN));
        statusItem.put("sk",           AttributeValue.fromS("CAMPAIGN#" + CAMPAIGN_ID));
        statusItem.put("syncStatus",   AttributeValue.fromS("MISSING"));
        statusItem.put("carSyncSince", AttributeValue.fromN(Long.toString(storedSince)));
        statusDdb.putStatusItem(VIN, "CAMPAIGN#" + CAMPAIGN_ID, statusItem);

        long[] clock = {2_000_000L};
        RecordingSink rec = new RecordingSink();
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, Collections.singletonList(allRow), altManifest);
        set(sink, "ddb", statusDdb);
        set(sink, "vehicleCampaignStatusTable", "test-status");

        // Invoke 1: publish; invoke 2: check-in without the scheme (stays MISSING)
        sink.invoke(checkinNoData(VIN), null);
        sink.invoke(checkinWithDocs(VIN), null); // empty docs → scheme not in checkin → MISSING

        assertFalse("at least one writeCarStatus call expected", rec.carStatusCalls.isEmpty());
        CheckinReconciler.CarState last = rec.carStatusCalls.get(rec.carStatusCalls.size() - 1);
        assertEquals("D7: per-manifest syncId match must seed counter at 3 → stays MISSING",
                CheckinReconciler.Status.MISSING, last.status);
        assertEquals("carSyncSince must be preserved from status table",
                storedSince, last.carSyncSince);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // FG8.4b MUST 2: readStatusItem throws → reconcileCheckin skips row;
    // next check-in (DDB succeeds) → MISSING with stored carSyncSince.
    //
    // Mutant: catch the exception and return empty (old swallow behaviour) →
    // invoke 2 produces a writeCarStatus (treating empty as first observation)
    // → assertEquals(0, rec.carStatusCalls.size()) FAILS.
    // ─────────────────────────────────────────────────────────────────────────

    private static class ThrowsOnceThenStatusDdb extends StatusTableDdb {
        private boolean thrown = false;

        @Override
        public software.amazon.awssdk.services.dynamodb.model.GetItemResponse getItem(
                software.amazon.awssdk.services.dynamodb.model.GetItemRequest req) {
            // Throw only on the first GetItem call (the status-table seed lookup).
            if (!thrown) {
                thrown = true;
                throw software.amazon.awssdk.services.dynamodb.model.DynamoDbException.builder()
                        .message("simulated DDB failure for FG8.4b MUST 2").build();
            }
            return super.getItem(req);
        }
    }

    @Test
    public void seedError_skipsRow_thenMissingOnSuccessfulRead() throws Exception {
        long storedSince = 555_000L;
        String schemeSyncId = schemeSyncIdFor(CAMPAIGN_NAME);

        // all row with top-level syncId so D7 fires on the successful invoke
        Map<String, AttributeValue> allRow = campaignRow(CAMPAIGN_ID, CAMPAIGN_NAME, "all");
        putManifestSyncId(allRow, BASE_NAME, schemeSyncId);  // retire D4: all rows carry only syncIdByManifest

        ThrowsOnceThenStatusDdb ddb = new ThrowsOnceThenStatusDdb();
        Map<String, AttributeValue> statusItem = new LinkedHashMap<>();
        statusItem.put("vehicleId",    AttributeValue.fromS(VIN));
        statusItem.put("sk",           AttributeValue.fromS("CAMPAIGN#" + CAMPAIGN_ID));
        statusItem.put("syncStatus",   AttributeValue.fromS("MISSING"));
        statusItem.put("carSyncSince", AttributeValue.fromN(Long.toString(storedSince)));
        ddb.putStatusItem(VIN, "CAMPAIGN#" + CAMPAIGN_ID, statusItem);

        long[] clock = {2_000_000L};
        RecordingSink rec = new RecordingSink();
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, Collections.singletonList(allRow), defaultManifest());
        set(sink, "ddb", ddb);
        set(sink, "vehicleCampaignStatusTable", "test-status");

        // Invoke 1: publish (needsSync=true)
        sink.invoke(checkinNoData(VIN), null);
        // Invoke 2: check-in; GetItem throws → seed exception → row skipped → no writeCarStatus
        sink.invoke(checkinWithDocs(VIN), null);
        assertEquals("seed error must skip the row: no writeCarStatus", 0, rec.carStatusCalls.size());
        // Invoke 3: check-in; GetItem succeeds → seeds MISSING → D7 seedCount=3 → stays MISSING
        clock[0] += 1000L;
        sink.invoke(checkinWithDocs(VIN), null);
        assertFalse("invoke 3 must produce a writeCarStatus", rec.carStatusCalls.isEmpty());
        CheckinReconciler.CarState last = rec.carStatusCalls.get(rec.carStatusCalls.size() - 1);
        assertEquals("after seed-error skip, next check-in must be MISSING",
                CheckinReconciler.Status.MISSING, last.status);
        assertEquals("carSyncSince must be the value from the status table",
                storedSince, last.carSyncSince);
    }

    /**
     * A row whose counter and state are already in memory is not seeded again: an `all`-row seed is a status-table
     * GetItem, and a GetItem on every check-in for every row would be steady-state load the design doesn't have.
     * Mutant caught: seed unconditionally on every check-in.
     */
    @Test
    public void seed_onlyOnFirstObservation_noStatusReadOnLaterCheckins() throws Exception {
        long[] clock = {2_000_000L};
        RecordingSink rec = new RecordingSink();
        Map<String, AttributeValue> allRow = campaignRow(CAMPAIGN_ID, CAMPAIGN_NAME, "all");
        putManifestSyncId(allRow, BASE_NAME, schemeSyncIdFor(CAMPAIGN_NAME));  // retire D4: all rows carry only syncIdByManifest

        StatusTableDdb ddb = new StatusTableDdb();
        Map<String, AttributeValue> statusItem = new LinkedHashMap<>();
        statusItem.put("vehicleId",    AttributeValue.fromS(VIN));
        statusItem.put("sk",           AttributeValue.fromS("CAMPAIGN#" + CAMPAIGN_ID));
        statusItem.put("syncStatus",   AttributeValue.fromS("MISSING"));
        statusItem.put("carSyncSince", AttributeValue.fromN("777000"));
        ddb.putStatusItem(VIN, "CAMPAIGN#" + CAMPAIGN_ID, statusItem);

        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, Collections.singletonList(allRow), defaultManifest());
        set(sink, "ddb", ddb);
        set(sink, "vehicleCampaignStatusTable", "test-status");

        sink.invoke(checkinNoData(VIN), null);   // publish
        sink.invoke(checkinWithDocs(VIN), null); // first reconcile: seeds from the status table
        assertEquals("first observation reads the status item once", 1, ddb.statusGetItems);
        assertFalse("first reconcile writes", rec.carStatusCalls.isEmpty());

        clock[0] += 1000L;
        sink.invoke(checkinWithDocs(VIN), null);
        clock[0] += 1000L;
        sink.invoke(checkinWithDocs(VIN), null);
        assertEquals("later check-ins must not read the status item again", 1, ddb.statusGetItems);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Fix Group 4 (spec 2026-12-23-campaign-schedule): an expired row the car dropped reads EXPIRED, not MISSING.
    // Mutants caught: the call site passing Long.MAX_VALUE again (expired_* fail); the reconciler's EXPIRED branch
    // dropped (expired_* fail); `now > expiry` instead of `>=` (expired_atExactExpiry fails).
    // ─────────────────────────────────────────────────────────────────────────

    /** A vehicle row with {@code expiryTime} in epoch seconds. */
    private static Map<String, AttributeValue> scheduledRow(long expiryS) {
        Map<String, AttributeValue> r = campaignRow(CAMPAIGN_ID, CAMPAIGN_NAME, "vehicle:" + VIN);
        r.put("expiryTime", AttributeValue.fromN(String.valueOf(expiryS)));
        return r;
    }

    private static String schemeSyncIdForRow(Map<String, AttributeValue> r) {
        return new CampaignSyncProcessor.CampaignSyncSink("t", "b", "us-east-2", "", "")
                .planForCar(VIN, Collections.singletonList(r), defaultManifest()).outcomes.get(0).syncId;
    }

    private CheckinReconciler.CarState lastStatusAfterAbsentCheckins(Map<String, AttributeValue> r, long startMs,
                                                                      int checkins) throws Exception {
        long[] clock = {startMs};
        RecordingSink rec = new RecordingSink();
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, Collections.singletonList(r), defaultManifest());
        sink.invoke(checkinNoData(VIN), null);
        for (int i = 0; i < checkins; i++) {
            clock[0] += 1000L;
            sink.invoke(checkinWithDocs(VIN, SYNC_ID), null); // manifest held, scheme absent
        }
        assertFalse(rec.carStatusCalls.isEmpty());
        return rec.carStatusCalls.get(rec.carStatusCalls.size() - 1);
    }

    @Test
    public void expired_absentScheme_readsExpiredNotMissing() throws Exception {
        // Expiry 500 s; the clock is past it. Five check-ins without the scheme would be MISSING for a running row.
        CheckinReconciler.CarState st = lastStatusAfterAbsentCheckins(scheduledRow(500L), 1_000_000L, 5);
        assertEquals(CheckinReconciler.Status.EXPIRED, st.status);
        assertNull(st.carSyncId);
        assertEquals(CheckinReconciler.EXPIRED_REASON, st.syncReason);
    }

    @Test
    public void healthyThenExpiry_readsExpiredStopped() throws Exception {
        // The live-check path: the car held the scheme, then dropped it at expiry.
        Map<String, AttributeValue> r = scheduledRow(1_005L);
        String schemeSyncId = schemeSyncIdForRow(r);
        long[] clock = {1_000_000L};
        RecordingSink rec = new RecordingSink();
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, Collections.singletonList(r), defaultManifest());
        sink.invoke(checkinNoData(VIN), null);
        sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);
        assertEquals(CheckinReconciler.Status.HEALTHY, rec.carStatusCalls.get(rec.carStatusCalls.size() - 1).status);
        clock[0] = 1_010_000L;
        sink.invoke(checkinWithDocs(VIN, SYNC_ID), null);
        CheckinReconciler.CarState st = rec.carStatusCalls.get(rec.carStatusCalls.size() - 1);
        assertEquals(CheckinReconciler.Status.EXPIRED, st.status);
        assertEquals(CheckinReconciler.EXPIRED_REASON, st.syncReason);
    }

    @Test
    public void expired_atExactExpiry_readsExpired() throws Exception {
        // The first reconcile runs at 1_001_000 ms: expiry exactly then.
        CheckinReconciler.CarState st = lastStatusAfterAbsentCheckins(scheduledRow(1_001L), 1_000_000L, 1);
        assertEquals(CheckinReconciler.Status.EXPIRED, st.status);
    }

    @Test
    public void notYetExpired_absentScheme_staysMissing() throws Exception {
        CheckinReconciler.CarState st = lastStatusAfterAbsentCheckins(scheduledRow(1_900_000_000L), 1_000_000L, 5);
        assertEquals(CheckinReconciler.Status.MISSING, st.status);
    }

    @Test
    public void expired_carStillHoldsScheme_readsHealthy() throws Exception {
        // Clock skew: the car's clock is behind ours and it still holds the scheme. That is the truth: HEALTHY.
        Map<String, AttributeValue> r = scheduledRow(500L);
        String schemeSyncId = schemeSyncIdForRow(r);
        long[] clock = {1_000_000L};
        RecordingSink rec = new RecordingSink();
        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, Collections.singletonList(r), defaultManifest());
        sink.invoke(checkinNoData(VIN), null);
        sink.invoke(checkinWithDocs(VIN, schemeSyncId, SYNC_ID), null);
        assertEquals(CheckinReconciler.Status.HEALTHY, rec.carStatusCalls.get(rec.carStatusCalls.size() - 1).status);
    }

    @Test
    public void invalidSchedule_rowIsNotSent_andOtherRowsStillGetAStatus() throws Exception {
        // Review FG4-1 W2: the call site reads the expiry with scheduleMs, which throws for a bad stored time. That
        // row is NOT_SENT (SCHEDULE_INVALID); the throw must not end the car's reconcile loop for the other rows.
        Map<String, AttributeValue> bad = campaignRow("c-bad", "bad-schedule", "vehicle:" + VIN);
        bad.put("expiryTime", AttributeValue.fromS("2027-01-01T00:00:00Z"));
        Map<String, AttributeValue> good = campaignRow("c-good", "good-row", "vehicle:" + VIN);
        long[] clock = {1_000_000L};
        RecordingSink rec = new RecordingSink();
        CampaignSyncProcessor.CampaignSyncSink sink = buildSink(rec, clock, Arrays.asList(bad, good), defaultManifest());
        sink.invoke(checkinNoData(VIN), null);
        sink.invoke(checkinWithDocs(VIN, SYNC_ID), null);
        Map<String, CheckinReconciler.Status> byRow = new HashMap<>();
        Map<String, String> reasonByRow = new HashMap<>();
        for (int i = 0; i < rec.carStatusCalls.size(); i++) {
            byRow.put(rec.carStatusRowIds.get(i), rec.carStatusCalls.get(i).status);
            reasonByRow.put(rec.carStatusRowIds.get(i), rec.carStatusCalls.get(i).syncReason);
        }
        assertEquals(CheckinReconciler.Status.NOT_SENT, byRow.get("c-bad"));
        assertTrue(reasonByRow.get("c-bad"), reasonByRow.get("c-bad").startsWith("INVALID: SCHEDULE_INVALID"));
        assertEquals(CheckinReconciler.Status.PENDING, byRow.get("c-good"));
    }

    @Test
    public void restart_fromStoredExpired_staysExpiredAndKeepsSince() throws Exception {
        // Review FG4-1 S1: after a restart the stored EXPIRED status seeds the state; it is not reset through PENDING.
        long[] clock = {2_000_000L};
        RecordingSink rec = new RecordingSink();
        Map<String, AttributeValue> allRow = campaignRow(CAMPAIGN_ID, CAMPAIGN_NAME, "all");
        allRow.put("expiryTime", AttributeValue.fromN("500"));
        putManifestSyncId(allRow, BASE_NAME, schemeSyncIdForRow(allRow));

        StatusTableDdb ddb = new StatusTableDdb();
        Map<String, AttributeValue> statusItem = new LinkedHashMap<>();
        statusItem.put("vehicleId",    AttributeValue.fromS(VIN));
        statusItem.put("sk",           AttributeValue.fromS("CAMPAIGN#" + CAMPAIGN_ID));
        statusItem.put("syncStatus",   AttributeValue.fromS("EXPIRED"));
        statusItem.put("syncReason",   AttributeValue.fromS(CheckinReconciler.EXPIRED_REASON));
        statusItem.put("carSyncSince", AttributeValue.fromN("555000"));
        ddb.putStatusItem(VIN, "CAMPAIGN#" + CAMPAIGN_ID, statusItem);

        CampaignSyncProcessor.CampaignSyncSink sink =
                buildSink(rec, clock, Collections.singletonList(allRow), defaultManifest());
        set(sink, "ddb", ddb);
        set(sink, "vehicleCampaignStatusTable", "test-status");
        sink.invoke(checkinNoData(VIN), null);
        sink.invoke(checkinWithDocs(VIN, SYNC_ID), null);
        assertFalse(rec.carStatusCalls.isEmpty());
        CheckinReconciler.CarState st = rec.carStatusCalls.get(rec.carStatusCalls.size() - 1);
        assertEquals(CheckinReconciler.Status.EXPIRED, st.status);
        assertEquals(555_000L, st.carSyncSince);
        // Review FG4-3 W2: the reason after a restart is the EXPIRED reason.
        assertEquals(CheckinReconciler.EXPIRED_REASON, st.syncReason);
    }
}
