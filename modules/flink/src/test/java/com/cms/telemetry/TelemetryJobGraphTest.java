// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;

import java.lang.reflect.Field;

import org.junit.Test;

/**
 * Builds the whole job of each live-path app FWE parity 2b changes (FWTelemetryProcessor, EventDrivenTelemetryProcessor)
 * through its own {@code execute(args)} and runs the checks Flink runs before and when the job starts
 * ({@link JobGraphHarness}): the ClosureCleaner, the JobGraph serialized on submit, and every operator deserialized as
 * a TaskManager does. On 2026-12-05 a non-serializable sink field passed every unit test and failed only when campaign
 * sync started on staging (issues/2026-12-05-campaign-sync-agent-features-not-serializable; CampaignSyncJobGraphTest
 * covers that app).
 *
 * <p>2b's settings ({@code late.upload.threshold.seconds}, {@code live.max.age.seconds}; deployment/config/fwe_lake.yaml,
 * written by flink_stack.py) are passed at values other than the code defaults and read back from the deserialized
 * functions, so a key the Java reads differently from the one the stack writes fails here.
 */
public class TelemetryJobGraphTest {

    private static final String JAAS = "software.amazon.msk.auth.iam.IAMLoginModule required;";

    private static boolean hasOperator(JobGraphHarness.Started job, String name) {
        return job.operatorNames.stream().anyMatch(n -> n.contains(name));
    }

    @Test
    public void fwTelemetryProcessorJobStartsWithTheConfiguredLateThreshold() throws Exception {
        JobGraphHarness.Started job = JobGraphHarness.runMain(() -> FWTelemetryProcessor.execute(new String[] {
                "--bootstrap.servers", "b-1.example:9098,b-2.example:9098",
                "--sasl.jaas.config", JAAS,
                "--group.id", "cms-staging-fw-telemetry-processor",
                "--TABLE_NAME", "cms-staging-storage-vehicles",
                "--DECODER_TABLE", "cms-staging-decoder-manifest",
                "--aws.region", "us-west-2",
                // Not the 900 s default (LATE_UPLOAD_THRESHOLD_DEFAULT_SECONDS).
                "--late.upload.threshold.seconds", "1200"}));
        assertTrue("the decoder and its Kafka sink are in the job: " + job.operatorNames,
                hasOperator(job, "Kafka Preprocessed Sink"));
        assertEquals(1_200_000L, job.only(FWTelemetryProcessor.FWDecodeFunction.class).lateUploadThresholdMs);
    }

    @Test
    public void eventDrivenTelemetryProcessorJobStartsWithTheConfiguredLiveMaxAge() throws Exception {
        JobGraphHarness.Started job = JobGraphHarness.runMain(() -> EventDrivenTelemetryProcessor.execute(new String[] {
                "--bootstrap.servers", "b-1.example:9098,b-2.example:9098",
                "--sasl.jaas.config", JAAS,
                "--REDIS_ENDPOINT", "redis.example",
                "--aws.region", "us-west-2",
                "--DEPLOYMENT_STAGE", "staging",
                "--TABLE_NAME", "cms-staging-storage-vehicles",
                "--FLEET_ENROLLMENT_TABLE", "cms-staging-storage-fleet-enrollment",
                // Not the 172,800 s default.
                "--live.max.age.seconds", "86400"}));
        for (String sink : new String[] {"Processed Telemetry Sink", "Trip Events Sink", "Safety Telemetry Sink",
                "Maintenance Telemetry Sink", "Per-Fleet Telemetry Sink"}) {
            assertTrue(sink + " is in the job: " + job.operatorNames, hasOperator(job, sink));
        }
        Object writer = job.only(EventDrivenTelemetryProcessor.RedisWriterFunction.class);
        Field maxAge = EventDrivenTelemetryProcessor.RedisWriterFunction.class.getDeclaredField("liveMaxAgeSec");
        maxAge.setAccessible(true);
        assertEquals(86_400L, maxAge.getLong(writer));
    }
}
