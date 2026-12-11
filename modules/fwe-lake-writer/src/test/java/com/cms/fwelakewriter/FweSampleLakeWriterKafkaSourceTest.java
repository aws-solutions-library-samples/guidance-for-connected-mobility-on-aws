package com.cms.fwelakewriter;

import org.apache.flink.connector.kafka.source.KafkaSource;
import org.apache.flink.connector.kafka.source.enumerator.initializer.OffsetsInitializer;
import org.apache.flink.connector.kafka.source.split.KafkaPartitionSplit;
import org.apache.kafka.clients.consumer.OffsetResetStrategy;
import org.apache.kafka.common.TopicPartition;
import org.junit.jupiter.api.Test;

import java.lang.reflect.Field;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.util.Arrays;
import java.util.Collection;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Properties;

import static org.junit.jupiter.api.Assertions.*;

/**
 * Unit tests for {@link FweSampleLakeWriter#kafkaSource(FweSampleLakeWriter.Settings)}.
 *
 * <p>Verifies:
 * <ul>
 *   <li>Offset strategy is {@code committedOffsets(EARLIEST)}, not {@code latest()}.</li>
 *   <li>{@code kafkaSource()} delegates to {@code settings.inputTopic} and {@code settings.groupId}.</li>
 * </ul>
 *
 * <p>No broker required — only the graph is built, not executed.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored F11.2
 *
 * <p>Mutation log (testing.md § "Mutation testing at the green boundary"):
 * <pre>
 * M-SOURCE-OFFSETS (W-M2: committedOffsets(EARLIEST) → OffsetsInitializer.latest()):
 *   Change: replace OffsetsInitializer.committedOffsets(OffsetResetStrategy.EARLIEST) with
 *           OffsetsInitializer.latest() in kafkaSource()
 *   → test_kafka_source_starts_from_committed_offsets_fallback_earliest FAIL ✓ caught
 *     (init.getAutoOffsetResetStrategy() returns LATEST, not EARLIEST)
 *   Mutation tried and confirmed: reverted before commit (F11.2).
 * </pre>
 */
class FweSampleLakeWriterKafkaSourceTest {

    // ── Helper ────────────────────────────────────────────────────────────────

    /** Settings with all required keys including SASL. Dummy values — no broker used. */
    private static FweSampleLakeWriter.Settings validSettings() {
        Properties p = new Properties();
        p.setProperty("bootstrap.servers",             "b-1.msk.example.com:9092");
        p.setProperty("security.protocol",             "SASL_SSL");
        p.setProperty("sasl.mechanism",                "AWS_MSK_IAM");
        p.setProperty("sasl.jaas.config",
                "software.amazon.msk.auth.iam.IAMLoginModule required;");
        p.setProperty("sasl.client.callback.handler.class",
                "software.amazon.msk.auth.iam.IAMClientCallbackHandler");
        p.setProperty("input.topic",                   "fw-telemetry-raw");
        p.setProperty("group.id",                      "fwe-sample-lake-writer");
        p.setProperty("glue.database",                 "cms_staging_fwe_lake");
        p.setProperty("warehouse",                     "s3://bucket/warehouse");
        p.setProperty("decoder.table",                 "cms-staging-decoder");
        p.setProperty("vehicles.table",                "cms-staging-vehicles");
        p.setProperty("location.prefixes",             "Vehicle.CurrentLocation.");
        p.setProperty("plausibility.max.age.seconds",  "604800");
        p.setProperty("plausibility.max.ahead.seconds","300");
        return new FweSampleLakeWriter.Settings(p);
    }

    // ── Tests ─────────────────────────────────────────────────────────────────

    /**
     * The Kafka source must start from committed offsets, falling back to EARLIEST (not LATEST).
     *
     * <p>This matches the offset strategy used by {@code FWTelemetryProcessor} (spec D2 / issue
     * cms/2026-10-05-flink-replay): on first start the full retained topic is consumed; on restart
     * consumption resumes from the last committed offset.
     *
     * <p>Mutation W-M2: changing to {@code OffsetsInitializer.latest()} changes the fallback
     * to LATEST; this test fails because {@code init.getAutoOffsetResetStrategy() == LATEST}.
     * Tried and confirmed: reverted before commit (F11.2).
     */
    @Test
    void test_kafka_source_starts_from_committed_offsets_fallback_earliest() throws Exception {
        KafkaSource<String> source = FweSampleLakeWriter.kafkaSource(validSettings());

        // Reflect to get the private startingOffsetsInitializer field.
        Field f = KafkaSource.class.getDeclaredField("startingOffsetsInitializer");
        f.setAccessible(true);
        OffsetsInitializer init = (OffsetsInitializer) f.get(source);

        List<TopicPartition> tps = Arrays.asList(
                new TopicPartition("fw-telemetry-raw", 0),
                new TopicPartition("fw-telemetry-raw", 1));
        Map<TopicPartition, Long> offsets = init.getPartitionOffsets(tps, new FixedRetriever(42L, 7L));

        // Partitions WITH committed offsets must resolve to COMMITTED_OFFSET sentinel.
        for (TopicPartition tp : tps) {
            assertEquals(KafkaPartitionSplit.COMMITTED_OFFSET, offsets.get(tp),
                    "W-M2: partition " + tp + " must start at the committed offset");
        }

        // Fallback when NO committed offset: must be EARLIEST (not LATEST).
        // Mutation W-M2: latest() makes getAutoOffsetResetStrategy() return LATEST here → FAIL.
        assertEquals(OffsetResetStrategy.EARLIEST, init.getAutoOffsetResetStrategy(),
                "W-M2: no committed offset must fall back to EARLIEST (not LATEST) "
                + "so the first run consumes the full retained topic");
    }

    /**
     * {@link FweSampleLakeWriter#kafkaSource(FweSampleLakeWriter.Settings)} must delegate
     * to {@code settings.inputTopic} and {@code settings.groupId}.
     *
     * <p>Verified via source-file text inspection (the same approach as
     * {@code FWTelemetryProcessorOffsetsTest.sourceUsesFwStartingOffsets}): checks that the
     * {@code kafkaSource} method body calls {@code .setTopics(settings.inputTopic)} and
     * {@code .setGroupId(settings.groupId)} rather than hard-coding values.
     */
    @Test
    void test_kafka_source_uses_input_topic_and_group_id() throws Exception {
        String src = new String(Files.readAllBytes(Paths.get(
                "src/main/java/com/cms/fwelakewriter/FweSampleLakeWriter.java")),
                StandardCharsets.UTF_8);

        int methodStart = src.indexOf("static KafkaSource<String> kafkaSource(");
        assertTrue(methodStart > 0, "kafkaSource(Settings) method must exist in FweSampleLakeWriter");

        // Find the method body (from method signature to its closing brace)
        int braceStart = src.indexOf('{', methodStart);
        // Count braces to find the matching closing brace
        int depth = 0;
        int methodEnd = braceStart;
        for (int i = braceStart; i < src.length(); i++) {
            char c = src.charAt(i);
            if (c == '{') depth++;
            else if (c == '}') {
                depth--;
                if (depth == 0) { methodEnd = i; break; }
            }
        }
        String methodBody = src.substring(methodStart, methodEnd + 1);

        assertTrue(methodBody.contains(".setTopics(settings.inputTopic)"),
                "kafkaSource must set topics from settings.inputTopic, got method body:\n" + methodBody);
        assertTrue(methodBody.contains(".setGroupId(settings.groupId)"),
                "kafkaSource must set group id from settings.groupId, got method body:\n" + methodBody);
    }

    // ── OffsetsInitializer.PartitionOffsetsRetriever stub ─────────────────────

    /**
     * Fixed-value stub for {@link OffsetsInitializer.PartitionOffsetsRetriever}.
     * Returns {@code committed} for every partition; {@code end} and {@code begin} likewise.
     * Mirrors the {@code Fixed} class in {@code FWTelemetryProcessorOffsetsTest}.
     */
    private static final class FixedRetriever
            implements OffsetsInitializer.PartitionOffsetsRetriever {

        private final long committed;
        private final long begin;

        FixedRetriever(long committed, long begin) {
            this.committed = committed;
            this.begin     = begin;
        }

        private Map<TopicPartition, Long> fill(Collection<TopicPartition> tps, long v) {
            Map<TopicPartition, Long> m = new HashMap<>();
            for (TopicPartition tp : tps) m.put(tp, v);
            return m;
        }

        @Override
        public Map<TopicPartition, Long> committedOffsets(Collection<TopicPartition> tps) {
            return fill(tps, committed);
        }

        @Override
        public Map<TopicPartition, Long> endOffsets(Collection<TopicPartition> tps) {
            return fill(tps, committed);
        }

        @Override
        public Map<TopicPartition, Long> beginningOffsets(Collection<TopicPartition> tps) {
            return fill(tps, begin);
        }

        @Override
        public Map<TopicPartition, org.apache.kafka.clients.consumer.OffsetAndTimestamp>
                offsetsForTimes(Map<TopicPartition, Long> timestampsToSearch) {
            return new HashMap<>();
        }
    }
}
