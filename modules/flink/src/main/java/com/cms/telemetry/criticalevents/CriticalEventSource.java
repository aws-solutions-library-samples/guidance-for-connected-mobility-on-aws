// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import org.apache.flink.api.common.serialization.SimpleStringSchema;
import org.apache.flink.connector.kafka.source.KafkaSource;
import org.apache.flink.connector.kafka.source.enumerator.initializer.OffsetsInitializer;
import org.apache.kafka.clients.consumer.OffsetResetStrategy;

import java.util.Properties;

/**
 * The engine's Kafka source (spec D1). Implemented by T3.1. It starts from the group's committed offsets with LATEST
 * as the reset, as {@code FWTelemetryProcessor.fwStartingOffsets()} does, so a restart never replays the retained
 * topic into history episodes (issues 2026-09-25 and 2026-10-05).
 */
public final class CriticalEventSource {
    public static final String TOPIC = "cms-telemetry-preprocessed";
    public static final String DEFAULT_GROUP_ID = "critical-event-engine-group";

    private CriticalEventSource() {}

    /** {@code OffsetsInitializer.committedOffsets(OffsetResetStrategy.LATEST)}. */
    public static OffsetsInitializer startingOffsets() {
        return OffsetsInitializer.committedOffsets(OffsetResetStrategy.LATEST);
    }

    /** The source: {@link #TOPIC}, the given group, {@link #startingOffsets()}, string values. */
    public static KafkaSource<String> build(String bootstrapServers, String groupId, Properties kafkaProps) {
        return KafkaSource.<String>builder()
                .setBootstrapServers(bootstrapServers)
                .setTopics(TOPIC)
                .setGroupId(groupId)
                .setStartingOffsets(startingOffsets())
                .setValueOnlyDeserializer(new SimpleStringSchema())
                .setProperties(kafkaProps)
                .build();
    }
}
