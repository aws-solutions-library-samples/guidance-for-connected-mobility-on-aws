package com.cms.telemetry;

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
 * CMS issue 2026-10-05-flink-replay-resurrects-remote-clears: FWTelemetryProcessor read
 * fw-telemetry-raw from earliest(), so every restart re-emitted the retained topic downstream
 * as new records. It now resumes from committed offsets, latest when there are none.
 */
public class FWTelemetryProcessorOffsetsTest {

    /** Same check as MaintenanceProcessorReplayGuardTest's: offsets markers tell the initializers apart. */
    @Test
    public void fwSourceStartsFromCommittedOffsetsWithLatestFallback() {
        OffsetsInitializer init = FWTelemetryProcessor.fwStartingOffsets();
        List<TopicPartition> tps = Arrays.asList(
                new TopicPartition("fw-telemetry-raw", 0), new TopicPartition("fw-telemetry-raw", 1));
        Map<TopicPartition, Long> offsets = init.getPartitionOffsets(tps, new Fixed(42L, 7L));
        for (TopicPartition tp : tps) {
            assertEquals("partition " + tp + " must start at the committed offset",
                    Long.valueOf(KafkaPartitionSplit.COMMITTED_OFFSET), offsets.get(tp));
        }
        assertEquals("no committed offset: start at the tail, not the retained history",
                OffsetResetStrategy.LATEST, init.getAutoOffsetResetStrategy());
    }

    /** The source is built with that initializer, and nothing else sets starting offsets. */
    @Test
    public void sourceUsesFwStartingOffsets() throws Exception {
        String src = new String(Files.readAllBytes(Paths.get(
                "src/main/java/com/cms/telemetry/FWTelemetryProcessor.java")), StandardCharsets.UTF_8);
        int first = src.indexOf(".setStartingOffsets(");
        assertTrue("a starting-offsets call exists", first > 0);
        assertTrue("the source starts from fwStartingOffsets()",
                src.startsWith(".setStartingOffsets(fwStartingOffsets())", first));
        assertEquals("only one setStartingOffsets call in the file", -1, src.indexOf(".setStartingOffsets(", first + 1));
        assertFalse("no earliest() left in the file", src.contains("OffsetsInitializer.earliest()"));
    }

    /** Offsets retriever stub: committed offsets resolve to the given values; end/begin offsets likewise. */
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
