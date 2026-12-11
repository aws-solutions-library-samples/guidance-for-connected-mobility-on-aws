// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.CollectionSchemesOuterClass.*;
import com.amazonaws.iot.autobahn.schemas.CommonTypes.*;
import com.amazonaws.iot.autobahn.schemas.DecoderManifestOuterClass.*;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.lang.reflect.Field;
import java.util.*;

import static org.junit.Assert.*;

/**
 * T4.2 stage-4 build tests (spec 2026-12-02-fwe-edge-interfaces D3–D5, D9).
 *
 * <p>Covers MUSTs #2, #3, #4 from the task spec:
 * <ul>
 *   <li>MUST #2 – buildFetchInformation emits condition_based with correct trigger mode.
 *   <li>MUST #3 – include_active_dtcs set only when diagnosticsMode == SEND_ACTIVE_DTCS.
 *   <li>MUST #4 – signals used only in a fetch conditionBased expression get
 *       condition-only signal_information entries.
 * </ul>
 */
public class CampaignSyncProcessorS4Test {

    private static final String VIN       = "1HGBH41JXMN109186";
    private static final String SYNC_ID   = "cms-fleet-v3@d709385d19c5";
    private static final String BASE_NAME = "cms-fleet-v3";

    // Signals: 901 is DTC_INFO (string type), 40 is a plain numeric signal
    private static final Set<Integer> MANIFEST_SIGS = new HashSet<>(
            Arrays.asList(1, 2, 3, 40, 100, 200, 901));
    private static final Set<Integer> STRING_SIGS = new HashSet<>(
            Collections.singletonList(901));  // 901 is DTC_INFO / STRING type

    // ── ManifestInfo + sink helpers ───────────────────────────────────────────

    private static CampaignSyncProcessor.ManifestInfo defaultManifest() {
        DecoderManifest.Builder dm = DecoderManifest.newBuilder().setSyncId(SYNC_ID);
        for (int id : MANIFEST_SIGS) {
            if (!STRING_SIGS.contains(id)) {
                dm.addCanSignals(CANSignal.newBuilder().setSignalId(id).build());
            }
        }
        byte[] bytes = dm.build().toByteArray();
        String baseName = SyncIds.baseName(SYNC_ID);
        return new CampaignSyncProcessor.ManifestInfo(bytes, SYNC_ID, baseName,
                Collections.unmodifiableSet(new HashSet<>(MANIFEST_SIGS)),
                Collections.unmodifiableSet(new HashSet<>(STRING_SIGS)));
    }

    // S4 features: udsDtcFetch + conditionBasedFetch + includeActiveDtcs enabled
    private static final AgentFeatures S4_FEATURES = new AgentFeatures(
            false, false, false,
            104_857_600L, 524_288_000L, 2_592_000L, AgentFeatures.DEFAULT_SAMPLE_BUFFER_CAP,
            false,  // obdPids
            false,  // someipCollection
            true,   // udsDtcFetch
            true,   // conditionBasedFetch
            true    // includeActiveDtcs
    );

    private CampaignSyncProcessor.CampaignSyncSink buildSink() throws Exception {
        CampaignSyncProcessor.CampaignSyncSink sink =
                new CampaignSyncProcessor.CampaignSyncSink(
                        "test-campaigns", "test-bucket", "us-east-2", "", "", S4_FEATURES);
        setField(sink, "ddb",              new NoopDdb());
        setField(sink, "manifestInfoCache", new HashMap<String, CampaignSyncProcessor.ManifestInfo>());
        setField(sink, "manifestDelivered", new HashSet<String>());
        setField(sink, "vinToVehicleId",    new HashMap<String, String>());
        setField(sink, "lastCheckin",       new HashMap<String, Long>());
        setField(sink, "syncedVehicles",    new HashSet<String>());
        setField(sink, "allCampaignsCache", new ArrayList<>());
        setField(sink, "campaignsCacheTime", 0L);
        setField(sink, "cacheTime",         System.currentTimeMillis());
        setField(sink, "lastStaleCheck",    System.currentTimeMillis());
        return sink;
    }

    private static void setField(Object target, String fieldName, Object value) throws Exception {
        Field f = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredField(fieldName);
        f.setAccessible(true);
        f.set(target, value);
    }

    private CampaignSyncProcessor.CarSyncPlan plan(List<Map<String, AttributeValue>> rows)
            throws Exception {
        CampaignSyncProcessor.CampaignSyncSink sink = buildSink();
        return sink.planForCar(VIN, rows, defaultManifest());
    }

    /** Minimal valid TIME_BASED row. */
    private static Map<String, AttributeValue> timeRow(String campaignId, String campaignName,
            List<Integer> signals) {
        Map<String, AttributeValue> cs = new HashMap<>();
        cs.put("type",     AttributeValue.fromS("TIME_BASED"));
        cs.put("periodMs", AttributeValue.fromN("30000"));

        Map<String, AttributeValue> row = new HashMap<>();
        row.put("campaignId",        AttributeValue.fromS(campaignId));
        row.put("campaignName",      AttributeValue.fromS(campaignName));
        row.put("status",            AttributeValue.fromS("RUNNING"));
        row.put("targetArn",         AttributeValue.fromS("vehicle:" + VIN));
        row.put("decoderManifestId", AttributeValue.fromS(BASE_NAME));
        row.put("collectionScheme",  AttributeValue.fromM(cs));
        List<AttributeValue> sigs = new ArrayList<>();
        for (int s : signals) sigs.add(AttributeValue.fromN(String.valueOf(s)));
        row.put("signalsToCollect", AttributeValue.fromL(sigs));
        return row;
    }

    // ── MUST #2: buildFetchInformation emits condition_based with correct trigger ─────

    /**
     * MUST #2: conditionBased trigger produces ConditionBasedFetchConfig with
     * TRIGGER_ONLY_ON_RISING_EDGE (default).
     * MUTANT-CHECK: if conditionBased were built as timeBased, getFetchConfigCase()
     * would not be CONDITION_BASED → test fails ✓
     */
    @Test
    public void conditionBased_fetch_producesConditionBasedFetchConfig() throws Exception {
        Map<String, AttributeValue> condBased = new LinkedHashMap<>();
        condBased.put("conditionExpression", AttributeValue.fromS("signal(40) > 5"));

        Map<String, AttributeValue> fetchEntry = buildFetchEntry("901", condBased, null);

        Map<String, AttributeValue> row = timeRow("c-s4-cb", "s4-cond-fetch",
                Arrays.asList(901, 40));
        row.put("signalsToFetch", AttributeValue.fromL(
                Collections.singletonList(AttributeValue.fromM(fetchEntry))));

        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan(Collections.singletonList(row)).outcomes.get(0);
        assertNull("row must be sent: " + out.notSentReason, out.notSentReason);
        assertEquals("must have 1 fetch entry", 1, out.scheme.getSignalFetchInformationCount());

        FetchInformation fi = out.scheme.getSignalFetchInformation(0);
        assertEquals(901, fi.getSignalId());
        // MUTANT-CHECK-conditionBased: must be CONDITION_BASED, not TIME_BASED
        assertEquals("must be CONDITION_BASED fetch",
                FetchInformation.FetchConfigCase.CONDITION_BASED, fi.getFetchConfigCase());
        // Default trigger mode: RISING_EDGE
        assertEquals("default trigger must be RISING_EDGE",
                ConditionBasedFetchConfig.ConditionTriggerMode.TRIGGER_ONLY_ON_RISING_EDGE,
                fi.getConditionBased().getConditionTriggerMode());
        // C1: Condition tree must equal the parsed tree for "signal(40) > 5"
        // MUTANT-CHECK-C1: building from a constant or wrong expression produces the wrong tree ✓
        assertTrue("condition tree must be present", fi.getConditionBased().hasConditionTree());
        ConditionAst expectedAst = ConditionParser.parse(
                "signal(40) > 5", MANIFEST_SIGS, STRING_SIGS);
        assertFalse("expected condition 'signal(40) > 5' must parse OK", expectedAst.isError());
        ConditionNode expectedTree = ConditionTreeBuilder.build(expectedAst);
        assertEquals("condition tree must match signal(40) > 5",
                expectedTree, fi.getConditionBased().getConditionTree());
        // Field-level check: operator COMPARE_BIGGER, left=signal(40), right=const(5.0)
        ConditionNode root = fi.getConditionBased().getConditionTree();
        assertTrue("root must be NodeOperator", root.hasNodeOperator());
        assertEquals("operator must be COMPARE_BIGGER",
                ConditionNode.NodeOperator.Operator.COMPARE_BIGGER,
                root.getNodeOperator().getOperator());
        assertEquals("left child must be signal 40",
                40, root.getNodeOperator().getLeftChild().getNodeSignalId());
        assertEquals("right child must be constant 5.0",
                5.0, root.getNodeOperator().getRightChild().getNodeDoubleValue(), 1e-10);
    }

    /**
     * MUST #2: ALWAYS trigger mode emits TRIGGER_ALWAYS.
     * MUTANT-CHECK: if trigger mode were inverted, TRIGGER_ALWAYS would not appear → test fails ✓
     */
    @Test
    public void conditionBased_always_trigger_emitsTriggerAlways() throws Exception {
        Map<String, AttributeValue> condBased = new LinkedHashMap<>();
        condBased.put("conditionExpression", AttributeValue.fromS("signal(40) > 5"));
        condBased.put("triggerMode", AttributeValue.fromS("ALWAYS"));

        Map<String, AttributeValue> fetchEntry = buildFetchEntry("901", condBased, null);

        Map<String, AttributeValue> row = timeRow("c-s4-always", "s4-always-fetch",
                Arrays.asList(901, 40));
        row.put("signalsToFetch", AttributeValue.fromL(
                Collections.singletonList(AttributeValue.fromM(fetchEntry))));

        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan(Collections.singletonList(row)).outcomes.get(0);
        assertNull("row must be sent", out.notSentReason);
        FetchInformation fi = out.scheme.getSignalFetchInformation(0);
        // MUTANT-CHECK-TRIGGERMODE: inverting emits TRIGGER_ONLY_ON_RISING_EDGE instead → fails ✓
        assertEquals("ALWAYS must map to TRIGGER_ALWAYS",
                ConditionBasedFetchConfig.ConditionTriggerMode.TRIGGER_ALWAYS,
                fi.getConditionBased().getConditionTriggerMode());
    }

    // ── MUST #3: include_active_dtcs ─────────────────────────────────────────

    /**
     * MUST #3: diagnosticsMode SEND_ACTIVE_DTCS + feature on → includeActiveDtcs=true in proto.
     * MUTANT-CHECK: if include_active_dtcs were always on, the absent-mode case
     * (includeActiveDtcs_notSet_forRowWithoutDiagnosticsMode) would catch it ✓
     */
    @Test
    public void includeActiveDtcs_set_whenDiagnosticsModeSendActiveDtcs() throws Exception {
        Map<String, AttributeValue> cs = new HashMap<>();
        cs.put("type",            AttributeValue.fromS("TIME_BASED"));
        cs.put("periodMs",        AttributeValue.fromN("30000"));
        cs.put("diagnosticsMode", AttributeValue.fromS("SEND_ACTIVE_DTCS"));

        Map<String, AttributeValue> row = timeRow("c-dtcs", "s4-dtcs", Arrays.asList(1));
        row.put("collectionScheme", AttributeValue.fromM(cs));

        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan(Collections.singletonList(row)).outcomes.get(0);
        assertNull("row must be sent", out.notSentReason);
        // MUTANT-CHECK-DTCS: include_active_dtcs must be true for SEND_ACTIVE_DTCS
        assertTrue("includeActiveDtcs must be true for SEND_ACTIVE_DTCS",
                out.scheme.getIncludeActiveDtcs());
    }

    /**
     * MUST #3: no diagnosticsMode → includeActiveDtcs must NOT be set.
     */
    @Test
    public void includeActiveDtcs_notSet_forRowWithoutDiagnosticsMode() throws Exception {
        Map<String, AttributeValue> row = timeRow("c-no-dtcs", "s4-no-dtcs", Arrays.asList(1));
        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan(Collections.singletonList(row)).outcomes.get(0);
        assertNull("row must be sent", out.notSentReason);
        assertFalse("includeActiveDtcs must be false when diagnosticsMode is absent",
                out.scheme.getIncludeActiveDtcs());
    }

    // ── MUST #4: fetch condition signals → condition-only signal_information ─────────

    /**
     * MUST #4: a signal used only in a fetch conditionBased expression (not in
     * signalsToCollect) must appear as a condition-only SignalInformation entry.
     * MUTANT-CHECK: if fetch condition signals were not added to signal_information,
     * the signal would be absent → size check fails ✓
     */
    @Test
    public void fetchConditionSignal_notCollected_getsConditionOnlyEntry() throws Exception {
        // signalsToCollect = [901]; conditionBased uses signal(40) → 40 NOT collected
        Map<String, AttributeValue> condBased = new LinkedHashMap<>();
        condBased.put("conditionExpression", AttributeValue.fromS("signal(40) > 5"));

        Map<String, AttributeValue> fetchEntry = buildFetchEntry("901", condBased, null);

        // signalsToCollect = [901] only; signal 40 NOT in collection
        Map<String, AttributeValue> row = timeRow("c-s4-condonly", "s4-cond-only-signal",
                Collections.singletonList(901));
        row.put("signalsToFetch", AttributeValue.fromL(
                Collections.singletonList(AttributeValue.fromM(fetchEntry))));

        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan(Collections.singletonList(row)).outcomes.get(0);
        assertNull("row must be sent: " + out.notSentReason, out.notSentReason);

        // Expect 2 SignalInformation entries: 901 (collected) + 40 (condition-only)
        // MUTANT-CHECK-FETCH-COND-SIGNAL: without MUST #4, only 1 entry → fails ✓
        assertEquals("must have 2 SignalInformation entries (901 collected + 40 condition-only)",
                2, out.scheme.getSignalInformationCount());

        boolean found40 = false;
        for (int i = 0; i < out.scheme.getSignalInformationCount(); i++) {
            SignalInformation si = out.scheme.getSignalInformation(i);
            if (si.getSignalId() == 40) {
                assertTrue("signal 40 must be condition-only", si.getConditionOnlySignal());
                found40 = true;
            }
        }
        assertTrue("signal 40 must appear in SignalInformation", found40);
    }

    /**
     * MUST #4: a fetch condition signal that IS already in signalsToCollect
     * must NOT get a duplicate condition-only entry.
     */
    @Test
    public void fetchConditionSignal_alreadyCollected_noExtraEntry() throws Exception {
        // signalsToCollect = [901, 40]; conditionBased uses signal(40) → 40 is already collected
        Map<String, AttributeValue> condBased = new LinkedHashMap<>();
        condBased.put("conditionExpression", AttributeValue.fromS("signal(40) > 5"));
        Map<String, AttributeValue> fetchEntry = buildFetchEntry("901", condBased, null);

        // signalsToCollect = [901, 40]; signal 40 IS collected
        Map<String, AttributeValue> row = timeRow("c-s4-both", "s4-both-collected",
                Arrays.asList(901, 40));
        row.put("signalsToFetch", AttributeValue.fromL(
                Collections.singletonList(AttributeValue.fromM(fetchEntry))));

        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan(Collections.singletonList(row)).outcomes.get(0);
        assertNull("row must be sent", out.notSentReason);

        // Expect exactly 2 SignalInformation entries (901 + 40, no duplicates)
        assertEquals("must have 2 SignalInformation entries (no duplicates)", 2,
                out.scheme.getSignalInformationCount());
        for (int i = 0; i < out.scheme.getSignalInformationCount(); i++) {
            SignalInformation si = out.scheme.getSignalInformation(i);
            if (si.getSignalId() == 40) {
                assertFalse("signal 40 is collected, must not be condition-only",
                        si.getConditionOnlySignal());
            }
        }
    }

    // ── W4: fetch condition window periods → fixed_window_period_ms ─────────────────────

    /**
     * W4: a fetch condition using last_window_avg(signal(40), 1000) must cause signal 40
     * to be built with fixed_window_period_ms=1000 in its SignalInformation.
     * MUTANT-CHECK-W4: without merging fetch window periods into windowPeriodMap,
     *   signal 40 would get fixed_window_period_ms=0 → test fails ✓
     */
    @Test
    public void fetchConditionWindow_signal40_getsCorrectWindowPeriod() throws Exception {
        Map<String, AttributeValue> condBased = new LinkedHashMap<>();
        condBased.put("conditionExpression",
                AttributeValue.fromS("last_window_avg(signal(40), 1000) > 5"));

        Map<String, AttributeValue> fetchEntry = buildFetchEntry("901", condBased, null);

        // signalsToCollect includes 40 so it's a collected (not condition-only) signal
        Map<String, AttributeValue> row = timeRow("c-s4-wnd", "s4-window-period",
                Arrays.asList(901, 40));
        row.put("signalsToFetch", AttributeValue.fromL(
                Collections.singletonList(AttributeValue.fromM(fetchEntry))));

        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = plan(Collections.singletonList(row)).outcomes.get(0);
        assertNull("row must be sent: " + out.notSentReason, out.notSentReason);

        boolean found = false;
        for (int i = 0; i < out.scheme.getSignalInformationCount(); i++) {
            SignalInformation si = out.scheme.getSignalInformation(i);
            if (si.getSignalId() == 40) {
                assertEquals("signal 40 must have fixed_window_period_ms=1000",
                        1000, si.getFixedWindowPeriodMs());
                found = true;
            }
        }
        assertTrue("signal 40 must appear in SignalInformation", found);
    }

    // ── W3/MUTANT-CHECK-W4-merge: condition-only signals in one ascending list ─────────

    /**
     * W3 / MUST #4 ordering: signals that are condition-only only (from both the collection
     * condition and fetch conditions) must appear in ONE ascending block by ID.
     *
     * <p>Setup: CONDITION_BASED row using signal(1) &amp;&amp; signal(100) in the collection
     * condition; fetch conditionBased uses signal(40).  Signal 40 sorts between 1 and 100.
     *
     * <p>MUTANT-CHECK-W4-merge: without merging fetch condition signals into the shared
     * {@code TreeSet}, signal 40 would be appended after the collection block, giving order
     * [1, 100, 40] instead of [1, 40, 100] → this test fails ✓
     */
    @Test
    public void fetchConditionOnlySignals_ascendingOrder() throws Exception {
        // signalsToCollect = [901]; collection condition uses signal(1) && signal(100)
        // → 1 and 100 are collection-condition-only.
        Map<String, AttributeValue> cs = new LinkedHashMap<>();
        cs.put("type",                AttributeValue.fromS("CONDITION_BASED"));
        cs.put("conditionExpression", AttributeValue.fromS("signal(1) > 0 && signal(100) > 0"));

        // fetch conditionBased uses signal(40) → 40 is fetch-condition-only (sorts between 1 and 100)
        Map<String, AttributeValue> condBased = new LinkedHashMap<>();
        condBased.put("conditionExpression", AttributeValue.fromS("signal(40) > 0"));

        Map<String, AttributeValue> fetchEntry = buildFetchEntry("901", condBased, null);

        Map<String, AttributeValue> row = new LinkedHashMap<>();
        row.put("campaignId",        AttributeValue.fromS("c-s4-order"));
        row.put("campaignName",      AttributeValue.fromS("s4-cond-order"));
        row.put("status",            AttributeValue.fromS("RUNNING"));
        row.put("targetArn",         AttributeValue.fromS("vehicle:" + VIN));
        row.put("decoderManifestId", AttributeValue.fromS(BASE_NAME));
        row.put("collectionScheme",  AttributeValue.fromM(cs));
        row.put("signalsToCollect",  AttributeValue.fromL(
                Collections.singletonList(AttributeValue.fromN("901"))));
        row.put("signalsToFetch",    AttributeValue.fromL(
                Collections.singletonList(AttributeValue.fromM(fetchEntry))));

        CampaignSyncProcessor.CarSyncPlan.RowOutcome out =
                plan(Collections.singletonList(row)).outcomes.get(0);
        assertNull("row must be sent: " + out.notSentReason, out.notSentReason);

        // Collect condition-only signal IDs in emission order
        List<Integer> condOnlyIds = new ArrayList<>();
        for (int i = 0; i < out.scheme.getSignalInformationCount(); i++) {
            SignalInformation si = out.scheme.getSignalInformation(i);
            if (si.getConditionOnlySignal()) {
                condOnlyIds.add(si.getSignalId());
            }
        }

        // Must be exactly three condition-only signals in ascending order: [1, 40, 100]
        assertEquals("must have 3 condition-only signal_information entries", 3, condOnlyIds.size());
        assertEquals("first condition-only must be signal 1 (ascending from collection cond)",
                1, (int) condOnlyIds.get(0));
        assertEquals("second condition-only must be signal 40 (fetch cond, in-order merge)",
                40, (int) condOnlyIds.get(1));
        assertEquals("third condition-only must be signal 100 (ascending from collection cond)",
                100, (int) condOnlyIds.get(2));
    }

    // ── Helpers ───────────────────────────────────────────────────────────────

    /** Build a DTC_QUERY fetch entry with either conditionBased or executionFrequencyMs trigger. */
    private static Map<String, AttributeValue> buildFetchEntry(
            String signalIdN,
            Map<String, AttributeValue> condBased,
            String freqMs) {
        Map<String, AttributeValue> entry = new LinkedHashMap<>();
        entry.put("signalId",     AttributeValue.fromN(signalIdN));
        entry.put("functionName", AttributeValue.fromS("DTC_QUERY"));
        entry.put("params", AttributeValue.fromL(Arrays.asList(
                AttributeValue.fromN("1"),
                AttributeValue.fromN("2"),
                AttributeValue.fromN("-1"))));
        if (condBased != null) {
            entry.put("conditionBased", AttributeValue.fromM(condBased));
        }
        if (freqMs != null) {
            entry.put("executionFrequencyMs", AttributeValue.fromN(freqMs));
        }
        return entry;
    }

    private static class NoopDdb implements DynamoDbClient {
        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }
}
