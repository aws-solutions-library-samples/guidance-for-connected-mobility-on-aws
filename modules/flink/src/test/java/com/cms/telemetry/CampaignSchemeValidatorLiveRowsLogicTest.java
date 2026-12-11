// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.CollectionSchemesOuterClass.CollectionScheme;
import com.amazonaws.iot.autobahn.schemas.CollectionSchemesOuterClass.TimeBasedCollectionScheme;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.util.*;

import static org.junit.Assert.*;

/**
 * Unit tests for the package-private static logic helpers in
 * {@link CampaignSchemeValidatorLiveRowsTest} (spec T5.2b).
 *
 * <p>No env files are required; all data is constructed inline.  Each test is named after
 * the mutant it is specifically designed to catch:
 *
 * <ul>
 *   <li><b>MUTANT: ID change not reported</b> — {@link #changedId_reported}</li>
 *   <li><b>MUTANT: all rows not counted per car</b> — {@link #allRows_countedForEveryVin}</li>
 *   <li><b>MUTANT: features ignored (ALL_OFF always)</b> — {@link #sfFeatures_accepted_allOff_refused}</li>
 * </ul>
 */
public class CampaignSchemeValidatorLiveRowsLogicTest {

    // ── Manifest constants ────────────────────────────────────────────────────

    private static final String MANIFEST_SYNC_ID = "test-manifest@000000000000";
    private static final String MANIFEST_BASE    = "test-manifest";
    private static final Set<Integer> SIGNAL_IDS = new HashSet<>(Arrays.asList(1, 2, 40));
    private static final String VIN1 = "VIN1LOGIC000000001";
    private static final String VIN2 = "VIN2LOGIC000000002";

    // ── Minimal proto helper ──────────────────────────────────────────────────

    /**
     * Builds a minimal TIME_BASED {@link CollectionScheme} whose {@code campaignSyncId} is
     * the given value and whose {@code decoderManifestSyncId} is {@link #MANIFEST_SYNC_ID}.
     */
    private static CollectionScheme minimalScheme(String campaignSyncId) {
        return CollectionScheme.newBuilder()
                .setDecoderManifestSyncId(MANIFEST_SYNC_ID)
                .setStartTimeMsEpoch(0)
                .setExpiryTimeMsEpoch(Long.MAX_VALUE)
                .setTimeBasedCollectionScheme(
                        TimeBasedCollectionScheme.newBuilder()
                                .setTimeBasedCollectionSchemePeriodMs(30_000).build())
                .setCampaignSyncId(campaignSyncId)
                .build();
    }

    /**
     * Builds a minimal {@link CampaignSyncProcessor.CarSyncPlan.RowOutcome} for a sent row
     * (notSentReason is null).
     */
    private static CampaignSyncProcessor.CarSyncPlan.RowOutcome sentOutcome(
            String campaignId, String targetArn, String computedSyncId, String storedSyncId) {
        Map<String, AttributeValue> row = new HashMap<>();
        row.put("campaignId", AttributeValue.fromS(campaignId));
        row.put("targetArn",  AttributeValue.fromS(targetArn));
        if (storedSyncId != null) {
            row.put("syncId", AttributeValue.fromS(storedSyncId));
        }
        CollectionScheme scheme = minimalScheme(computedSyncId);
        return new CampaignSyncProcessor.CarSyncPlan.RowOutcome(
                row, scheme, computedSyncId, null,
                Collections.emptyList(), Collections.emptyList());
    }

    /** Builds a refused {@link CampaignSyncProcessor.CarSyncPlan.RowOutcome}. */
    private static CampaignSyncProcessor.CarSyncPlan.RowOutcome refusedOutcome(
            String campaignId, String reason) {
        Map<String, AttributeValue> row = new HashMap<>();
        row.put("campaignId", AttributeValue.fromS(campaignId));
        return new CampaignSyncProcessor.CarSyncPlan.RowOutcome(
                row, null, null, reason,
                Collections.emptyList(), Collections.emptyList());
    }

    // ── detectSyncIdDrift ─────────────────────────────────────────────────────

    /**
     * MUTANT: ID change not reported.
     * When stored syncId differs from the computed value, the drift MUST be reported.
     */
    @Test
    public void changedId_reported() {
        List<CampaignSyncProcessor.CarSyncPlan.RowOutcome> outcomes = Arrays.asList(
                sentOutcome("c-001", "vehicle:" + VIN1, "camp-a@newHash000001", "camp-a@oldHash000001"),
                sentOutcome("c-002", "all",              "camp-b@newHash000002", "camp-b@newHash000002")); // unchanged

        List<String> drifts = CampaignSchemeValidatorLiveRowsTest.detectSyncIdDrift(outcomes);

        // c-001 changed, c-002 unchanged
        assertEquals("exactly one drift expected", 1, drifts.size());
        assertTrue("drift entry must name campaignId c-001",
                drifts.get(0).startsWith("c-001:"));
        assertTrue("drift entry must include old syncId",
                drifts.get(0).contains("camp-a@oldHash000001"));
        assertTrue("drift entry must include new syncId",
                drifts.get(0).contains("camp-a@newHash000001"));
    }

    /** Unchanged syncId produces no drift report. */
    @Test
    public void unchangedId_notReported() {
        List<CampaignSyncProcessor.CarSyncPlan.RowOutcome> outcomes = Collections.singletonList(
                sentOutcome("c-003", "vehicle:" + VIN1, "camp-c@hash000003", "camp-c@hash000003"));

        List<String> drifts = CampaignSchemeValidatorLiveRowsTest.detectSyncIdDrift(outcomes);

        assertTrue("no drift when IDs match", drifts.isEmpty());
    }

    /** Row with no stored syncId attribute is not reported as drifted. */
    @Test
    public void missingStoredId_notReported() {
        List<CampaignSyncProcessor.CarSyncPlan.RowOutcome> outcomes = Collections.singletonList(
                sentOutcome("c-004", "vehicle:" + VIN1, "camp-d@hash000004", null /* no stored */));

        List<String> drifts = CampaignSchemeValidatorLiveRowsTest.detectSyncIdDrift(outcomes);

        assertTrue("no drift when row has no stored syncId", drifts.isEmpty());
    }

    /** Refused rows (notSentReason != null) are skipped even if stored syncId differs. */
    @Test
    public void refusedRow_skippedInDriftCheck() {
        // Refused outcome has row with syncId attribute; must NOT trigger drift
        Map<String, AttributeValue> row = new HashMap<>();
        row.put("campaignId", AttributeValue.fromS("c-005"));
        row.put("syncId", AttributeValue.fromS("camp-e@oldHash000005"));
        CampaignSyncProcessor.CarSyncPlan.RowOutcome refused =
                new CampaignSyncProcessor.CarSyncPlan.RowOutcome(
                        row, null, null, "MANIFEST_MISMATCH: test",
                        Collections.emptyList(), Collections.emptyList());

        List<String> drifts = CampaignSchemeValidatorLiveRowsTest.detectSyncIdDrift(
                Collections.singletonList(refused));

        assertTrue("refused row must not appear in drift report", drifts.isEmpty());
    }

    // ── schemeBytesPerVin ─────────────────────────────────────────────────────

    /**
     * MUTANT: all rows not counted per car.
     * An outcome targeting "all" MUST be counted for every VIN, not just some or none.
     */
    @Test
    public void allRows_countedForEveryVin() {
        // Two sent outcomes: one vehicle-specific for VIN1, one "all"
        CampaignSyncProcessor.CarSyncPlan.RowOutcome vin1Out =
                sentOutcome("c-v1", "vehicle:" + VIN1, "camp-v1@aaa", "camp-v1@aaa");
        CampaignSyncProcessor.CarSyncPlan.RowOutcome allOut =
                sentOutcome("c-all", "all", "camp-all@bbb", "camp-all@bbb");

        int vin1Bytes = vin1Out.scheme.getSerializedSize();
        int allBytes  = allOut.scheme.getSerializedSize();
        assertTrue("test requires non-zero scheme bytes", vin1Bytes > 0);
        assertTrue("test requires non-zero scheme bytes", allBytes > 0);

        Set<String> vins = new LinkedHashSet<>(Arrays.asList(VIN1, VIN2));
        Map<String, Long> result = CampaignSchemeValidatorLiveRowsTest.schemeBytesPerVin(
                Arrays.asList(vin1Out, allOut), vins);

        // VIN1 receives both its own row AND the "all" row
        assertEquals("VIN1 must include vehicle-specific + all bytes",
                (long) vin1Bytes + allBytes, (long) result.get(VIN1));
        // VIN2 receives only the "all" row (no vehicle-specific row for VIN2)
        assertEquals("VIN2 must include only all bytes",
                (long) allBytes, (long) result.get(VIN2));
    }

    /** vehicle-specific outcomes are NOT counted for other VINs. */
    @Test
    public void vehicleRow_countedOnlyForOwnVin() {
        CampaignSyncProcessor.CarSyncPlan.RowOutcome vin1Out =
                sentOutcome("c-vonly", "vehicle:" + VIN1, "camp-vonly@ccc", "camp-vonly@ccc");

        Map<String, Long> result = CampaignSchemeValidatorLiveRowsTest.schemeBytesPerVin(
                Collections.singletonList(vin1Out),
                new LinkedHashSet<>(Arrays.asList(VIN1, VIN2)));

        int expected = vin1Out.scheme.getSerializedSize();
        assertEquals("VIN1 gets its own row bytes", (long) expected, (long) result.get(VIN1));
        assertEquals("VIN2 gets zero bytes (row targets VIN1 only)", 0L, (long) result.get(VIN2));
    }

    /** Refused outcomes are excluded from byte totals. */
    @Test
    public void refusedOutcome_excludedFromBytes() {
        CampaignSyncProcessor.CarSyncPlan.RowOutcome refused =
                refusedOutcome("c-ref", "MANIFEST_MISMATCH: test");

        Map<String, Long> result = CampaignSchemeValidatorLiveRowsTest.schemeBytesPerVin(
                Collections.singletonList(refused),
                Collections.singleton(VIN1));

        assertEquals("refused row contributes zero bytes", 0L, (long) result.get(VIN1));
    }

    /** Empty VIN set produces a pseudo-VIN entry for "all"-target rows. */
    @Test
    public void emptyVins_allRowsReportedUnderPseudoVin() {
        CampaignSyncProcessor.CarSyncPlan.RowOutcome allOut =
                sentOutcome("c-pseudo", "all", "camp-pseudo@ddd", "camp-pseudo@ddd");
        int expected = allOut.scheme.getSerializedSize();

        Map<String, Long> result = CampaignSchemeValidatorLiveRowsTest.schemeBytesPerVin(
                Collections.singletonList(allOut),
                Collections.emptySet());

        assertEquals("exactly one pseudo-VIN entry", 1, result.size());
        assertEquals("pseudo-VIN entry includes the all-row bytes",
                (long) expected, (long) result.values().iterator().next());
    }

    // ── buildSingleRowOutcomes — features mutant ──────────────────────────────

    /**
     * MUTANT: features ignored (ALL_OFF always).
     * A store-and-forward row is ACCEPTED when features.storeAndForward=true and REFUSED
     * (FEATURE_STORE_AND_FORWARD) when ALL_OFF is used.
     */
    @Test
    public void sfFeatures_accepted_allOff_refused() {
        Map<String, AttributeValue> sfRow = buildSnFRow("c-sf1", "snf-campaign", "vehicle:" + VIN1,
                null, 1);
        CampaignSyncProcessor.ManifestInfo manifest =
                CampaignSchemeValidatorLiveRowsTest.makeManifestInfo(
                        MANIFEST_SYNC_ID, SIGNAL_IDS, Collections.emptySet());

        // With S&F features on: row must be accepted
        AgentFeatures sfOn = new AgentFeatures(false, false, true); // storeAndForward = true
        List<CampaignSyncProcessor.CarSyncPlan.RowOutcome> outOn =
                CampaignSchemeValidatorLiveRowsTest.buildSingleRowOutcomes(
                        Collections.singletonList(sfRow), manifest, sfOn);
        assertEquals(1, outOn.size());
        assertNull("S&F row must be accepted when storeAndForward=true: "
                + outOn.get(0).notSentReason,
                outOn.get(0).notSentReason);

        // With ALL_OFF: row must be refused with FEATURE_STORE_AND_FORWARD
        List<CampaignSyncProcessor.CarSyncPlan.RowOutcome> outOff =
                CampaignSchemeValidatorLiveRowsTest.buildSingleRowOutcomes(
                        Collections.singletonList(sfRow), manifest, AgentFeatures.ALL_OFF);
        assertEquals(1, outOff.size());
        assertNotNull("S&F row must be refused when storeAndForward=false",
                outOff.get(0).notSentReason);
        assertTrue("refusal must name FEATURE_STORE_AND_FORWARD: " + outOff.get(0).notSentReason,
                outOff.get(0).notSentReason.contains(CampaignSchemeValidator.FEATURE_STORE_AND_FORWARD));
    }

    /**
     * Review g8t cycle 1 W1: the harness's features file carries the TTL cap the way the deployed processor does.
     * MUTANT: parseFeaturesFile ignores max_time_to_live_seconds (always the 30-day default) → the 3,600 s and
     * missing-key legs accept the 1-day partition.
     */
    @Test
    public void featuresFile_ttlCap_readLikeFromParams() throws Exception {
        // 2c D5: a non-baseline legacy decoderManifestId is LEGACY_MANIFEST_ID, so the row carries none (as c-sf1).
        Map<String, AttributeValue> sfRow = buildSnFRow("c-ttl1", "snf-ttl", "vehicle:" + VIN1, null, 1);
        CampaignSyncProcessor.ManifestInfo manifest =
                CampaignSchemeValidatorLiveRowsTest.makeManifestInfo(
                        MANIFEST_SYNC_ID, SIGNAL_IDS, Collections.emptySet());
        String on = "{\"features\":{\"store_and_forward\":true},\"store_and_forward\":{"
                + "\"max_partition_bytes\":104857600,\"max_car_bytes\":524288000";
        java.io.File ok = writeTemp(on + ",\"max_time_to_live_seconds\":2592000}}");
        java.io.File hour = writeTemp(on + ",\"max_time_to_live_seconds\":3600}}");
        java.io.File none = writeTemp(on + "}}");

        AgentFeatures fOk = CampaignSchemeValidatorLiveRowsTest.parseFeaturesFile(ok.getPath());
        AgentFeatures fHour = CampaignSchemeValidatorLiveRowsTest.parseFeaturesFile(hour.getPath());
        AgentFeatures fNone = CampaignSchemeValidatorLiveRowsTest.parseFeaturesFile(none.getPath());
        assertEquals(2_592_000L, fOk.maxTimeToLiveSeconds);
        assertEquals(3_600L, fHour.maxTimeToLiveSeconds);
        assertEquals("missing key must be 0, as in fromParams", 0L, fNone.maxTimeToLiveSeconds);

        assertNull(CampaignSchemeValidatorLiveRowsTest.buildSingleRowOutcomes(
                Collections.singletonList(sfRow), manifest, fOk).get(0).notSentReason);
        for (AgentFeatures f : Arrays.asList(fHour, fNone)) {
            String reason = CampaignSchemeValidatorLiveRowsTest.buildSingleRowOutcomes(
                    Collections.singletonList(sfRow), manifest, f).get(0).notSentReason;
            assertNotNull("1-day partition must be refused under cap " + f.maxTimeToLiveSeconds, reason);
            assertTrue(reason, reason.contains(CampaignSchemeValidator.PARTITION_TTL));
        }
    }

    private static java.io.File writeTemp(String json) throws Exception {
        java.io.File f = java.io.File.createTempFile("g8t-features", ".json");
        f.deleteOnExit();
        java.nio.file.Files.write(f.toPath(), json.getBytes(java.nio.charset.StandardCharsets.UTF_8));
        return f;
    }

    /** A regular TIME_BASED row (no S&F) is accepted with both ALL_OFF and S&F features. */
    @Test
    public void regularRow_acceptedWithAnyFeatures() {
        Map<String, AttributeValue> row = buildTimeRow("c-reg1", "regular-cam",
                "vehicle:" + VIN1, null, 1);
        CampaignSyncProcessor.ManifestInfo manifest =
                CampaignSchemeValidatorLiveRowsTest.makeManifestInfo(
                        MANIFEST_SYNC_ID, SIGNAL_IDS, Collections.emptySet());

        List<CampaignSyncProcessor.CarSyncPlan.RowOutcome> outcomes =
                CampaignSchemeValidatorLiveRowsTest.buildSingleRowOutcomes(
                        Collections.singletonList(row), manifest, AgentFeatures.ALL_OFF);
        assertEquals(1, outcomes.size());
        assertNull("regular row must be accepted with ALL_OFF: " + outcomes.get(0).notSentReason,
                outcomes.get(0).notSentReason);
        assertNotNull("sent row must have a scheme", outcomes.get(0).scheme);
        assertNotNull("sent row must have a syncId", outcomes.get(0).syncId);
    }

    // ── Row builders ─────────────────────────────────────────────────────────

    private static Map<String, AttributeValue> buildTimeRow(
            String campaignId, String campaignName, String targetArn,
            String manifestId, int signalId) {
        Map<String, AttributeValue> row = new HashMap<>();
        row.put("campaignId",        AttributeValue.fromS(campaignId));
        row.put("campaignName",      AttributeValue.fromS(campaignName));
        row.put("status",            AttributeValue.fromS("RUNNING"));
        row.put("targetArn",         AttributeValue.fromS(targetArn));
        if (manifestId != null) row.put("decoderManifestId", AttributeValue.fromS(manifestId));
        row.put("collectionScheme",  AttributeValue.fromM(Map.of(
                "type",     AttributeValue.fromS("TIME_BASED"),
                "periodMs", AttributeValue.fromN("30000"))));
        row.put("signalsToCollect",  AttributeValue.fromL(Collections.singletonList(
                AttributeValue.fromN(String.valueOf(signalId)))));
        return row;
    }

    /**
     * Builds a minimal CONDITION_BASED row with one dataPartition (store-and-forward).
     * The partition has id "dp1", storageLocation "VOLATILE", maximumSize 10 MB,
     * and an upload condition {@code signal(<signalId>) > 0}.
     */
    private static Map<String, AttributeValue> buildSnFRow(
            String campaignId, String campaignName, String targetArn,
            String manifestId, int signalId) {
        // Partition definition
        Map<String, AttributeValue> maxSize = new LinkedHashMap<>();
        maxSize.put("unit",  AttributeValue.fromS("MB"));
        maxSize.put("value", AttributeValue.fromN("10"));

        Map<String, AttributeValue> ttl = new LinkedHashMap<>();
        ttl.put("unit",  AttributeValue.fromS("DAYS"));
        ttl.put("value", AttributeValue.fromN("1"));

        Map<String, AttributeValue> storOpts = new LinkedHashMap<>();
        storOpts.put("storageLocation",   AttributeValue.fromS("VOLATILE"));
        storOpts.put("maximumSize",       AttributeValue.fromM(maxSize));
        storOpts.put("minimumTimeToLive", AttributeValue.fromM(ttl));

        Map<String, AttributeValue> uploadOpts = new LinkedHashMap<>();
        uploadOpts.put("expression", AttributeValue.fromS("signal(" + signalId + ") > 0"));

        Map<String, AttributeValue> partition = new LinkedHashMap<>();
        partition.put("id",             AttributeValue.fromS("dp1"));
        partition.put("storageOptions", AttributeValue.fromM(storOpts));
        partition.put("uploadOptions",  AttributeValue.fromM(uploadOpts));

        // Collection scheme (CONDITION_BASED with S&F partitions)
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("type",                AttributeValue.fromS("CONDITION_BASED"));
        cs.put("conditionExpression", AttributeValue.fromS("signal(" + signalId + ") > 0"));
        cs.put("triggerMode",         AttributeValue.fromS("RISING_EDGE"));
        cs.put("dataPartitions",      AttributeValue.fromL(Collections.singletonList(
                AttributeValue.fromM(partition))));

        Map<String, AttributeValue> row = new LinkedHashMap<>();
        row.put("campaignId",        AttributeValue.fromS(campaignId));
        row.put("campaignName",      AttributeValue.fromS(campaignName));
        row.put("status",            AttributeValue.fromS("RUNNING"));
        row.put("targetArn",         AttributeValue.fromS(targetArn));
        if (manifestId != null) row.put("decoderManifestId", AttributeValue.fromS(manifestId));
        row.put("collectionScheme",  AttributeValue.fromM(cs));
        row.put("signalsToCollect",  AttributeValue.fromL(Collections.singletonList(
                AttributeValue.fromN(String.valueOf(signalId)))));
        return row;
    }
}
