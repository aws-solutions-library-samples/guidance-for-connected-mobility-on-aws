// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import java.io.IOException;
import java.lang.reflect.Field;
import java.lang.reflect.Modifier;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.TreeSet;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import java.util.stream.Stream;

import org.apache.flink.metrics.Counter;
import org.apache.flink.metrics.Gauge;
import org.apache.flink.metrics.MetricGroup;
import org.apache.flink.metrics.SimpleCounter;
import org.apache.flink.metrics.groups.UnregisteredMetricsGroup;
import org.junit.Test;

/**
 * Managed Service for Apache Flink sends to CloudWatch only the metrics registered under a group named
 * {@code kinesisanalytics}. Every OTA metric (including the {@code HaltPropagationMs}, {@code StalledCars} and
 * {@code ThresholdsMalformed} alarms' inputs) must land there.
 */
public class OtaMetricsCloudWatchGroupTest {

    private static final Path OTA_MAIN = Paths.get("src/main/java/com/cms/telemetry/ota");

    /** Records the group path of every counter and gauge registered through it or its sub-groups. */
    static final class RecordingGroup extends UnregisteredMetricsGroup {
        final List<String> path;
        final List<String> registered;

        RecordingGroup() {
            this(Collections.emptyList(), new ArrayList<>());
        }

        private RecordingGroup(List<String> path, List<String> registered) {
            this.path = path;
            this.registered = registered;
        }

        private String key(String name) {
            List<String> p = new ArrayList<>(path);
            p.add(name);
            return String.join("/", p);
        }

        @Override
        public Counter counter(String name) {
            return counter(name, new SimpleCounter());
        }

        @Override
        public <C extends Counter> C counter(String name, C counter) {
            registered.add(key(name));
            return counter;
        }

        @Override
        public <T, G extends Gauge<T>> G gauge(String name, G gauge) {
            registered.add(key(name));
            return gauge;
        }

        @Override
        public MetricGroup addGroup(String name) {
            List<String> p = new ArrayList<>(path);
            p.add(name);
            return new RecordingGroup(p, registered);
        }

        @Override
        public MetricGroup addGroup(String key, String value) {
            return addGroup(key).addGroup(value);
        }
    }

    /** Every public static String constant naming a metric: {@link OtaMetrics} and the status app's METRIC_*. */
    private static TreeSet<String> metricNames() throws IllegalAccessException {
        TreeSet<String> names = new TreeSet<>();
        for (Field f : OtaMetrics.class.getFields()) {
            if (f.getType() == String.class) {
                names.add((String) f.get(null));
            }
        }
        for (Field f : OtaStatusProcessor.class.getFields()) {
            int m = f.getModifiers();
            if (Modifier.isStatic(m) && f.getType() == String.class && f.getName().startsWith("METRIC_")) {
                names.add((String) f.get(null));
            }
        }
        return names;
    }

    @Test
    public void everyOtaMetricIsRegisteredUnderKinesisanalytics() throws Exception {
        TreeSet<String> names = metricNames();
        assertTrue("alarm inputs are named", names.containsAll(
                java.util.Arrays.asList("HaltPropagationMs", "StalledCars", "ThresholdsMalformed")));

        RecordingGroup root = new RecordingGroup();
        OtaSyncMetrics.Flink metrics = new OtaSyncMetrics.Flink(root);
        for (String n : names) {
            metrics.inc(n);
            metrics.record(n + "Sample", 1L);
        }
        assertEquals(2 * names.size(), root.registered.size());
        for (String r : root.registered) {
            assertTrue("not under kinesisanalytics: " + r, r.startsWith("kinesisanalytics/"));
            assertEquals("exactly one group level: " + r, 2, r.split("/").length);
        }
        assertTrue(root.registered.contains("kinesisanalytics/HaltPropagationMs"));
        assertTrue(root.registered.contains("kinesisanalytics/StalledCars"));
        assertTrue(root.registered.contains("kinesisanalytics/ThresholdsMalformed"));
    }

    @Test
    public void recordingHaltPropagationIsAGaugeUnderKinesisanalytics() {
        RecordingGroup root = new RecordingGroup();
        new OtaSyncMetrics.Flink(root).record(OtaMetrics.HALT_PROPAGATION_MS, 42L);
        assertEquals(Collections.singletonList("kinesisanalytics/HaltPropagationMs"), root.registered);
    }

    private static List<Path> otaSources() throws IOException {
        try (Stream<Path> s = Files.list(OTA_MAIN)) {
            List<Path> out = new ArrayList<>();
            s.filter(p -> p.toString().endsWith(".java")).forEach(out::add);
            assertFalse("no OTA sources found under " + OTA_MAIN.toAbsolutePath(), out.isEmpty());
            return out;
        }
    }

    /**
     * The group is added in one place: call sites hand {@code OtaSyncMetrics.Flink} the operator's raw metric group,
     * and nothing else in the OTA package registers a metric or a group directly.
     */
    @Test
    public void onlyOtaSyncMetricsRegistersMetricsAndCallSitesPassTheRawGroup() throws IOException {
        Pattern ctor = Pattern.compile("new\\s+OtaSyncMetrics\\.Flink\\(([^;]*)\\);");
        Pattern direct = Pattern.compile("\\.(counter|gauge|histogram|meter|addGroup)\\s*\\(");
        int sites = 0;
        for (Path p : otaSources()) {
            String src = new String(Files.readAllBytes(p), StandardCharsets.UTF_8);
            Matcher m = ctor.matcher(src);
            while (m.find()) {
                sites++;
                String arg = m.group(1).replaceAll("\\s", "");
                assertTrue(p.getFileName() + " passes " + arg,
                        arg.equals("getRuntimeContext().getMetricGroup()") || arg.equals("context.getMetricGroup()"));
            }
            if (!p.getFileName().toString().equals("OtaSyncMetrics.java")) {
                assertFalse(p.getFileName() + " registers a metric outside OtaSyncMetrics",
                        direct.matcher(src).find());
            }
        }
        assertEquals("OtaStatusProcessor, OtaStatusVinFunction, OtaStatusWaveFunction, OtaSyncVinFunction, "
                + "OtaSyncWaveFunction, OtaSyncCampaignSource, OtaSyncCohortReload, OtaSyncProcessor.ControlParser",
                8, sites);
    }
}
