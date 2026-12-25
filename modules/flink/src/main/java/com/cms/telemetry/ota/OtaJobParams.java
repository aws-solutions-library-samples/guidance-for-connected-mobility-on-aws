// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import java.io.IOException;
import java.util.HashMap;
import java.util.Map;
import java.util.Properties;

import org.apache.flink.api.java.utils.ParameterTool;
import org.apache.flink.streaming.api.environment.LocalStreamEnvironment;
import org.apache.flink.streaming.api.environment.StreamExecutionEnvironment;

import com.amazonaws.services.kinesisanalytics.runtime.KinesisAnalyticsRuntime;

/**
 * Parameters for the OTA jobs' {@code main()}: on Managed Flink, property group {@code consumer.config.0} (the keys
 * the CDK app sets, spec "Flink apps"); in a local environment (tests, a laptop run), the command-line arguments.
 * Same rule as CampaignSyncProcessor.loadParams.
 */
final class OtaJobParams {

    static final String PROPERTY_GROUP = "consumer.config.0";

    private OtaJobParams() {
    }

    static ParameterTool load(String[] args, StreamExecutionEnvironment env) throws IOException {
        if (env instanceof LocalStreamEnvironment) {
            return ParameterTool.fromArgs(args);
        }
        Properties p = KinesisAnalyticsRuntime.getApplicationProperties().get(PROPERTY_GROUP);
        if (p == null) {
            throw new IllegalStateException(PROPERTY_GROUP + " not found");
        }
        Map<String, String> map = new HashMap<>();
        p.forEach((k, v) -> map.put((String) k, (String) v));
        return ParameterTool.fromMap(map);
    }
}
