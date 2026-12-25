package com.cms.telemetry;

import org.apache.flink.connector.kafka.source.KafkaSource;
import org.junit.Test;

import java.lang.reflect.Field;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.util.Properties;

import static org.junit.Assert.*;

/**
 * The OEM source discovers new product topics while the job runs.
 *
 * <p>Issue 2026-09-13-oem-processor-does-not-discover-new-product-topics: the source never set
 * {@code partition.discovery.interval.ms}, and {@code KafkaSourceBuilder} (flink-connector-kafka
 * 3.2.0-1.18) writes {@code -1} for an absent key on an unbounded source. The staging enumerator
 * logged "without periodic partition discovery" and a topic created after the job started was
 * never read. The tests read the properties a built source hands its enumerator, so they see
 * what the builder did with the processor's properties.
 */
public class OEMTelemetryProcessorPartitionDiscoveryTest {

    private static Properties base() {
        Properties p = new Properties();
        p.setProperty("bootstrap.servers", "b-1.test:9098");
        p.setProperty("group.id", "oem-telemetry-processor");
        return p;
    }

    /** Built as main() builds it. */
    private static Properties builtSourceProps(Properties kafkaProps) throws Exception {
        KafkaSource<String> source = KafkaSource.<String>builder()
            .setBootstrapServers("b-1.test:9098")
            .setTopicPattern(OEMTelemetryProcessor.sourceTopicPattern())
            .setGroupId("oem-telemetry-processor")
            .setStartingOffsets(OEMTelemetryProcessor.startingOffsets())
            .setDeserializer(OEMTelemetryProcessor.topicAwareDeserializer())
            .setProperties(OEMTelemetryProcessor.sourceProperties(KafkaConfig.withReconnect(kafkaProps)))
            .build();
        Field f = KafkaSource.class.getDeclaredField("props");
        f.setAccessible(true);
        return (Properties) f.get(source);
    }

    @Test
    public void theBuiltSourceDiscoversTopicsEveryFiveMinutes() throws Exception {
        String interval = builtSourceProps(base()).getProperty("partition.discovery.interval.ms");
        assertNotNull("the source must carry partition.discovery.interval.ms", interval);
        assertTrue("a non-positive interval turns discovery off: " + interval, Long.parseLong(interval) > 0);
        assertEquals("300000", interval);
    }

    @Test
    public void anExplicitDisableInTheCallersPropertiesIsOverridden() throws Exception {
        Properties in = base();
        in.setProperty("partition.discovery.interval.ms", "-1");
        assertEquals("300000", builtSourceProps(in).getProperty("partition.discovery.interval.ms"));
    }

    @Test
    public void sourcePropertiesKeepsTheReconnectSettingsAndDoesNotChangeItsInput() {
        Properties in = base();
        Properties out = OEMTelemetryProcessor.sourceProperties(in);
        assertEquals("300000", out.getProperty("partition.discovery.interval.ms"));
        assertEquals("300000", out.getProperty("metadata.max.age.ms"));
        assertEquals("1000", out.getProperty("reconnect.backoff.ms"));
        assertNull("the sink shares the caller's properties; discovery is a source-only key",
            in.getProperty("partition.discovery.interval.ms"));
    }

    @Test
    public void mainBuildsItsSourceWithSourceProperties() throws Exception {
        Path src = Paths.get("src/main/java/com/cms/telemetry/OEMTelemetryProcessor.java");
        assertTrue("run from modules/flink: " + src.toAbsolutePath(), Files.exists(src));
        String text = new String(Files.readAllBytes(src), StandardCharsets.UTF_8);
        int start = text.indexOf("public static void main(");
        int end = text.indexOf("env.execute(\"OEM Telemetry Processor\")");
        assertTrue(start >= 0 && end > start);
        String mainBody = text.substring(start, end);
        int sourceAt = mainBody.indexOf("KafkaSource<String> source = KafkaSource.<String>builder()");
        int sinkAt = mainBody.indexOf("KafkaSink<String> sink");
        assertTrue("main()'s KafkaSource builder not found", sourceAt >= 0 && sinkAt > sourceAt);
        assertTrue("main()'s source must take sourceProperties(...), or discovery is off",
            mainBody.substring(sourceAt, sinkAt).contains(".setProperties(sourceProperties("));
    }
}
