// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;

import java.util.HashMap;
import java.util.Map;

import org.apache.flink.api.java.utils.ParameterTool;
import org.apache.flink.runtime.jobgraph.JobGraph;
import org.apache.flink.streaming.api.environment.StreamExecutionEnvironment;
import org.junit.Test;

/**
 * Builds the CampaignSyncProcessor job exactly as main() does (CampaignSyncProcessor.buildJob) and turns it into the
 * JobGraph Flink submits, then serializes that JobGraph. That runs every check Flink runs before a job starts: the
 * serializability check in addSink, the operator factories, the source. On 2026-12-05 a sink field that wasn't
 * serializable (AgentFeatures) passed every unit test and failed only when the job started on staging
 * (issues/2026-12-05-campaign-sync-agent-features-not-serializable). Any operator added to main() later (2b, Group 11,
 * stage 4, sim scenarios) is covered here because the test calls main()'s own code.
 */
public class CampaignSyncJobGraphTest {

    /** The application properties staging runs with (consumer.config.0), with the agent settings both ways. */
    private static ParameterTool stagingLikeParams(boolean featuresOn) {
        Map<String, String> p = new HashMap<>();
        p.put("PROCESSOR_TYPE", "CampaignSyncProcessor");
        p.put("bootstrap.servers", "b-1.example:9098,b-2.example:9098");
        p.put("group.id", "cms-staging-campaign-sync-processor");
        p.put("input.topic", "fw-checkin");
        p.put("campaigns.table", "cms-staging-campaigns");
        p.put("decoder.table", "cms-staging-decoder-manifest");
        // retire D3: the per-car resolver is required, so every job staging runs carries the model-manifest table
        p.put("MODEL_MANIFEST_TABLE", "cms-staging-model-manifest");
        p.put("fwe.config.bucket", "example-bucket");
        p.put("iot.endpoint", "example-ats.iot.us-west-2.amazonaws.com");
        p.put("REDIS_ENDPOINT", "redis.example");
        p.put("aws.region", "us-west-2");
        p.put("lks.sync.enabled", "true");
        p.put("lks.templates.table", "cms-staging-state-templates");
        p.put("lks.vehicle.state.table", "cms-staging-lks-vehicle-state");
        p.put("fwe.feature.custom_function_examples", Boolean.toString(featuresOn));
        p.put("fwe.feature.named_signal_interface", Boolean.toString(featuresOn));
        p.put("fwe.feature.store_and_forward", "false");
        p.put("fwe.snf.max_partition_bytes", "104857600");
        p.put("fwe.snf.max_car_bytes", "524288000");
        p.put("fwe.snf.max_time_to_live_seconds", "2592000");
        // 2b T8.3 (fwe_collection_profiles.yaml limits.cms_sample_buffer_cap). Not the 3,000 default, so the value read
        // back from the deserialized sink shows the property reached it.
        p.put("fwe.sample_buffer_cap", "2500");
        return ParameterTool.fromMap(p);
    }

    /** Builds main()'s job, runs the submit- and start-side checks (JobGraphHarness), returns the sink's features. */
    private static AgentFeatures buildAndSubmitShape(ParameterTool params) throws Exception {
        StreamExecutionEnvironment env = StreamExecutionEnvironment.getExecutionEnvironment();
        CampaignSyncProcessor.buildJob(env, params);
        JobGraph jobGraph = env.getStreamGraph().getJobGraph();
        // The client sends the JobGraph serialized; the TaskManager deserializes the sink (review g8c W1).
        JobGraphHarness.Started job = JobGraphHarness.check(jobGraph);
        assertTrue("main()'s job has its sink: " + job.operatorNames,
                job.operatorNames.stream().anyMatch(n -> n.contains("Campaign Sync IoT Publisher")));
        CampaignSyncProcessor.CampaignSyncSink sink = job.only(CampaignSyncProcessor.CampaignSyncSink.class);
        java.lang.reflect.Field field = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredField("features");
        field.setAccessible(true);
        return (AgentFeatures) field.get(sink);
    }

    @Test
    public void mainJobBuildsWithTheFeaturesOff() throws Exception {
        AgentFeatures f = buildAndSubmitShape(stagingLikeParams(false));
        assertEquals(false, f.customFunctionExamples);
        assertEquals(2_500, f.sampleBufferCap);
    }

    @Test
    public void mainJobBuildsWithTheFeaturesOn() throws Exception {
        AgentFeatures f = buildAndSubmitShape(stagingLikeParams(true));
        assertEquals(true, f.customFunctionExamples);
        assertEquals(2_500, f.sampleBufferCap);
    }

    @Test
    public void mainJobBuildsWithNoAgentProperties() throws Exception {
        // An app updated by a JAR swap before its properties: AgentFeatures.fromParams falls back to off / 0.
        Map<String, String> p = new HashMap<>(stagingLikeParams(false).toMap());
        p.keySet().removeIf(k -> k.startsWith("fwe.feature.") || k.startsWith("fwe.snf.") || k.startsWith("fwe.sample_"));
        AgentFeatures f = buildAndSubmitShape(ParameterTool.fromMap(p));
        assertEquals(false, f.customFunctionExamples);
        assertEquals(AgentFeatures.DEFAULT_SAMPLE_BUFFER_CAP, f.sampleBufferCap);
    }

    /**
     * 2c deploy step 5.3 adds MODEL_MANIFEST_TABLE and VEHICLE_CAMPAIGN_STATUS_TABLE to the property group. The per-car
     * config the sink is built with (CampaignSyncSink.applyParams, through newSink) must survive the JobGraph's
     * serialize/deserialize (merge of 2b, 2026-12-06); retire D3 removed the single-binary path and the baseline name.
     */
    @Test
    public void mainJobBuildsWithThePerModelConfig() throws Exception {
        Map<String, String> p = new HashMap<>(stagingLikeParams(false).toMap());
        p.put("MODEL_MANIFEST_TABLE", "cms-staging-model-manifest");
        p.put("VEHICLE_CAMPAIGN_STATUS_TABLE", "cms-staging-vehicle-campaign-status");
        StreamExecutionEnvironment env = StreamExecutionEnvironment.getExecutionEnvironment();
        CampaignSyncProcessor.buildJob(env, ParameterTool.fromMap(p));
        JobGraphHarness.Started job = JobGraphHarness.check(env.getStreamGraph().getJobGraph());
        CampaignSyncProcessor.CampaignSyncSink sink = job.only(CampaignSyncProcessor.CampaignSyncSink.class);
        assertEquals("cms-staging-model-manifest", readField(sink, "modelManifestTable"));
        assertEquals("cms-staging-decoder-manifest", readField(sink, "decoderManifestTable"));
        assertEquals("cms-staging-vehicle-campaign-status", readField(sink, "vehicleCampaignStatusTable"));
    }

    /**
     * retire CMS-FLEET-MODEL D3: the legacy single-binary path (getManifestInfo() when no PerCarManifestResolver is
     * wired) is gone. A job whose properties leave out MODEL_MANIFEST_TABLE cannot build the resolver, so it must fail
     * when main()'s job is built (CampaignSyncSink.newSink / applyParams), naming the resolver's config, rather than
     * run on the retired fallback.
     */
    @Test
    public void jobWithoutResolver_failsAtStart() throws Exception {
        Map<String, String> p = new HashMap<>(stagingLikeParams(false).toMap());
        p.remove("MODEL_MANIFEST_TABLE");
        p.put("VEHICLE_CAMPAIGN_STATUS_TABLE", "cms-staging-vehicle-campaign-status");
        try {
            StreamExecutionEnvironment env = StreamExecutionEnvironment.getExecutionEnvironment();
            CampaignSyncProcessor.buildJob(env, ParameterTool.fromMap(p));
            JobGraphHarness.check(env.getStreamGraph().getJobGraph());
        } catch (IllegalStateException e) {
            String msg = String.valueOf(e.getMessage());
            assertTrue("start-up failure must name the per-car resolver's config; got: " + msg,
                    msg.contains("MODEL_MANIFEST_TABLE") || msg.toLowerCase(java.util.Locale.ROOT).contains("resolver"));
            return;
        }
        org.junit.Assert.fail("expected IllegalStateException at job start: no PerCarManifestResolver "
                + "(MODEL_MANIFEST_TABLE unset) must not fall back to getManifestInfo()");
    }

    /**
     * retire CMS-FLEET-MODEL D3: FWE_BASELINE_DECODER_MANIFEST is no longer read. Form used: no field of the sink whose
     * name contains "baseline" may hold the property's value (passes once the field is deleted or no longer set).
     */
    @Test
    public void noBaselineManifestParameterRead() throws Exception {
        Map<String, String> p = new HashMap<>(stagingLikeParams(false).toMap());
        p.put("MODEL_MANIFEST_TABLE", "cms-staging-model-manifest");
        p.put("FWE_BASELINE_DECODER_MANIFEST", "x");
        CampaignSyncProcessor.CampaignSyncSink sink = CampaignSyncProcessor.CampaignSyncSink.newSink(
                ParameterTool.fromMap(p), AgentFeatures.CMS_BASELINE);
        for (java.lang.reflect.Field f : CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredFields()) {
            if (!f.getName().toLowerCase(java.util.Locale.ROOT).contains("baseline")) continue;
            if (java.lang.reflect.Modifier.isStatic(f.getModifiers()) && f.getType().isPrimitive()) continue;
            f.setAccessible(true);
            Object v = java.lang.reflect.Modifier.isStatic(f.getModifiers()) ? f.get(null) : f.get(sink);
            org.junit.Assert.assertNotEquals("sink field " + f.getName()
                    + " must not take FWE_BASELINE_DECODER_MANIFEST's value", "x", v);
        }
    }

    private static Object readField(Object o, String name) throws Exception {
        java.lang.reflect.Field field = o.getClass().getDeclaredField(name);
        field.setAccessible(true);
        return field.get(o);
    }
}
