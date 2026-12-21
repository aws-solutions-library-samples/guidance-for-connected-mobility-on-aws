// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry;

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
 *   <li><b>MUTANT P242-2: one shared manifest</b> — {@link #perCarDrift_eachCarOnItsOwnManifest}</li>
 *   <li><b>MUTANT P242-3: top-level syncId only</b> — {@link #perCarDrift_allRowComparedPerBase}</li>
 *   <li><b>MUTANT P242-4: stage-4 flags not read</b> — {@link #featuresFile_stage4Flags_readLikeFromParams}</li>
 *   <li><b>MUTANT: features ignored (ALL_OFF always)</b> — {@link #sfFeatures_accepted_allOff_refused}</li>
 * </ul>
 */
public class CampaignSchemeValidatorLiveRowsLogicTest {

    // ── Manifest constants ────────────────────────────────────────────────────

    private static final String MANIFEST_SYNC_ID = "test-manifest@000000000000";
    private static final Set<Integer> SIGNAL_IDS = new HashSet<>(Arrays.asList(1, 2, 40));
    private static final String VIN1 = "VIN1LOGIC000000001";
    private static final String VIN2 = "VIN2LOGIC000000002";

    // ── perCarDrift (prompt 242) ──────────────────────────────────────────────

    private static final String BASE_A = "meridian-azimuth-v1";
    private static final String BASE_B = "meridian-windrose-v1";
    private static final String SYNC_A = BASE_A + "@aaaaaaaaaaaa";
    private static final String SYNC_B = BASE_B + "@bbbbbbbbbbbb";
    /** An earlier build of base A, still in the decoder-manifest table. */
    private static final String SYNC_A_OLD = BASE_A + "@0ld0ld0ld0ld";

    private static CampaignSchemeValidatorLiveRowsTest.CarManifests twoModelCars(String vin1Sync, String vin2Sync) {
        Map<String, CampaignSyncProcessor.ManifestInfo> byBase = new TreeMap<>();
        byBase.put(BASE_A, CampaignSchemeValidatorLiveRowsTest.makeManifestInfo(SYNC_A, SIGNAL_IDS,
                Collections.emptySet()));
        byBase.put(BASE_B, CampaignSchemeValidatorLiveRowsTest.makeManifestInfo(SYNC_B, SIGNAL_IDS,
                Collections.emptySet()));
        Map<String, String> cars = new TreeMap<>();
        cars.put(VIN1, vin1Sync);
        cars.put(VIN2, vin2Sync);
        Map<String, CampaignSyncProcessor.ManifestInfo> history = new TreeMap<>();
        history.put(SYNC_A, byBase.get(BASE_A));    // the current build is in the table too; it must be skipped
        history.put(SYNC_A_OLD, CampaignSchemeValidatorLiveRowsTest.makeManifestInfo(SYNC_A_OLD, SIGNAL_IDS,
                Collections.emptySet()));
        return new CampaignSchemeValidatorLiveRowsTest.CarManifests(byBase, cars, history);
    }

    /** The sync ID the processor computes for {@code row} on a car using {@code manifest}. */
    private static String plannedSyncId(Map<String, AttributeValue> row, CampaignSyncProcessor.ManifestInfo manifest) {
        return CampaignSchemeValidatorLiveRowsTest.buildSingleRowOutcomes(
                Collections.singletonList(row), manifest, AgentFeatures.ALL_OFF).get(0).syncId;
    }

    /**
     * MUTANT P242-2: one shared manifest for every car (the pre-242 harness). Two cars on two models, a vehicle row
     * on each, each storing the ID its own model gives: no drift, both cars planned. With one shared manifest the
     * second car's row reports drift (the scheme hashes the manifest's sync ID), which is what leg 5 saw.
     */
    @Test
    public void perCarDrift_eachCarOnItsOwnManifest() {
        CampaignSchemeValidatorLiveRowsTest.CarManifests cars = twoModelCars(SYNC_A, SYNC_B);
        Map<String, AttributeValue> r1 = buildTimeRow("gps-" + VIN1, "gps", "vehicle:" + VIN1, null, 1);
        Map<String, AttributeValue> r2 = buildTimeRow("gps-" + VIN2, "gps", "vehicle:" + VIN2, null, 1);
        r1.put("syncId", AttributeValue.fromS(plannedSyncId(r1, cars.byBase.get(BASE_A))));
        r2.put("syncId", AttributeValue.fromS(plannedSyncId(r2, cars.byBase.get(BASE_B))));
        assertNotEquals("the two models must give different IDs for this test to mean anything",
                r1.get("syncId").s(), r2.get("syncId").s());

        CampaignSchemeValidatorLiveRowsTest.DriftReport rep = CampaignSchemeValidatorLiveRowsTest.perCarDrift(
                Arrays.asList(r1, r2), cars, AgentFeatures.ALL_OFF);

        assertEquals(rep.drifts.toString(), 0, rep.drifts.size());
        assertEquals(new TreeSet<>(Arrays.asList(VIN1, VIN2)), rep.bytesPerVin.keySet());
        assertTrue(rep.bytesPerVin.get(VIN1) > 0);
    }

    /** A changed ID is reported, naming the row and the base it was planned on. */
    @Test
    public void perCarDrift_changedIdReported() {
        CampaignSchemeValidatorLiveRowsTest.CarManifests cars = twoModelCars(SYNC_A, SYNC_B);
        Map<String, AttributeValue> r1 = buildTimeRow("gps-" + VIN1, "gps", "vehicle:" + VIN1, null, 1);
        r1.put("syncId", AttributeValue.fromS("gps@000000000000"));

        CampaignSchemeValidatorLiveRowsTest.DriftReport rep = CampaignSchemeValidatorLiveRowsTest.perCarDrift(
                Collections.singletonList(r1), cars, AgentFeatures.ALL_OFF);

        assertEquals(1, rep.drifts.size());
        String d = rep.drifts.first();
        assertTrue(d, d.startsWith("gps-" + VIN1 + " on " + BASE_A + ": gps@000000000000 -> "));
    }

    /**
     * MUTANT P242-3: the stored ID is always the top-level syncId. An {@code all} row carries per-base IDs only
     * ({@code syncIdByManifest}); one base's ID is right and the other's stale: exactly the stale base is reported.
     */
    @Test
    public void perCarDrift_allRowComparedPerBase() {
        CampaignSchemeValidatorLiveRowsTest.CarManifests cars = twoModelCars(SYNC_A, SYNC_B);
        Map<String, AttributeValue> all = buildTimeRow("uds-all", "uds", "all", null, 1);
        Map<String, AttributeValue> sbm = new HashMap<>();
        sbm.put(BASE_A, AttributeValue.fromM(Map.of(
                "syncId", AttributeValue.fromS(plannedSyncId(all, cars.byBase.get(BASE_A))))));
        sbm.put(BASE_B, AttributeValue.fromM(Map.of("syncId", AttributeValue.fromS("uds@111111111111"))));
        all.put("syncIdByManifest", AttributeValue.fromM(sbm));

        CampaignSchemeValidatorLiveRowsTest.DriftReport rep = CampaignSchemeValidatorLiveRowsTest.perCarDrift(
                Collections.singletonList(all), cars, AgentFeatures.ALL_OFF);

        assertEquals(rep.drifts.toString(), 1, rep.drifts.size());
        assertTrue(rep.drifts.first(), rep.drifts.first().startsWith("uds-all on " + BASE_B + ": uds@111111111111"));
    }

    /**
     * MUTANT P242-5 (every changed ID treated as pending): a stored ID this code gives on an earlier build of the
     * car's model is pending (the car last synced there; any JAR re-sends on its next check-in) and counts as
     * reproduced. A stored ID no build reproduces is drift. Leg 5's five cms-fleet-gps-10s rows were the first kind.
     */
    @Test
    public void perCarDrift_reproducedOnEarlierBuildIsPending() {
        CampaignSchemeValidatorLiveRowsTest.CarManifests cars = twoModelCars(SYNC_A, SYNC_B);
        Map<String, AttributeValue> r = buildTimeRow("gps-" + VIN1, "gps", "vehicle:" + VIN1, null, 1);
        r.put("syncId", AttributeValue.fromS(plannedSyncId(r, cars.history.get(SYNC_A_OLD))));

        CampaignSchemeValidatorLiveRowsTest.DriftReport rep = CampaignSchemeValidatorLiveRowsTest.perCarDrift(
                Collections.singletonList(r), cars, AgentFeatures.ALL_OFF);
        assertEquals(rep.drifts.toString(), 0, rep.drifts.size());
        assertEquals(1, rep.pendingManifestMove.size());
        assertTrue(rep.pendingManifestMove.first(), rep.pendingManifestMove.first().endsWith(" stored on " + SYNC_A_OLD));
        assertEquals(1, rep.compared);
        assertEquals(Integer.valueOf(1), rep.comparedByBase.get(BASE_A));

        r.put("syncId", AttributeValue.fromS("gps@0123456789ab"));   // no build gives this
        rep = CampaignSchemeValidatorLiveRowsTest.perCarDrift(Collections.singletonList(r), cars, AgentFeatures.ALL_OFF);
        assertEquals("a stored ID no build reproduces is drift", 1, rep.drifts.size());
        assertEquals(0, rep.pendingManifestMove.size());
        assertEquals(0, rep.compared);
    }

    /** earlierBuildThatGives skips the current build, so a current-build mismatch can't explain itself. */
    @Test
    public void earlierBuildThatGives_skipsCurrentBuild() {
        CampaignSchemeValidatorLiveRowsTest.CarManifests cars = twoModelCars(SYNC_A, SYNC_B);
        Map<String, AttributeValue> r = buildTimeRow("gps-" + VIN1, "gps", "vehicle:" + VIN1, null, 1);
        String onCurrent = plannedSyncId(r, cars.byBase.get(BASE_A));
        CampaignSyncProcessor.CampaignSyncSink sink = CampaignSchemeValidatorLiveRowsTest.makeSink(AgentFeatures.ALL_OFF);
        assertNull(CampaignSchemeValidatorLiveRowsTest.earlierBuildThatGives(r, onCurrent, SYNC_A, cars.history, sink));
        String onOld = plannedSyncId(r, cars.history.get(SYNC_A_OLD));
        assertEquals(SYNC_A_OLD,
                CampaignSchemeValidatorLiveRowsTest.earlierBuildThatGives(r, onOld, SYNC_A, cars.history, sink));
    }

    /** storedSyncIdFor reads like the processor: per-base entry first, top-level only for vehicle rows. */
    @Test
    public void storedSyncIdFor_readsLikeProcessor() {
        Map<String, AttributeValue> veh = buildTimeRow("v", "gps", "vehicle:" + VIN1, null, 1);
        veh.put("syncId", AttributeValue.fromS("gps@top"));
        assertEquals("gps@top", CampaignSchemeValidatorLiveRowsTest.storedSyncIdFor(veh, BASE_A));
        Map<String, AttributeValue> all = buildTimeRow("a", "gps", "all", null, 1);
        all.put("syncId", AttributeValue.fromS("gps@top"));
        assertNull("an all row's top-level syncId is not its per-base ID",
                CampaignSchemeValidatorLiveRowsTest.storedSyncIdFor(all, BASE_A));
        all.put("syncIdByManifest", AttributeValue.fromM(Map.of(BASE_A,
                AttributeValue.fromM(Map.of("syncId", AttributeValue.fromS("gps@a"))))));
        assertEquals("gps@a", CampaignSchemeValidatorLiveRowsTest.storedSyncIdFor(all, BASE_A));
        assertNull(CampaignSchemeValidatorLiveRowsTest.storedSyncIdFor(all, BASE_B));
    }

    /**
     * MUTANT P242-8 (refused rows skipped, the pre-fix loop): a row the car was sent (stored ID on its base) that the
     * car's plan now refuses is drift ("not sent"), since the car would lose the scheme. A refused row with no stored
     * ID stays silent. Security review cycle 1 W.
     */
    @Test
    public void perCarDrift_storedRowNowRefusedIsDrift() {
        CampaignSchemeValidatorLiveRowsTest.CarManifests cars = twoModelCars(SYNC_A, SYNC_B);
        Map<String, AttributeValue> r = buildTimeRow("gps-" + VIN1, "gps", "vehicle:" + VIN1, null, 1);
        r.put("restrictToDecoderManifest", AttributeValue.fromS(BASE_B));   // refused on VIN1 (RESTRICTED)
        CampaignSchemeValidatorLiveRowsTest.DriftReport rep = CampaignSchemeValidatorLiveRowsTest.perCarDrift(
                Collections.singletonList(r), cars, AgentFeatures.ALL_OFF);
        assertTrue("refused, nothing stored: silent", rep.drifts.isEmpty());

        r.put("syncId", AttributeValue.fromS("gps@0123456789ab"));
        rep = CampaignSchemeValidatorLiveRowsTest.perCarDrift(Collections.singletonList(r), cars, AgentFeatures.ALL_OFF);
        assertEquals(1, rep.drifts.size());
        assertTrue(rep.drifts.first(), rep.drifts.first().startsWith(
                "gps-" + VIN1 + " on " + BASE_A + ": gps@0123456789ab -> not sent (RESTRICTED"));
    }

    /**
     * MUTANT P242-8b (security cycle 2 W): a stored-ID row the current build refuses is drift even when an earlier
     * build reproduces its stored ID, and it is not counted as compared. The message names that build.
     */
    @Test
    public void perCarDrift_refusedEvenIfEarlierBuildReproduces() {
        CampaignSchemeValidatorLiveRowsTest.CarManifests cars = twoModelCars(SYNC_A, SYNC_B);
        Map<String, AttributeValue> r = buildTimeRow("gps-" + VIN1, "gps", "vehicle:" + VIN1, null, 7);  // 7: not on A
        Map<String, CampaignSyncProcessor.ManifestInfo> history = new TreeMap<>(cars.history);
        CampaignSyncProcessor.ManifestInfo old = CampaignSchemeValidatorLiveRowsTest.makeManifestInfo(
                SYNC_A_OLD, new HashSet<>(Arrays.asList(1, 2, 7)), Collections.emptySet());
        history.put(SYNC_A_OLD, old);
        cars = new CampaignSchemeValidatorLiveRowsTest.CarManifests(cars.byBase, cars.carSyncIds, history);
        r.put("syncId", AttributeValue.fromS(plannedSyncId(r, old)));

        CampaignSchemeValidatorLiveRowsTest.DriftReport rep = CampaignSchemeValidatorLiveRowsTest.perCarDrift(
                Collections.singletonList(r), cars, AgentFeatures.ALL_OFF);
        assertEquals(rep.toString(), 1, rep.drifts.size());
        assertTrue(rep.drifts.first(), rep.drifts.first().contains("-> not sent (")
                && rep.drifts.first().endsWith(" stored on " + SYNC_A_OLD));
        assertTrue(rep.pendingManifestMove.isEmpty());
        assertEquals(0, rep.compared);
    }

    /** assertGate fails on each of its conditions and passes only when all hold (security cycle 2 S1). */
    @Test
    public void assertGate_failsOnEachCondition() {
        CampaignSchemeValidatorLiveRowsTest.DriftReport ok = new CampaignSchemeValidatorLiveRowsTest.DriftReport();
        ok.compared = 1;
        CampaignSchemeValidatorLiveRowsTest.assertGate(ok);
        CampaignSchemeValidatorLiveRowsTest.DriftReport none = new CampaignSchemeValidatorLiveRowsTest.DriftReport();
        CampaignSchemeValidatorLiveRowsTest.DriftReport incons = new CampaignSchemeValidatorLiveRowsTest.DriftReport();
        incons.compared = 1;
        incons.inconsistent.add("x");
        CampaignSchemeValidatorLiveRowsTest.DriftReport drift = new CampaignSchemeValidatorLiveRowsTest.DriftReport();
        drift.compared = 1;
        drift.drifts.add("y");
        for (CampaignSchemeValidatorLiveRowsTest.DriftReport bad : Arrays.asList(none, incons, drift)) {
            boolean threw = false;
            try {
                CampaignSchemeValidatorLiveRowsTest.assertGate(bad);
            } catch (AssertionError expected) {
                threw = true;
            }
            assertTrue("assertGate must fail", threw);
        }
    }

    /** Unresolved cars are listed; rows or cars the files disagree on are inconsistent (the live test fails). */
    @Test
    public void perCarDrift_unresolvedListed() {
        CampaignSchemeValidatorLiveRowsTest.CarManifests cars = twoModelCars(SYNC_A, null);
        Map<String, AttributeValue> other = buildTimeRow("gps-X", "gps", "vehicle:VINXLOGIC00000003", null, 1);
        CampaignSchemeValidatorLiveRowsTest.DriftReport rep = CampaignSchemeValidatorLiveRowsTest.perCarDrift(
                Collections.singletonList(other), cars, AgentFeatures.ALL_OFF);
        assertTrue(rep.notPlanned.toString(), rep.notPlanned.contains(VIN2 + ": no manifest (the processor skips it)"));
        assertEquals(Collections.singleton("gps-X: car VINXLOGIC00000003 not in cars"), rep.inconsistent);
        assertTrue(rep.bytesPerVin.isEmpty());

        CampaignSchemeValidatorLiveRowsTest.CarManifests stale = twoModelCars(BASE_A + "@ffffffffffff", SYNC_B);
        rep = CampaignSchemeValidatorLiveRowsTest.perCarDrift(Collections.emptyList(), stale, AgentFeatures.ALL_OFF);
        assertEquals(Collections.singleton(VIN1 + ": " + BASE_A + "@ffffffffffff not in the file's manifests"),
                rep.inconsistent);
    }

    /** car_manifests.json: a base whose sync ID names another base is refused (inconsistent input). */
    @Test
    public void carManifestsFile_parsedAndChecked() throws Exception {
        java.io.File ok = writeTemp("{\"manifests\":{\"" + BASE_A + "\":{\"syncId\":\"" + SYNC_A
                + "\",\"signal_ids\":[1,2],\"string_ids\":[2]}},\"cars\":{\"" + VIN1 + "\":\"" + SYNC_A
                + "\",\"" + VIN2 + "\":null}}");
        CampaignSchemeValidatorLiveRowsTest.CarManifests c =
                CampaignSchemeValidatorLiveRowsTest.parseCarManifestsFile(ok.getPath());
        assertEquals(SYNC_A, c.byBase.get(BASE_A).syncId);
        assertEquals(new HashSet<>(Arrays.asList(1, 2)), c.byBase.get(BASE_A).signalIds);
        assertEquals(Collections.singleton(2), c.byBase.get(BASE_A).stringSignalIds);
        assertEquals(SYNC_A, c.carSyncIds.get(VIN1));
        assertTrue("no history key: empty, so no changed ID is explained", c.history.isEmpty());
        assertTrue(c.carSyncIds.containsKey(VIN2));
        assertNull(c.carSyncIds.get(VIN2));
        java.io.File bad = writeTemp("{\"manifests\":{\"" + BASE_A + "\":{\"syncId\":\"" + SYNC_B
                + "\",\"signal_ids\":[1]}},\"cars\":{}}");
        try {
            CampaignSchemeValidatorLiveRowsTest.parseCarManifestsFile(bad.getPath());
            fail("a base naming another base's sync ID must be refused");
        } catch (AssertionError expected) {
            assertTrue(expected.getMessage(), expected.getMessage().contains(BASE_A));
        }
    }

    // ── features: read like AgentFeatures.fromParams (prompt 242) ─────────────

    private static Map<String, AttributeValue> dtcFetchRow() {
        Map<String, AttributeValue> fetch = new LinkedHashMap<>();
        fetch.put("signalId", AttributeValue.fromN("1"));
        fetch.put("functionName", AttributeValue.fromS("DTC_QUERY"));
        fetch.put("executionFrequencyMs", AttributeValue.fromN("30000"));
        fetch.put("params", AttributeValue.fromL(Arrays.asList(
                AttributeValue.fromN("-1"), AttributeValue.fromN("2"), AttributeValue.fromN("-1"))));
        Map<String, AttributeValue> row = buildTimeRow("uds-dtc-x", "uds-dtc", "all", null, 1);
        row.put("signalsToFetch", AttributeValue.fromL(Collections.singletonList(AttributeValue.fromM(fetch))));
        return row;
    }

    /**
     * MUTANT P242-4 (the pre-242 parser, which built AgentFeatures from 2a's three flags only): a features file
     * with stage 4's flags on reads them on, so a DTC_QUERY fetch row validates; without uds_dtc_fetch it is
     * refused with FEATURE_UDS_DTC_FETCH, as the processor would refuse it.
     */
    @Test
    public void featuresFile_stage4Flags_readLikeFromParams() throws Exception {
        java.io.File on = writeTemp("{\"features\":{\"obd_pids\":true,\"someip_collection\":true,"
                + "\"uds_dtc_fetch\":true,\"condition_based_fetch\":true,\"include_active_dtcs\":true,"
                + "\"store_and_forward\":true},\"store_and_forward\":{\"max_time_to_live_seconds\":2592000}}");
        AgentFeatures f = CampaignSchemeValidatorLiveRowsTest.parseFeaturesFile(on.getPath());
        assertTrue(f.obdPids);
        assertTrue(f.someipCollection);
        assertTrue(f.udsDtcFetch);
        assertTrue(f.conditionBasedFetch);
        assertTrue(f.includeActiveDtcs);
        assertTrue(f.storeAndForward);
        assertFalse(f.customFunctionExamples);
        assertTrue(CampaignSchemeValidator.validate(dtcFetchRow(), SIGNAL_IDS, Collections.emptySet(), f).isOk());

        java.io.File off = writeTemp("{\"features\":{\"uds_dtc_fetch\":false},\"store_and_forward\":{}}");
        AgentFeatures g = CampaignSchemeValidatorLiveRowsTest.parseFeaturesFile(off.getPath());
        assertTrue(CampaignSchemeValidator.validate(dtcFetchRow(), SIGNAL_IDS, Collections.emptySet(), g)
                .errorCodes.contains(CampaignSchemeValidator.FEATURE_UDS_DTC_FETCH));
    }

    /** The deployed property map (describe-application JSON) is read with fromParams; no group fails closed. */
    @Test
    public void appPropertiesFile_readLikeMain() throws Exception {
        java.io.File app = writeTemp("{\"ApplicationDetail\":{\"ApplicationConfigurationDescription\":{"
                + "\"EnvironmentPropertyDescriptions\":{\"PropertyGroupDescriptions\":[{\"PropertyGroupId\":"
                + "\"other\",\"PropertyMap\":{\"fwe.feature.uds_dtc_fetch\":\"false\"}},{\"PropertyGroupId\":"
                + "\"consumer.config.0\",\"PropertyMap\":{\"fwe.feature.uds_dtc_fetch\":\"true\","
                + "\"fwe.snf.max_time_to_live_seconds\":\"3600\",\"fwe.sample_buffer_cap\":\"42\"}}]}}}}");
        AgentFeatures f = CampaignSchemeValidatorLiveRowsTest.parseAppPropertiesFile(app.getPath());
        assertTrue(f.udsDtcFetch);
        assertFalse(f.obdPids);
        assertEquals(3_600L, f.maxTimeToLiveSeconds);
        assertEquals(42, f.sampleBufferCap);

        java.io.File none = writeTemp("{\"ApplicationDetail\":{}}");
        try {
            CampaignSchemeValidatorLiveRowsTest.parseAppPropertiesFile(none.getPath());
            fail("a describe-application file without consumer.config.0 must fail");
        } catch (AssertionError expected) {
            assertTrue(expected.getMessage(), expected.getMessage().contains("consumer.config.0"));
        }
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
