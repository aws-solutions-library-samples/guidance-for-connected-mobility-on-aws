// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNotNull;

import java.util.HashMap;
import java.util.Map;

import org.apache.flink.api.common.ExecutionConfig;
import org.apache.flink.api.java.ClosureCleaner;
import org.apache.flink.api.java.utils.ParameterTool;
import org.apache.flink.util.InstantiationUtil;
import org.junit.Test;

/**
 * The sink main() builds must pass the serializability check Flink runs in addSink, and survive a serialize /
 * deserialize round trip with its settings intact. Every other test builds the sink directly, so before this test
 * a non-serializable field (AgentFeatures, 2026-12-05) passed the whole suite and failed only when the job started on
 * staging (issues/2026-12-05-campaign-sync-agent-features-not-serializable).
 */
public class CampaignSyncSinkSerializableTest {

    private static CampaignSyncProcessor.CampaignSyncSink mainSink() {
        Map<String, String> p = new HashMap<>();
        p.put("fwe.feature.custom_function_examples", "true");
        p.put("fwe.feature.named_signal_interface", "true");
        p.put("fwe.feature.store_and_forward", "false");
        p.put("fwe.snf.max_partition_bytes", "104857600");
        p.put("fwe.snf.max_car_bytes", "524288000");
        p.put("fwe.snf.max_time_to_live_seconds", "2592000");
        // 2b T8.3: the per-signal sample buffer cap. Not the 3,000 default, so a field that doesn't survive the
        // round trip (transient, or dropped by fromParams) reads back as something else.
        p.put("fwe.sample_buffer_cap", "2500");
        AgentFeatures features = AgentFeatures.fromParams(ParameterTool.fromMap(p));
        // The same full constructor main() calls (LKS settings and the agent features).
        return new CampaignSyncProcessor.CampaignSyncSink("cms-staging-campaigns", "bucket", "us-west-2",
                "iot.example", "redis.example", true, "templates", "lks-state", features);
    }

    @Test
    public void sinkPassesFlinksAddSinkSerializabilityCheck() {
        // DataStream.addSink -> clean(...) -> ClosureCleaner.clean(f, RECURSIVE, true): the call that threw
        // "InvalidProgramException: ...AgentFeatures... is not serializable" on staging.
        ClosureCleaner.clean(mainSink(), ExecutionConfig.ClosureCleanerLevel.RECURSIVE, true);
    }

    @Test
    public void sinkRoundTripsWithItsFeatures() throws Exception {
        byte[] bytes = InstantiationUtil.serializeObject(mainSink());
        CampaignSyncProcessor.CampaignSyncSink back =
                InstantiationUtil.deserializeObject(bytes, getClass().getClassLoader());
        assertNotNull(back);
        java.lang.reflect.Field field = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredField("features");
        field.setAccessible(true);
        AgentFeatures f = (AgentFeatures) field.get(back);
        assertEquals(true, f.customFunctionExamples);
        assertEquals(true, f.namedSignalInterface);
        assertEquals(false, f.storeAndForward);
        assertEquals(2_592_000L, f.maxTimeToLiveSeconds);
        assertEquals(104_857_600L, f.maxPartitionBytes);
        assertEquals(524_288_000L, f.maxCarBytes);
        assertEquals(2_500, f.sampleBufferCap);
    }

    @Test
    public void allOffRoundTrips() throws Exception {
        AgentFeatures back = InstantiationUtil.deserializeObject(
                InstantiationUtil.serializeObject(AgentFeatures.ALL_OFF), getClass().getClassLoader());
        assertEquals(false, back.customFunctionExamples);
        assertEquals(false, back.storeAndForward);
        assertEquals(AgentFeatures.DEFAULT_SAMPLE_BUFFER_CAP, back.sampleBufferCap);
    }
}
