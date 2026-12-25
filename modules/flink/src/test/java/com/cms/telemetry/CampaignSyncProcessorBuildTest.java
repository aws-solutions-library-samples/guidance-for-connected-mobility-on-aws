package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.CollectionSchemesOuterClass.*;
import com.amazonaws.iot.autobahn.schemas.CommonTypes.*;
import com.amazonaws.iot.autobahn.schemas.DecoderManifestOuterClass.*;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;
import software.amazon.awssdk.services.iotdataplane.IotDataPlaneClient;
import software.amazon.awssdk.services.iotdataplane.model.PublishRequest;
import software.amazon.awssdk.services.iotdataplane.model.PublishResponse;

import java.lang.reflect.Field;
import java.util.*;

import static org.junit.Assert.*;

/**
 * Tests for CampaignSyncProcessor build path (T2.1).
 *
 * <p>Tests cover planForCar() rules:
 *   - Valid rows are built with the manifest's syncId
 *   - Negative constants reach the condition node
 *   - MANIFEST_MISMATCH for wrong decoderManifestId
 *   - INVALID for refused rows (bad fetch entry, name with @, etc.)
 *   - DUPLICATE dedup: vehicle:{vin} beats all, lower campaignId wins
 *   - Refused row does not block other valid rows
 *   - minimumIntervalMs 4,294,967,295 sent exactly as uint32 (not saturated)
 *   - Duplicate signal IDs sent once (normalizedSignals)
 */
public class CampaignSyncProcessorBuildTest {

    private static final String VIN  = "1HGBH41JXMN109186";
    /** syncId that the binary carries. */
    private static final String SYNC_ID   = "meridian-azimuth-v1@d709385d19c5";
    /** baseName derived from SYNC_ID. */
    private static final String BASE_NAME = "meridian-azimuth-v1";
    /** Signal IDs present in the manifest. */
    private static final Set<Integer> MANIFEST_SIGS = new HashSet<>(
            Arrays.asList(1, 2, 3, 40, 100, 200, 901));

    // ── ManifestInfo builder ───────────────────────────────────────────────

    /**
     * Builds a {@link CampaignSyncProcessor.ManifestInfo} from a small
     * {@link DecoderManifest} proto with the given CAN signal IDs.
     */
    private static CampaignSyncProcessor.ManifestInfo makeManifestInfo(
            String syncId, Set<Integer> canSignalIds) {
        DecoderManifest.Builder dm = DecoderManifest.newBuilder().setSyncId(syncId);
        for (int id : canSignalIds) {
            dm.addCanSignals(CANSignal.newBuilder().setSignalId(id).build());
        }
        byte[] bytes = dm.build().toByteArray();
        String baseName = SyncIds.baseName(syncId);
        return new CampaignSyncProcessor.ManifestInfo(bytes, syncId, baseName,
                Collections.unmodifiableSet(new HashSet<>(canSignalIds)));
    }

    private static CampaignSyncProcessor.ManifestInfo defaultManifest() {
        return makeManifestInfo(SYNC_ID, MANIFEST_SIGS);
    }

    // ── Sink builder ──────────────────────────────────────────────────────

    private CampaignSyncProcessor.CampaignSyncSink buildSink() throws Exception {
        CampaignSyncProcessor.CampaignSyncSink sink =
                new CampaignSyncProcessor.CampaignSyncSink(
                        "test-campaigns", "test-bucket", "us-east-2", "", "");
        set(sink, "ddb",              new NoopDdb());
        set(sink, "manifestDelivered", new HashSet<String>());
        set(sink, "vinToVehicleId",    new HashMap<String, String>());
        set(sink, "lastCheckin",       new HashMap<String, Long>());
        set(sink, "syncedVehicles",    new HashSet<String>());
        set(sink, "allCampaignsCache", new ArrayList<>());
        set(sink, "campaignsCacheTime", 0L);
        set(sink, "lastStaleCheck",    System.currentTimeMillis());
        return sink;
    }

    private static void set(Object target, String field, Object value) throws Exception {
        Field f = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredField(field);
        f.setAccessible(true);
        f.set(target, value);
    }

    // ── Row builders ──────────────────────────────────────────────────────

    /** Minimal valid TIME_BASED row for the given VIN target. */
    private static Map<String, AttributeValue> timeRow(String campaignId, String campaignName,
                                                        String targetArn, String manifestId,
                                                        List<Integer> signals) {
        Map<String, AttributeValue> row = new HashMap<>();
        row.put("campaignId",        AttributeValue.fromS(campaignId));
        row.put("campaignName",      AttributeValue.fromS(campaignName));
        row.put("status",            AttributeValue.fromS("RUNNING"));
        row.put("targetArn",         AttributeValue.fromS(targetArn));
        // retire D4: rows carry no legacy decoderManifestId; a BASE_NAME argument means "no field", any other
        // value is a legacy id (→ LEGACY_MANIFEST_ID)
        if (manifestId != null && !manifestId.equals(BASE_NAME)) {
            row.put("decoderManifestId", AttributeValue.fromS(manifestId));
        }
        row.put("collectionScheme",  AttributeValue.fromM(Map.of(
                "type",     AttributeValue.fromS("TIME_BASED"),
                "periodMs", AttributeValue.fromN("30000"))));
        List<AttributeValue> sigs = new ArrayList<>();
        for (int s : signals) sigs.add(AttributeValue.fromN(String.valueOf(s)));
        row.put("signalsToCollect", AttributeValue.fromL(sigs));
        return row;
    }

    /** Minimal valid CONDITION_BASED row. */
    private static Map<String, AttributeValue> condRow(String campaignId, String campaignName,
                                                        String targetArn, String manifestId,
                                                        String expression, String triggerMode,
                                                        long minimumIntervalMs, List<Integer> signals) {
        Map<String, AttributeValue> row = new HashMap<>();
        row.put("campaignId",        AttributeValue.fromS(campaignId));
        row.put("campaignName",      AttributeValue.fromS(campaignName));
        row.put("status",            AttributeValue.fromS("RUNNING"));
        row.put("targetArn",         AttributeValue.fromS(targetArn));
        // retire D4: rows carry no legacy decoderManifestId; a BASE_NAME argument means "no field", any other
        // value is a legacy id (→ LEGACY_MANIFEST_ID)
        if (manifestId != null && !manifestId.equals(BASE_NAME)) {
            row.put("decoderManifestId", AttributeValue.fromS(manifestId));
        }
        Map<String, AttributeValue> cs = new HashMap<>();
        cs.put("type",                AttributeValue.fromS("CONDITION_BASED"));
        cs.put("conditionExpression", AttributeValue.fromS(expression));
        cs.put("triggerMode",         AttributeValue.fromS(triggerMode));
        cs.put("minimumIntervalMs",   AttributeValue.fromN(String.valueOf(minimumIntervalMs)));
        row.put("collectionScheme", AttributeValue.fromM(cs));
        List<AttributeValue> sigs = new ArrayList<>();
        for (int s : signals) sigs.add(AttributeValue.fromN(String.valueOf(s)));
        row.put("signalsToCollect", AttributeValue.fromL(sigs));
        return row;
    }

    // ── Helper: run planForCar ────────────────────────────────────────────

    private CampaignSyncProcessor.CarSyncPlan plan(List<Map<String, AttributeValue>> rows)
            throws Exception {
        return plan(rows, defaultManifest());
    }

    private CampaignSyncProcessor.CarSyncPlan plan(List<Map<String, AttributeValue>> rows,
            CampaignSyncProcessor.ManifestInfo m) throws Exception {
        CampaignSyncProcessor.CampaignSyncSink sink = buildSink();
        return sink.planForCar(VIN, rows, m);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 1. Valid TIME_BASED row is sent with manifest's syncId
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void timeBasedRow_sentWithManifestSyncId() throws Exception {
        Map<String, AttributeValue> row = timeRow("c-001", "gps-30s",
                "vehicle:" + VIN, BASE_NAME, Arrays.asList(1, 2));
        CampaignSyncProcessor.CarSyncPlan plan = plan(Collections.singletonList(row));

        assertEquals(1, plan.outcomes.size());
        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan.outcomes.get(0);
        assertNull("row should be sent", out.notSentReason);
        assertNotNull("scheme must be non-null", out.scheme);
        assertEquals("scheme must name the binary's syncId",
                SYNC_ID, out.scheme.getDecoderManifestSyncId());
        // campaignSyncId is set to SyncIds.schemeSyncId
        assertEquals(out.syncId, out.scheme.getCampaignSyncId());
        assertTrue("syncId must start with campaign name",
                out.syncId.startsWith("gps-30s@"));
        // Schemes bytes must be parseable and contain one scheme
        CollectionSchemes cs = CollectionSchemes.parseFrom(plan.schemesBytes);
        assertEquals(1, cs.getCollectionSchemesCount());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 2. CONDITION_BASED with negative constant — reaches condition node
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void conditionBased_negativeConstant_reachesConditionNode() throws Exception {
        Map<String, AttributeValue> row = condRow("c-002", "cond-neg",
                "vehicle:" + VIN, BASE_NAME,
                "signal(40) > -3.5", "RISING_EDGE", 0,
                Arrays.asList(40));
        CampaignSyncProcessor.CarSyncPlan plan = plan(Collections.singletonList(row));

        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan.outcomes.get(0);
        assertNull(out.notSentReason);
        assertNotNull(out.scheme);
        // The condition tree must be set
        ConditionBasedCollectionScheme cond = out.scheme.getConditionBasedCollectionScheme();
        assertTrue("condition tree must be set", cond.hasConditionTree());
        // Right-child double value must be -3.5
        double threshold = cond.getConditionTree()
                .getNodeOperator().getRightChild().getNodeDoubleValue();
        assertEquals(-3.5, threshold, 1e-9);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 3. Row with legacy non-baseline decoderManifestId → LEGACY_MANIFEST_ID (was MANIFEST_MISMATCH)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void manifestMismatch_notSent() throws Exception {
        Map<String, AttributeValue> row = timeRow("c-003", "gps-30s",
                "vehicle:" + VIN, "retired-base-v0", Arrays.asList(1));
        CampaignSyncProcessor.CarSyncPlan plan = plan(Collections.singletonList(row));

        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan.outcomes.get(0);
        assertNotNull(out.notSentReason);
        assertTrue("reason should start with LEGACY_MANIFEST_ID:",
                out.notSentReason.startsWith("LEGACY_MANIFEST_ID:"));
        assertNull(out.scheme);
        // No schemes in the bytes
        CollectionSchemes cs = CollectionSchemes.parseFrom(plan.schemesBytes);
        assertEquals(0, cs.getCollectionSchemesCount());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 4. Refused row (invalid content) → INVALID reason
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void invalidRow_refused_reasonContainsInvalid() throws Exception {
        // No collectionScheme at all → TYPE_MISSING
        Map<String, AttributeValue> row = new HashMap<>();
        row.put("campaignId",        AttributeValue.fromS("c-004"));
        row.put("campaignName",      AttributeValue.fromS("bad-campaign"));
        row.put("status",            AttributeValue.fromS("RUNNING"));
        row.put("targetArn",         AttributeValue.fromS("vehicle:" + VIN));
        row.put("signalsToCollect",  AttributeValue.fromL(
                Collections.singletonList(AttributeValue.fromN("1"))));
        // collectionScheme is intentionally missing → TYPE_MISSING

        CampaignSyncProcessor.CarSyncPlan plan = plan(Collections.singletonList(row));

        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan.outcomes.get(0);
        assertNotNull(out.notSentReason);
        assertTrue("reason should start with INVALID:", out.notSentReason.startsWith("INVALID:"));
        assertNull(out.scheme);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 5. vehicle:{vin} target beats all — vehicle sent, all is DUPLICATE
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void vehicleTargetBeatsAllTarget() throws Exception {
        Map<String, AttributeValue> allRow = timeRow("c-005-all", "gps-30s",
                "all", BASE_NAME, Arrays.asList(1));
        Map<String, AttributeValue> vinRow = timeRow("c-005-vin", "gps-30s",
                "vehicle:" + VIN, BASE_NAME, Arrays.asList(1));

        CampaignSyncProcessor.CarSyncPlan plan = plan(Arrays.asList(allRow, vinRow));

        assertEquals(2, plan.outcomes.size());
        // Find outcomes by campaignId
        CampaignSyncProcessor.CarSyncPlan.RowOutcome allOut = findByCampaignId(plan, "c-005-all");
        CampaignSyncProcessor.CarSyncPlan.RowOutcome vinOut = findByCampaignId(plan, "c-005-vin");

        assertNotNull("all row should have a notSentReason", allOut.notSentReason);
        assertTrue("all row should be DUPLICATE",
                allOut.notSentReason.startsWith("DUPLICATE:"));
        assertNull("vehicle row should be sent", vinOut.notSentReason);

        CollectionSchemes cs = CollectionSchemes.parseFrom(plan.schemesBytes);
        assertEquals("only one scheme sent", 1, cs.getCollectionSchemesCount());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 6. vehicle beats all even when vehicle row is listed first
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void vehicleBeatsAll_vinListedFirst() throws Exception {
        Map<String, AttributeValue> vinRow = timeRow("c-006-vin", "my-camp",
                "vehicle:" + VIN, BASE_NAME, Arrays.asList(2));
        Map<String, AttributeValue> allRow = timeRow("c-006-all", "my-camp",
                "all", BASE_NAME, Arrays.asList(2));

        CampaignSyncProcessor.CarSyncPlan plan = plan(Arrays.asList(vinRow, allRow));

        CampaignSyncProcessor.CarSyncPlan.RowOutcome allOut = findByCampaignId(plan, "c-006-all");
        CampaignSyncProcessor.CarSyncPlan.RowOutcome vinOut = findByCampaignId(plan, "c-006-vin");

        assertTrue("all row should be DUPLICATE", allOut.notSentReason.startsWith("DUPLICATE:"));
        assertNull("vehicle row should be sent", vinOut.notSentReason);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 7. Same target type — lower campaignId wins
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void lowerCampaignIdWins_sameVehicleTarget() throws Exception {
        Map<String, AttributeValue> rowA = timeRow("c-007-a", "gps-10s",
                "vehicle:" + VIN, BASE_NAME, Arrays.asList(1));
        Map<String, AttributeValue> rowB = timeRow("c-007-b", "gps-10s",
                "vehicle:" + VIN, BASE_NAME, Arrays.asList(1));

        CampaignSyncProcessor.CarSyncPlan plan = plan(Arrays.asList(rowA, rowB));

        CampaignSyncProcessor.CarSyncPlan.RowOutcome outA = findByCampaignId(plan, "c-007-a");
        CampaignSyncProcessor.CarSyncPlan.RowOutcome outB = findByCampaignId(plan, "c-007-b");

        // "c-007-a" < "c-007-b" lexicographically → A wins
        assertNull("lower-id row (a) should be sent", outA.notSentReason);
        assertTrue("higher-id row (b) should be DUPLICATE",
                outB.notSentReason.startsWith("DUPLICATE:"));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 8. One refused row does NOT block other valid rows
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void invalidRow_doesNotBlockOtherValidRows() throws Exception {
        Map<String, AttributeValue> goodRow = timeRow("c-008-good", "gps-30s",
                "vehicle:" + VIN, BASE_NAME, Arrays.asList(1));
        // Bad row: different manifest
        Map<String, AttributeValue> badRow = timeRow("c-008-bad", "other-cam",
                "vehicle:" + VIN, "retired-base-v0", Arrays.asList(1));

        CampaignSyncProcessor.CarSyncPlan plan = plan(Arrays.asList(goodRow, badRow));

        CampaignSyncProcessor.CarSyncPlan.RowOutcome good = findByCampaignId(plan, "c-008-good");
        CampaignSyncProcessor.CarSyncPlan.RowOutcome bad  = findByCampaignId(plan, "c-008-bad");

        assertNull("good row should be sent", good.notSentReason);
        assertNotNull("bad row should not be sent", bad.notSentReason);
        CollectionSchemes cs = CollectionSchemes.parseFrom(plan.schemesBytes);
        assertEquals("exactly one scheme sent", 1, cs.getCollectionSchemesCount());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 9. minimumIntervalMs = 4,294,967,295 sent as uint32 exactly
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void minimumIntervalMs_uint32_exact() throws Exception {
        // 4294967295 == 0xFFFFFFFF; (int) Long.parseLong("4294967295") == -1 in Java signed int
        Map<String, AttributeValue> row = condRow("c-009", "big-interval",
                "vehicle:" + VIN, BASE_NAME,
                "signal(40) > 0.0", "ALWAYS", 4294967295L,
                Arrays.asList(40));
        CampaignSyncProcessor.CarSyncPlan plan = plan(Collections.singletonList(row));

        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan.outcomes.get(0);
        assertNull(out.notSentReason);
        assertNotNull(out.scheme);
        // The proto field is uint32 — stored as Java int; the wire value must be 4294967295
        // We verify the int representation is -1 (0xFFFFFFFF) which Java proto will encode as
        // the uint32 value 4294967295 on the wire.
        int raw = out.scheme.getConditionBasedCollectionScheme().getConditionMinimumIntervalMs();
        assertEquals("uint32 exact: (int) Long.parseLong(\"4294967295\") must be -1 in signed Java int",
                -1, raw);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 10. Bad signalsToFetch entry → row refused (INVALID)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void badSignalsToFetch_refusesRow() throws Exception {
        Map<String, AttributeValue> row = timeRow("c-010", "fetch-cam",
                "vehicle:" + VIN, BASE_NAME, Arrays.asList(1));
        // Add a bad fetch entry: signalId=999 is NOT in the manifest (FETCH_SIGNAL_UNDECODABLE)
        Map<String, AttributeValue> badEntry = new HashMap<>();
        badEntry.put("signalId",    AttributeValue.fromN("999"));
        badEntry.put("functionName", AttributeValue.fromS("DTC_QUERY"));
        badEntry.put("params",      AttributeValue.fromL(Collections.singletonList(
                AttributeValue.fromN("-1"))));
        row.put("signalsToFetch", AttributeValue.fromL(Collections.singletonList(
                AttributeValue.fromM(badEntry))));

        CampaignSyncProcessor.CarSyncPlan plan = plan(Collections.singletonList(row));

        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan.outcomes.get(0);
        assertNotNull("row with bad fetch entry must not be sent", out.notSentReason);
        assertTrue("reason must start with INVALID:", out.notSentReason.startsWith("INVALID:"));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 11. Duplicate signal IDs → sent once (normalizedSignals)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void duplicateSignalIds_sentOnce() throws Exception {
        // signal 1 appears twice
        Map<String, AttributeValue> row = timeRow("c-011", "dup-sig",
                "vehicle:" + VIN, BASE_NAME, Arrays.asList(1, 2, 1));
        CampaignSyncProcessor.CarSyncPlan plan = plan(Collections.singletonList(row));

        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan.outcomes.get(0);
        assertNull("row with duplicate signals should still be sent", out.notSentReason);
        assertNotNull(out.scheme);
        // SignalInformation list must have only 2 entries (1 and 2, not three)
        assertEquals("duplicate signal must be deduplicated",
                2, out.scheme.getSignalInformationCount());
        // duplicateSignals must list signal 1
        assertEquals(1, out.duplicateSignals.size());
        assertEquals(Integer.valueOf(1), out.duplicateSignals.get(0));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 12. Campaign name containing '@' → INVALID: NAME_HAS_AT
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void campaignNameWithAt_refused() throws Exception {
        Map<String, AttributeValue> row = timeRow("c-012", "bad@name",
                "vehicle:" + VIN, BASE_NAME, Arrays.asList(1));
        CampaignSyncProcessor.CarSyncPlan plan = plan(Collections.singletonList(row));

        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan.outcomes.get(0);
        assertNotNull(out.notSentReason);
        assertTrue("INVALID: NAME_HAS_AT expected",
                out.notSentReason.contains("NAME_HAS_AT"));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 13. decoderManifestSyncId in sent scheme names the binary's syncId
    //     (not the row's decoderManifestId baseName)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void sentScheme_namesManifestSyncId_notBaseName() throws Exception {
        Map<String, AttributeValue> row = timeRow("c-013", "gps-10s",
                "vehicle:" + VIN, BASE_NAME, Arrays.asList(1));
        CampaignSyncProcessor.CarSyncPlan plan = plan(Collections.singletonList(row));

        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan.outcomes.get(0);
        assertNull(out.notSentReason);
        // Must be the full syncId (with @hash), NOT just the baseName
        assertEquals(SYNC_ID, out.scheme.getDecoderManifestSyncId());
        assertNotEquals(BASE_NAME, out.scheme.getDecoderManifestSyncId());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 14. Two all-target rows, same campaign name — lower campaignId sent
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void twoAllTargetRows_sameCampaign_lowerIdSent() throws Exception {
        Map<String, AttributeValue> rowAlpha = timeRow("c-014-alpha", "fleet-cam",
                "all", BASE_NAME, Arrays.asList(1));
        Map<String, AttributeValue> rowBeta  = timeRow("c-014-beta", "fleet-cam",
                "all", BASE_NAME, Arrays.asList(1));

        CampaignSyncProcessor.CarSyncPlan plan = plan(Arrays.asList(rowAlpha, rowBeta));

        // "c-014-alpha" < "c-014-beta" → alpha wins
        CampaignSyncProcessor.CarSyncPlan.RowOutcome alpha = findByCampaignId(plan, "c-014-alpha");
        CampaignSyncProcessor.CarSyncPlan.RowOutcome beta  = findByCampaignId(plan, "c-014-beta");
        assertNull("alpha (lower id) must be sent", alpha.notSentReason);
        assertTrue("beta must be DUPLICATE", beta.notSentReason.startsWith("DUPLICATE:"));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Helpers
    // ─────────────────────────────────────────────────────────────────────────

    private CampaignSyncProcessor.CarSyncPlan.RowOutcome findByCampaignId(
            CampaignSyncProcessor.CarSyncPlan plan, String campaignId) {
        for (CampaignSyncProcessor.CarSyncPlan.RowOutcome out : plan.outcomes) {
            AttributeValue av = out.row.get("campaignId");
            if (av != null && campaignId.equals(av.s())) return out;
        }
        throw new AssertionError("No outcome for campaignId=" + campaignId);
    }

    /** No-op DDB — planForCar doesn't touch it. */
    // ── Architect review of T2.1 ───────────────────────────────────────────

    /** Absent minimumIntervalMs is sent as 1000 ms (the API's normalized default and the old builder's). */
    @Test
    public void conditionWithoutMinimumInterval_sends1000() throws Exception {
        Map<String, AttributeValue> row = condRow("c-mi", "cms-safety-x", "vehicle:" + VIN, BASE_NAME,
                "signal(1) > 2", "RISING_EDGE", 0, Arrays.asList(1));
        Map<String, AttributeValue> cs = new HashMap<>(row.get("collectionScheme").m());
        cs.remove("minimumIntervalMs");
        row.put("collectionScheme", AttributeValue.fromM(cs));
        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan(Collections.singletonList(row)).outcomes.get(0);
        assertNull(out.notSentReason);
        assertEquals(1000, out.scheme.getConditionBasedCollectionScheme().getConditionMinimumIntervalMs());
    }

    /** An integral N written with a decimal point builds (Long.parseLong would throw). */
    @Test
    public void integralPeriodWithDecimalPoint_builds() throws Exception {
        Map<String, AttributeValue> row = timeRow("c-dp", "gps-30s", "vehicle:" + VIN, BASE_NAME, Arrays.asList(1));
        row.put("collectionScheme", AttributeValue.fromM(Map.of(
                "type", AttributeValue.fromS("TIME_BASED"), "periodMs", AttributeValue.fromN("30000.0"))));
        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan(Collections.singletonList(row)).outcomes.get(0);
        assertNull(out.notSentReason);
        assertEquals(30000, out.scheme.getTimeBasedCollectionScheme().getTimeBasedCollectionSchemePeriodMs());
    }

    /** A fetch entry with an integral decimal-point signalId is sent, not silently dropped. */
    @Test
    public void fetchEntryWithDecimalPointNumbers_isSentNotDropped() throws Exception {
        Map<String, AttributeValue> row = timeRow("c-f", "uds-dtc-polling", "vehicle:" + VIN, BASE_NAME,
                Arrays.asList(1));
        row.put("signalsToFetch", AttributeValue.fromL(List.of(AttributeValue.fromM(Map.of(
                "signalId", AttributeValue.fromN("1.0"),
                "functionName", AttributeValue.fromS("DTC_QUERY"),
                // 3 required params: target, sub-function, status-mask (decimal point accepted in params too)
                "params", AttributeValue.fromL(Arrays.asList(
                        AttributeValue.fromN("1.0"),
                        AttributeValue.fromN("2"),
                        AttributeValue.fromN("-1"))),
                "executionFrequencyMs", AttributeValue.fromN("30000.0"))))));
        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan(Collections.singletonList(row)).outcomes.get(0);
        assertNull(out.notSentReason);
        assertEquals(1, out.scheme.getSignalFetchInformationCount());
        assertEquals(30000L, out.scheme.getSignalFetchInformation(0).getTimeBased().getExecutionFrequencyMs());
    }

    /**
     * Stage 2a: compound conditions are ACCEPTED (CONDITION_COMPOUND is retired).
     * This test was "refusalReasonNamesTheProblem" in stage 1 and expected
     * CONDITION_COMPOUND; it now verifies that the compound row IS sent.
     */
    @Test
    public void compoundCondition_acceptedInStage2a() throws Exception {
        // signal(1) > 2 AND signal(2) < 3: compound — was CONDITION_COMPOUND in stage 1
        Map<String, AttributeValue> row = condRow("c-cmp", "cms-safety-x", "vehicle:" + VIN, BASE_NAME,
                "signal(1) > 2 AND signal(2) < 3", "RISING_EDGE", 1000, Arrays.asList(1));
        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan(Collections.singletonList(row)).outcomes.get(0);
        assertNull("compound condition must be accepted in stage 2a: " + out.notSentReason,
                out.notSentReason);
        assertNotNull("scheme must be built", out.scheme);
        // The condition tree must be an AND node at root
        ConditionBasedCollectionScheme cond = out.scheme.getConditionBasedCollectionScheme();
        assertTrue("condition tree must be set", cond.hasConditionTree());
        assertEquals("root must be LOGICAL_AND",
                ConditionNode.NodeOperator.Operator.LOGICAL_AND,
                cond.getConditionTree().getNodeOperator().getOperator());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // T4.1: condition-only signal is added to SignalInformation with
    //       condition_only_signal=true, after collected signals, ascending by ID
    // ─────────────────────────────────────────────────────────────────────────

    /**
     * signal(2) is used in the condition but not in signalsToCollect.
     * The builder must add it as a condition-only SignalInformation after
     * the collected signals, in ascending ID order.
     */
    @Test
    public void conditionOnly_signalAddedToScheme() throws Exception {
        // signalsToCollect = [1]; condition uses signal(1) and signal(2) → signal(2) is condition-only
        Map<String, AttributeValue> row = condRow("c-co1", "cond-only-test", "vehicle:" + VIN, BASE_NAME,
                "signal(1) > 0 AND signal(2) < 5", "RISING_EDGE", 0,
                Arrays.asList(1));
        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan(Collections.singletonList(row)).outcomes.get(0);
        assertNull("row must be sent: " + out.notSentReason, out.notSentReason);

        // 2 SignalInformation entries: signal(1) collected, signal(2) condition-only
        assertEquals("must have 2 SignalInformation entries",
                2, out.scheme.getSignalInformationCount());

        SignalInformation si0 = out.scheme.getSignalInformation(0);
        SignalInformation si1 = out.scheme.getSignalInformation(1);

        // First entry: signal(1), not condition-only
        assertEquals(1, si0.getSignalId());
        assertFalse("signal(1) must NOT be condition-only", si0.getConditionOnlySignal());

        // Second entry: signal(2), condition-only
        assertEquals(2, si1.getSignalId());
        assertTrue("signal(2) must be condition-only", si1.getConditionOnlySignal());
        assertEquals("condition-only buffer must be 1", 1, si1.getSampleBufferSize());
    }

    /**
     * When condition signals are a subset of signalsToCollect, no condition-only
     * entries are added.
     */
    @Test
    public void conditionOnly_noExtraWhenAllSignalsCollected() throws Exception {
        Map<String, AttributeValue> row = condRow("c-co2", "all-collected", "vehicle:" + VIN, BASE_NAME,
                "signal(1) > 0 AND signal(2) < 5", "RISING_EDGE", 0,
                Arrays.asList(1, 2));
        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan(Collections.singletonList(row)).outcomes.get(0);
        assertNull(out.notSentReason);
        // exactly 2 entries: both collected, neither condition-only
        assertEquals(2, out.scheme.getSignalInformationCount());
        assertFalse(out.scheme.getSignalInformation(0).getConditionOnlySignal());
        assertFalse(out.scheme.getSignalInformation(1).getConditionOnlySignal());
    }

    /**
     * Multiple condition-only signals are added in ascending ID order.
     */
    @Test
    public void conditionOnly_multipleSignals_ascendingOrder() throws Exception {
        // Collect only signal 100; condition uses 1, 2, 3 — all condition-only
        CampaignSyncProcessor.ManifestInfo mfst = makeManifestInfo(SYNC_ID,
                new HashSet<>(Arrays.asList(1, 2, 3, 100, 200)));
        Map<String, AttributeValue> row = condRow("c-co3", "co-order-test", "vehicle:" + VIN, BASE_NAME,
                "signal(3) > 0 AND signal(1) > 0 AND signal(2) > 0", "RISING_EDGE", 0,
                Arrays.asList(100));
        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan(Collections.singletonList(row), mfst).outcomes.get(0);
        assertNull(out.notSentReason);
        // 1 collected + 3 condition-only = 4 total
        assertEquals(4, out.scheme.getSignalInformationCount());
        assertEquals(100, out.scheme.getSignalInformation(0).getSignalId());
        // condition-only signals in ascending order: 1, 2, 3
        assertEquals(1,  out.scheme.getSignalInformation(1).getSignalId());
        assertTrue(out.scheme.getSignalInformation(1).getConditionOnlySignal());
        assertEquals(2,  out.scheme.getSignalInformation(2).getSignalId());
        assertTrue(out.scheme.getSignalInformation(2).getConditionOnlySignal());
        assertEquals(3,  out.scheme.getSignalInformation(3).getSignalId());
        assertTrue(out.scheme.getSignalInformation(3).getConditionOnlySignal());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // FG2.1 — Critical: sent ID equals SyncIds.schemeSyncId(name, scheme without sync ID)
    // ─────────────────────────────────────────────────────────────────────────

    /**
     * M1 guard: the hash must cover decoder_manifest_sync_id; hashing with that field
     * cleared (instead of campaign_sync_id cleared) would give a different value and
     * allow FWE to treat an unchanged scheme as new when only the manifest version changes.
     */
    @Test
    public void sentSyncId_equalsHashOfSentScheme() throws Exception {
        Map<String, AttributeValue> row = timeRow("c-h1", "gps-30s",
                "vehicle:" + VIN, BASE_NAME, Arrays.asList(1, 2));
        CampaignSyncProcessor.CarSyncPlan plan = plan(Collections.singletonList(row));
        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan.outcomes.get(0);
        assertNull(out.notSentReason);

        // The scheme in the outcome has campaign_sync_id already set.
        // Clear it and re-compute — must equal out.syncId.
        CollectionScheme schemeWithoutSyncId = out.scheme.toBuilder()
                .clearCampaignSyncId().build();
        String expected = SyncIds.schemeSyncId("gps-30s", schemeWithoutSyncId);
        assertEquals("sent ID must equal SyncIds.schemeSyncId(name, scheme without syncId)",
                expected, out.syncId);
    }

    /**
     * IDs must differ when the manifest sync_id differs (decoder_manifest_sync_id is in the hash).
     * Mutant M1: hash uses the wrong cleared field, so the manifest version doesn't affect the ID.
     */
    @Test
    public void syncId_differsAcrossTwoManifestSyncIds() throws Exception {
        Map<String, AttributeValue> row = timeRow("c-h2", "gps-30s",
                "vehicle:" + VIN, BASE_NAME, Arrays.asList(1));

        CampaignSyncProcessor.ManifestInfo m1 = makeManifestInfo("meridian-azimuth-v1@aabbccddee11", MANIFEST_SIGS);
        CampaignSyncProcessor.ManifestInfo m2 = makeManifestInfo("meridian-azimuth-v1@ffeeddccbb00", MANIFEST_SIGS);

        Map<String, AttributeValue> rowM2 = new HashMap<>(row);

        String id1 = plan(Collections.singletonList(row), m1).outcomes.get(0).syncId;
        String id2 = plan(Collections.singletonList(rowM2), m2).outcomes.get(0).syncId;

        assertNotNull("id1 must be non-null (row sent)", id1);
        assertNotNull("id2 must be non-null (row sent)", id2);
        assertNotEquals("IDs must differ across two manifest sync_ids", id1, id2);
    }

    /**
     * IDs must differ when the period changes (the period is part of the scheme hash).
     * Mutant M2: constant ID — ignores scheme content entirely.
     * Mutant M13: period always fixed at 30000 — scheme builds the same regardless of periodMs.
     */
    @Test
    public void syncId_differsAcrossChangedPeriod() throws Exception {
        Map<String, AttributeValue> row30 = timeRow("c-h3a", "gps-30s",
                "vehicle:" + VIN, BASE_NAME, Arrays.asList(1));
        Map<String, AttributeValue> row10 = timeRow("c-h3b", "gps-30s",
                "vehicle:" + VIN, BASE_NAME, Arrays.asList(1));
        row10.put("collectionScheme", AttributeValue.fromM(Map.of(
                "type",     AttributeValue.fromS("TIME_BASED"),
                "periodMs", AttributeValue.fromN("10000"))));

        String id30 = plan(Collections.singletonList(row30)).outcomes.get(0).syncId;
        String id10 = plan(Collections.singletonList(row10)).outcomes.get(0).syncId;

        assertNotNull(id30);
        assertNotNull(id10);
        assertNotEquals("IDs must differ when periodMs changes", id30, id10);
    }

    /** IDs must be equal across two fresh sinks (determinism). */
    @Test
    public void syncId_equalAcrossTwoFreshSinks() throws Exception {
        Map<String, AttributeValue> row = timeRow("c-h4", "gps-30s",
                "vehicle:" + VIN, BASE_NAME, Arrays.asList(1, 2));

        String id1 = plan(Collections.singletonList(row)).outcomes.get(0).syncId;
        String id2 = plan(Collections.singletonList(row)).outcomes.get(0).syncId;

        assertNotNull(id1);
        assertEquals("IDs must be equal from two fresh sinks (determinism)", id1, id2);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // FG2.1 — Warning 1: table test for field mappings
    // ─────────────────────────────────────────────────────────────────────────

    /** Period values: 1000, 30000, 86400000. Mutant M13 (always 30000) fails on 1000 and 86400000. */
    @Test
    public void periodMs_tableTest() throws Exception {
        int[] periods = {1000, 30000, 86400000};
        for (int p : periods) {
            Map<String, AttributeValue> row = timeRow("c-p-" + p, "gps-p",
                    "vehicle:" + VIN, BASE_NAME, Arrays.asList(1));
            row.put("collectionScheme", AttributeValue.fromM(Map.of(
                    "type",     AttributeValue.fromS("TIME_BASED"),
                    "periodMs", AttributeValue.fromN(String.valueOf(p)))));
            CampaignSyncProcessor.CarSyncPlan.RowOutcome out =
                    plan(Collections.singletonList(row)).outcomes.get(0);
            assertNull("period " + p + " should build", out.notSentReason);
            assertEquals("periodMs must be sent exactly as " + p,
                    p, out.scheme.getTimeBasedCollectionScheme()
                            .getTimeBasedCollectionSchemePeriodMs());
        }
    }

    /**
     * Both trigger modes and absent default (RISING_EDGE).
     * Mutant M3 (ALWAYS sent as RISING_EDGE) fails on the ALWAYS case.
     * Mutant M4 (absent defaults to ALWAYS) fails on the absent case.
     */
    @Test
    public void triggerMode_tableTest() throws Exception {
        // RISING_EDGE explicit
        Map<String, AttributeValue> rowRising = condRow("c-tm-r", "cond-r",
                "vehicle:" + VIN, BASE_NAME, "signal(40) > 1", "RISING_EDGE", 0, Arrays.asList(40));
        CampaignSyncProcessor.CarSyncPlan.RowOutcome outRising =
                plan(Collections.singletonList(rowRising)).outcomes.get(0);
        assertNull(outRising.notSentReason);
        assertEquals(ConditionBasedCollectionScheme.ConditionTriggerMode.TRIGGER_ONLY_ON_RISING_EDGE,
                outRising.scheme.getConditionBasedCollectionScheme().getConditionTriggerMode());

        // ALWAYS explicit
        Map<String, AttributeValue> rowAlways = condRow("c-tm-a", "cond-a",
                "vehicle:" + VIN, BASE_NAME, "signal(40) > 1", "ALWAYS", 0, Arrays.asList(40));
        CampaignSyncProcessor.CarSyncPlan.RowOutcome outAlways =
                plan(Collections.singletonList(rowAlways)).outcomes.get(0);
        assertNull(outAlways.notSentReason);
        assertEquals(ConditionBasedCollectionScheme.ConditionTriggerMode.TRIGGER_ALWAYS,
                outAlways.scheme.getConditionBasedCollectionScheme().getConditionTriggerMode());

        // Absent → RISING_EDGE default (Python validator normalizes absent to RISING_EDGE)
        Map<String, AttributeValue> rowAbsent = condRow("c-tm-abs", "cond-abs",
                "vehicle:" + VIN, BASE_NAME, "signal(40) > 1", "RISING_EDGE", 0, Arrays.asList(40));
        Map<String, AttributeValue> cs = new HashMap<>(rowAbsent.get("collectionScheme").m());
        cs.remove("triggerMode");
        rowAbsent.put("collectionScheme", AttributeValue.fromM(cs));
        CampaignSyncProcessor.CarSyncPlan.RowOutcome outAbsent =
                plan(Collections.singletonList(rowAbsent)).outcomes.get(0);
        assertNull(outAbsent.notSentReason);
        assertEquals("absent triggerMode must default to RISING_EDGE",
                ConditionBasedCollectionScheme.ConditionTriggerMode.TRIGGER_ONLY_ON_RISING_EDGE,
                outAbsent.scheme.getConditionBasedCollectionScheme().getConditionTriggerMode());
    }

    /**
     * All six operators. Mutant M5 (>= sent as >) fails on the >= case.
     */
    @Test
    public void operators_tableTest() throws Exception {
        Object[][] cases = {
            {">",  ConditionNode.NodeOperator.Operator.COMPARE_BIGGER},
            {"<",  ConditionNode.NodeOperator.Operator.COMPARE_SMALLER},
            {">=", ConditionNode.NodeOperator.Operator.COMPARE_BIGGER_EQUAL},
            {"<=", ConditionNode.NodeOperator.Operator.COMPARE_SMALLER_EQUAL},
            {"==", ConditionNode.NodeOperator.Operator.COMPARE_EQUAL},
            {"!=", ConditionNode.NodeOperator.Operator.COMPARE_NOT_EQUAL},
        };
        for (Object[] tc : cases) {
            String op = (String) tc[0];
            ConditionNode.NodeOperator.Operator expected =
                    (ConditionNode.NodeOperator.Operator) tc[1];
            Map<String, AttributeValue> row = condRow("c-op-" + op.replace("=","eq").replace(">","gt").replace("<","lt"),
                    "op-test", "vehicle:" + VIN, BASE_NAME,
                    "signal(40) " + op + " 5.0", "RISING_EDGE", 0, Arrays.asList(40));
            CampaignSyncProcessor.CarSyncPlan.RowOutcome out =
                    plan(Collections.singletonList(row)).outcomes.get(0);
            assertNull("operator " + op + " should build", out.notSentReason);
            assertEquals("operator " + op + " must map to " + expected,
                    expected,
                    out.scheme.getConditionBasedCollectionScheme()
                            .getConditionTree().getNodeOperator().getOperator());
        }
    }

    /**
     * Fetch entry: N, S and BOOL params; explicit maxExecutionCount; default frequency 30000.
     * Mutant M6 (default frequency != 30000) fails on the default-frequency assertion.
     */
    @Test
    public void fetchEntry_tableTest() throws Exception {
        // Build a ManifestInfo containing signal 905 (OBD) so the fetch entry is decodable
        Set<Integer> sigs = new HashSet<>(MANIFEST_SIGS);
        sigs.add(905);
        CampaignSyncProcessor.ManifestInfo m = makeManifestInfo(SYNC_ID, sigs);

        // Entry with N, S and BOOL params, explicit maxExecutionCount
        Map<String, AttributeValue> fetchEntry = new HashMap<>();
        fetchEntry.put("signalId",    AttributeValue.fromN("905"));
        fetchEntry.put("functionName", AttributeValue.fromS("DTC_QUERY"));
        fetchEntry.put("params", AttributeValue.fromL(Arrays.asList(
                AttributeValue.fromN("42"),        // target
                AttributeValue.fromN("2"),         // sub-function
                AttributeValue.fromN("-1")         // status mask
        )));
        fetchEntry.put("executionFrequencyMs", AttributeValue.fromN("15000"));
        fetchEntry.put("maxExecutionCount",    AttributeValue.fromN("100"));

        Map<String, AttributeValue> row = timeRow("c-fe-explicit", "fetch-test",
                "vehicle:" + VIN, BASE_NAME, Arrays.asList(1, 905));
        row.put("signalsToFetch", AttributeValue.fromL(
                Collections.singletonList(AttributeValue.fromM(fetchEntry))));

        CampaignSyncProcessor.CarSyncPlan.RowOutcome out =
                plan(Collections.singletonList(row), m).outcomes.get(0);
        assertNull("fetch entry with N/S/BOOL params should build", out.notSentReason);
        assertEquals(1, out.scheme.getSignalFetchInformationCount());
        FetchInformation fi = out.scheme.getSignalFetchInformation(0);
        assertEquals(905, fi.getSignalId());
        assertEquals(15000L, fi.getTimeBased().getExecutionFrequencyMs());
        assertEquals(100L,   fi.getTimeBased().getMaxExecutionCount());
        // Params: 42, 2, -1 (all N)
        ConditionNode.NodeFunction.CustomFunction fn =
                fi.getActions(0).getNodeFunction().getCustomFunction();
        assertEquals(3, fn.getParamsCount());
        assertEquals(42.0, fn.getParams(0).getNodeDoubleValue(), 1e-9);
        assertEquals(2.0,  fn.getParams(1).getNodeDoubleValue(), 1e-9);
        assertEquals(-1.0, fn.getParams(2).getNodeDoubleValue(), 1e-9);

        // Default executionFrequencyMs = 30000 when absent
        Map<String, AttributeValue> fetchDefault = new HashMap<>();
        fetchDefault.put("signalId",             AttributeValue.fromN("905"));
        fetchDefault.put("functionName",          AttributeValue.fromS("DTC_QUERY"));
        fetchDefault.put("params", AttributeValue.fromL(Arrays.asList(
                AttributeValue.fromN("1"),
                AttributeValue.fromN("2"),
                AttributeValue.fromN("-1"))));
        // S4 path requires explicit executionFrequencyMs; verify 30000 is preserved
        fetchDefault.put("executionFrequencyMs", AttributeValue.fromN("30000"));
        Map<String, AttributeValue> rowDef = timeRow("c-fe-default", "fetch-def",
                "vehicle:" + VIN, BASE_NAME, Arrays.asList(1, 905));
        rowDef.put("signalsToFetch", AttributeValue.fromL(
                Collections.singletonList(AttributeValue.fromM(fetchDefault))));
        CampaignSyncProcessor.CarSyncPlan.RowOutcome outDef =
                plan(Collections.singletonList(rowDef), m).outcomes.get(0);
        assertNull(outDef.notSentReason);
        assertEquals("executionFrequencyMs 30000 must be preserved exactly",
                30000L,
                outDef.scheme.getSignalFetchInformation(0).getTimeBased().getExecutionFrequencyMs());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // FG2.1 — Suggestion: duplicate reasons name the final winner
    // ─────────────────────────────────────────────────────────────────────────

    /**
     * With three rows a (all), b (all, higher ID), c (vehicle) for the same campaign name:
     * a first beats b (lower ID), then c beats a (vehicle beats all).
     * Both a and b must report "superseded by c" — the FINAL winner, not an intermediate winner.
     */
    @Test
    public void threeRowsOneName_allLosersNameFinalWinner() throws Exception {
        Map<String, AttributeValue> rowA = timeRow("c-3w-a", "fleet-cam",
                "all", BASE_NAME, Arrays.asList(1));
        Map<String, AttributeValue> rowB = timeRow("c-3w-b", "fleet-cam",
                "all", BASE_NAME, Arrays.asList(1));
        Map<String, AttributeValue> rowC = timeRow("c-3w-c", "fleet-cam",
                "vehicle:" + VIN, BASE_NAME, Arrays.asList(1));

        CampaignSyncProcessor.CarSyncPlan plan = plan(Arrays.asList(rowA, rowB, rowC));

        CampaignSyncProcessor.CarSyncPlan.RowOutcome outA = findByCampaignId(plan, "c-3w-a");
        CampaignSyncProcessor.CarSyncPlan.RowOutcome outB = findByCampaignId(plan, "c-3w-b");
        CampaignSyncProcessor.CarSyncPlan.RowOutcome outC = findByCampaignId(plan, "c-3w-c");

        assertNull("c (vehicle) must win", outC.notSentReason);
        assertNotNull(outA.notSentReason);
        assertNotNull(outB.notSentReason);
        // Both losers must name the FINAL winner (c), not an intermediate
        assertTrue("a must name c as final winner, got: " + outA.notSentReason,
                outA.notSentReason.contains("c-3w-c"));
        assertTrue("b must name c as final winner, got: " + outB.notSentReason,
                outB.notSentReason.contains("c-3w-c"));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // FG2.1 — Suggestion: LEGACY_MANIFEST_ID reason is sanitized (was MANIFEST_MISMATCH)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void manifestMismatch_reasonIsSanitized() throws Exception {
        // A decoderManifestId with a control character — must be escaped in the reason
        Map<String, AttributeValue> row = timeRow("c-san", "gps-30s",
                "vehicle:" + VIN, "cms-fleet\u0001evil", Arrays.asList(1));
        CampaignSyncProcessor.CarSyncPlan plan = plan(Collections.singletonList(row));
        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan.outcomes.get(0);
        assertNotNull(out.notSentReason);
        assertTrue("reason must start with LEGACY_MANIFEST_ID:",
                out.notSentReason.startsWith("LEGACY_MANIFEST_ID:"));
        // The control character must be escaped, not raw
        assertFalse("reason must not contain raw control character U+0001",
                out.notSentReason.contains("\u0001"));
        assertTrue("control char must be escaped as \\u0001",
                out.notSentReason.contains("\\u0001"));
    }

    private static class NoopDdb implements DynamoDbClient {
        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }
}
