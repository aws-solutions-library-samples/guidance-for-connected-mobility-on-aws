// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import org.apache.flink.connector.kafka.source.enumerator.initializer.OffsetsInitializer;
import org.apache.flink.connector.kafka.source.split.KafkaPartitionSplit;
import org.apache.kafka.clients.consumer.OffsetResetStrategy;
import org.apache.kafka.common.TopicPartition;
import org.junit.Test;

import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.util.Arrays;
import java.util.Collection;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

import static org.junit.Assert.*;

/**
 * T1.3c: CriticalEventSource offset and literal checks (mirrors FWTelemetryProcessorOffsetsTest pattern).
 */
public class CriticalEventSourceTest {

    @Test
    public void topicAndGroupIdLiterals() {
        assertEquals("cms-telemetry-preprocessed", CriticalEventSource.TOPIC);
        assertEquals("critical-event-engine-group", CriticalEventSource.DEFAULT_GROUP_ID);
    }

    @Test
    public void startingOffsetsResolvesToCommittedWithLatestFallback() {
        OffsetsInitializer init = CriticalEventSource.startingOffsets();
        List<TopicPartition> tps = Arrays.asList(
                new TopicPartition("cms-telemetry-preprocessed", 0),
                new TopicPartition("cms-telemetry-preprocessed", 1));
        Map<TopicPartition, Long> offsets = init.getPartitionOffsets(tps, new Fixed(55L, 3L));
        for (TopicPartition tp : tps) {
            assertEquals("partition " + tp + " must start at the committed offset",
                    Long.valueOf(KafkaPartitionSplit.COMMITTED_OFFSET), offsets.get(tp));
        }
        assertEquals("no committed offset: start at the tail, not retained history",
                OffsetResetStrategy.LATEST, init.getAutoOffsetResetStrategy());
    }

    @Test
    public void sourceFileCallsSetStartingOffsetsOnce() throws Exception {
        String src = new String(Files.readAllBytes(Paths.get(
                "src/main/java/com/cms/telemetry/criticalevents/CriticalEventSource.java")),
                StandardCharsets.UTF_8);
        // Skip (not fail) until T3.1 implements build() — the stub comment is the sentinel
        org.junit.Assume.assumeFalse("T3.1 build() stub still present; deferred source-text check",
                src.contains("stub: T3.1"));
        int first = src.indexOf(".setStartingOffsets(");
        assertTrue("a setStartingOffsets call exists in CriticalEventSource.java", first > 0);
        assertTrue("setStartingOffsets uses startingOffsets()",
                src.startsWith(".setStartingOffsets(startingOffsets())", first));
        assertEquals("only one setStartingOffsets call in the file",
                -1, src.indexOf(".setStartingOffsets(", first + 1));
        assertFalse("no OffsetsInitializer.earliest() in the file",
                src.contains("OffsetsInitializer.earliest()"));
        assertFalse("no OffsetsInitializer.latest() in the file",
                src.contains("OffsetsInitializer.latest()"));
    }

    // ── Stub for PartitionOffsetsRetriever ──────────────────────────────────

    private static final class Fixed implements OffsetsInitializer.PartitionOffsetsRetriever {
        private final long end, begin;
        Fixed(long end, long begin) { this.end = end; this.begin = begin; }
        private Map<TopicPartition, Long> all(Collection<TopicPartition> tps, long v) {
            Map<TopicPartition, Long> m = new HashMap<>();
            for (TopicPartition tp : tps) m.put(tp, v);
            return m;
        }
        @Override public Map<TopicPartition, Long> committedOffsets(Collection<TopicPartition> tps) { return all(tps, end); }
        @Override public Map<TopicPartition, Long> endOffsets(Collection<TopicPartition> tps) { return all(tps, end); }
        @Override public Map<TopicPartition, Long> beginningOffsets(Collection<TopicPartition> tps) { return all(tps, begin); }
        @Override public Map<TopicPartition, org.apache.kafka.clients.consumer.OffsetAndTimestamp> offsetsForTimes(
                Map<TopicPartition, Long> ts) { return new HashMap<>(); }
    }
}
