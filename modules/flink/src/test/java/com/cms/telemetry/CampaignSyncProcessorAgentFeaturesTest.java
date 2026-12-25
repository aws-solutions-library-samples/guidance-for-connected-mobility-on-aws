// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.DecoderManifestOuterClass.*;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.lang.reflect.Field;
import java.util.*;

import static org.junit.Assert.*;

/**
 * T5.1b end-to-end tests: AgentFeatures and stringSignalIds flow through planForCar.
 *
 * <p>Mutant-catching tests:
 * <ul>
 *   <li>M1 (processor always uses ALL_OFF): {@link #customFunctionFeature_passedToValidator_rowAccepted}
 *       builds a sink with {@code customFunctionExamples=true}.  If the sink always passes
 *       {@code ALL_OFF}, the custom-function row is refused with FEATURE_CUSTOM_FUNCTION → test fails ✓
 *   <li>M2 (stringSignalIds left empty): {@link #stringSignalInCondition_refused}
 *       builds a manifest with a STRING-typed CAN signal and a row that uses that signal
 *       in its condition.  If {@code stringSignalIds} is never populated, the row passes
 *       validation instead of being refused with CONDITION_SIGNAL_STRING → test fails ✓
 * </ul>
 */
public class CampaignSyncProcessorAgentFeaturesTest {

    private static final String VIN       = "WBADT43452G296403";
    private static final String SYNC_ID   = "meridian-azimuth-v1@d709385d19c5";
    private static final String BASE_NAME = "meridian-azimuth-v1";

    // ── ManifestInfo helpers ──────────────────────────────────────────────────

    /**
     * Builds a ManifestInfo from a DecoderManifest proto where signal {@code stringId}
     * is a CAN signal with {@code primitive_type = STRING}, and signal {@code numericId}
     * is a plain (FLOAT64) CAN signal.
     *
     * <p>Delegates to {@link CampaignSyncProcessor#parseManifest} so the real STRING-collection
     * code path runs; using the 4-arg constructor would leave {@code stringSignalIds} empty.
     */
    private static CampaignSyncProcessor.ManifestInfo manifestWithStringSignal(
            int stringId, int numericId) throws Exception {
        byte[] bytes = DecoderManifest.newBuilder()
                .setSyncId(SYNC_ID)
                .addCanSignals(CANSignal.newBuilder()
                        .setSignalId(stringId)
                        .setPrimitiveType(PrimitiveType.STRING)
                        .build())
                .addCanSignals(CANSignal.newBuilder()
                        .setSignalId(numericId)
                        .build())   // FLOAT64 by default
                .build()
                .toByteArray();
        return CampaignSyncProcessor.parseManifest(bytes);
    }

    /** ManifestInfo with a single numeric signal (no STRING signals). */
    private static CampaignSyncProcessor.ManifestInfo numericOnlyManifest(int signalId) {
        byte[] bytes = DecoderManifest.newBuilder()
                .setSyncId(SYNC_ID)
                .addCanSignals(CANSignal.newBuilder().setSignalId(signalId).build())
                .build()
                .toByteArray();
        return new CampaignSyncProcessor.ManifestInfo(bytes, SYNC_ID, BASE_NAME,
                Collections.unmodifiableSet(new HashSet<>(Collections.singletonList(signalId))));
    }

    // ── Row helpers ───────────────────────────────────────────────────────────

    private static Map<String, AttributeValue> condRow(
            String campaignId, String campaignName, String manifestId,
            String expression, int... signalIds) {
        Map<String, AttributeValue> row = new HashMap<>();
        row.put("campaignId",        AttributeValue.fromS(campaignId));
        row.put("campaignName",      AttributeValue.fromS(campaignName));
        row.put("status",            AttributeValue.fromS("RUNNING"));
        row.put("targetArn",         AttributeValue.fromS("vehicle:" + VIN));
        // retire D4: rows carry no legacy decoderManifestId; a BASE_NAME argument means "no field", any other
        // value is a legacy id (→ LEGACY_MANIFEST_ID)
        if (manifestId != null && !manifestId.equals(BASE_NAME)) {
            row.put("decoderManifestId", AttributeValue.fromS(manifestId));
        }
        Map<String, AttributeValue> cs = new HashMap<>();
        cs.put("type",                AttributeValue.fromS("CONDITION_BASED"));
        cs.put("conditionExpression", AttributeValue.fromS(expression));
        cs.put("triggerMode",         AttributeValue.fromS("RISING_EDGE"));
        cs.put("minimumIntervalMs",   AttributeValue.fromN("0"));
        row.put("collectionScheme", AttributeValue.fromM(cs));
        List<AttributeValue> sigs = new ArrayList<>();
        for (int s : signalIds) sigs.add(AttributeValue.fromN(String.valueOf(s)));
        row.put("signalsToCollect", AttributeValue.fromL(sigs));
        return row;
    }

    // ── Sink builder ──────────────────────────────────────────────────────────

    private static CampaignSyncProcessor.CampaignSyncSink buildSink(AgentFeatures features)
            throws Exception {
        CampaignSyncProcessor.CampaignSyncSink sink =
                new CampaignSyncProcessor.CampaignSyncSink(
                        "test-campaigns", "test-bucket", "us-east-2", "", "", features);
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

    // ─────────────────────────────────────────────────────────────────────────
    // M1-catching: features are passed to the validator (not always ALL_OFF)
    //
    // Build a sink with customFunctionExamples=true and a row whose condition uses
    // custom_function('abs', signal(1)) > 0.0.  With the feature enabled, the row
    // must be SENT.  If the processor always passes ALL_OFF, the validator refuses
    // it with FEATURE_CUSTOM_FUNCTION → notSentReason != null → test fails ✓
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void customFunctionFeature_passedToValidator_rowAccepted() throws Exception {
        // signal 1 is numeric; custom_function('abs', signal(1)) > 0.0 requires feature
        CampaignSyncProcessor.ManifestInfo m = numericOnlyManifest(1);
        Map<String, AttributeValue> row = condRow(
                "c-custom", "custom-fn-campaign", BASE_NAME,
                "custom_function('abs', signal(1)) > 0.0", 1);

        // Feature ON → row must be sent
        CampaignSyncProcessor.CampaignSyncSink sinkOn =
                buildSink(new AgentFeatures(true, false, false));
        CampaignSyncProcessor.CarSyncPlan planOn = sinkOn.planForCar(VIN,
                Collections.singletonList(row), m);
        assertEquals(1, planOn.outcomes.size());
        // M1 MUTANT catch: if features are always ALL_OFF, row is refused here ✓
        assertNull("row must be sent when customFunctionExamples=true",
                planOn.outcomes.get(0).notSentReason);

        // Sanity: same row is refused when feature is OFF (control case)
        CampaignSyncProcessor.CampaignSyncSink sinkOff =
                buildSink(AgentFeatures.ALL_OFF);
        CampaignSyncProcessor.CarSyncPlan planOff = sinkOff.planForCar(VIN,
                Collections.singletonList(row), m);
        assertEquals(1, planOff.outcomes.size());
        assertNotNull("row must be refused when customFunctionExamples=false",
                planOff.outcomes.get(0).notSentReason);
        assertTrue("refused reason must cite FEATURE_CUSTOM_FUNCTION",
                planOff.outcomes.get(0).notSentReason.contains(
                        CampaignSchemeValidator.FEATURE_CUSTOM_FUNCTION));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // M2-catching: stringSignalIds from parseManifest are passed to the validator
    //
    // CAN signal 42 has primitive_type=STRING in the manifest; a row whose condition
    // references signal(42) must be refused with CONDITION_SIGNAL_STRING.  If
    // stringSignalIds is always left empty, the row passes → test fails ✓
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void stringSignalInCondition_refused() throws Exception {
        // signal 42 is STRING; signal 1 is numeric
        CampaignSyncProcessor.ManifestInfo m = manifestWithStringSignal(42, 1);

        // Precondition: parseManifest populated stringSignalIds correctly
        assertTrue("signal 42 must be in stringSignalIds", m.stringSignalIds.contains(42));
        assertFalse("signal 1 must NOT be in stringSignalIds", m.stringSignalIds.contains(1));

        // Row whose condition uses the STRING signal
        Map<String, AttributeValue> row = condRow(
                "c-str", "string-sig-campaign", BASE_NAME,
                "signal(42) > 0.0", 1, 42);

        CampaignSyncProcessor.CampaignSyncSink sink = buildSink(AgentFeatures.ALL_OFF);
        CampaignSyncProcessor.CarSyncPlan plan = sink.planForCar(VIN,
                Collections.singletonList(row), m);
        assertEquals(1, plan.outcomes.size());
        String reason = plan.outcomes.get(0).notSentReason;
        // M2 MUTANT catch: if stringSignalIds is empty, reason is null → assertion below fails ✓
        assertNotNull("row using STRING signal in condition must be refused", reason);
        assertTrue("refused reason must cite CONDITION_SIGNAL_STRING",
                reason.contains("CONDITION_SIGNAL_STRING"));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Minimal no-op DDB for sink setup
    // ─────────────────────────────────────────────────────────────────────────

    private static final class NoopDdb implements software.amazon.awssdk.services.dynamodb.DynamoDbClient {
        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
        @Override public software.amazon.awssdk.services.dynamodb.model.ScanResponse scan(
                software.amazon.awssdk.services.dynamodb.model.ScanRequest r) {
            return software.amazon.awssdk.services.dynamodb.model.ScanResponse.builder()
                    .items(Collections.emptyList()).build();
        }
        @Override public software.amazon.awssdk.services.dynamodb.model.UpdateItemResponse updateItem(
                software.amazon.awssdk.services.dynamodb.model.UpdateItemRequest r) {
            return software.amazon.awssdk.services.dynamodb.model.UpdateItemResponse.builder().build();
        }
        @Override public software.amazon.awssdk.services.dynamodb.model.QueryResponse query(
                software.amazon.awssdk.services.dynamodb.model.QueryRequest r) {
            return software.amazon.awssdk.services.dynamodb.model.QueryResponse.builder()
                    .items(Collections.emptyList()).build();
        }
        @Override public software.amazon.awssdk.services.dynamodb.model.GetItemResponse getItem(
                software.amazon.awssdk.services.dynamodb.model.GetItemRequest r) {
            return software.amazon.awssdk.services.dynamodb.model.GetItemResponse.builder()
                    .item(Collections.emptyMap()).build();
        }
    }
}
