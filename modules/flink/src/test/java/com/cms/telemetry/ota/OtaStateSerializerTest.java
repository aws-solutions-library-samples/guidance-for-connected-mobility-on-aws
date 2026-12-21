// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

import java.lang.reflect.Field;
import java.lang.reflect.Modifier;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import java.util.stream.Stream;

import org.apache.flink.api.common.ExecutionConfig;
import org.apache.flink.api.common.state.StateDescriptor;
import org.apache.flink.api.common.typeinfo.TypeInformation;
import org.apache.flink.api.common.typeutils.CompositeType;
import org.apache.flink.api.common.typeutils.CompositeTypeSerializerSnapshot;
import org.apache.flink.api.common.typeutils.TypeSerializer;
import org.apache.flink.api.common.typeutils.TypeSerializerSnapshot;
import org.apache.flink.api.java.typeutils.GenericTypeInfo;
import org.apache.flink.api.java.typeutils.ListTypeInfo;
import org.apache.flink.api.java.typeutils.MapTypeInfo;
import org.apache.flink.api.java.typeutils.runtime.kryo.KryoSerializer;
import org.apache.flink.streaming.api.environment.StreamExecutionEnvironment;
import org.apache.flink.streaming.api.graph.StreamGraph;
import org.apache.flink.streaming.api.graph.StreamNode;
import org.junit.Test;

/**
 * R-C2: no Kryo in OTA Flink state or on any OTA stream edge, {@code disableGenericTypes()} in both jobs, an explicit
 * max parallelism of 256 on every keyed operator, and no state TTL on any descriptor (fixed before the first deploy).
 */
public class OtaStateSerializerTest {

    /** The functions that own OTA state. */
    private static final List<Class<?>> STATEFUL = List.of(OtaSyncVinFunction.class, OtaSyncWaveFunction.class,
            OtaStatusVinFunction.class, OtaStatusWaveFunction.class);

    private static ExecutionConfig noGenerics() {
        ExecutionConfig cfg = new ExecutionConfig();
        cfg.disableGenericTypes();
        return cfg;
    }

    /** Every static state descriptor of {@link #STATEFUL}, by {@code Class.field}. */
    private static Map<String, StateDescriptor<?, ?>> descriptors() throws Exception {
        Map<String, StateDescriptor<?, ?>> out = new TreeMap<>();
        for (Class<?> c : STATEFUL) {
            for (Field f : c.getDeclaredFields()) {
                if (Modifier.isStatic(f.getModifiers()) && StateDescriptor.class.isAssignableFrom(f.getType())) {
                    f.setAccessible(true);
                    out.put(c.getSimpleName() + "." + f.getName(), (StateDescriptor<?, ?>) f.get(null));
                }
            }
        }
        return out;
    }

    @Test
    public void everyStateDescriptorIsListedAndNoneIsCreatedInline() throws Exception {
        Map<String, StateDescriptor<?, ?>> d = descriptors();
        assertEquals("every OTA state descriptor", List.of(
                "OtaStatusVinFunction.OFFERS", "OtaStatusVinFunction.STAGE",
                "OtaStatusWaveFunction.CONTROL", "OtaStatusWaveFunction.NEXT_TIMER", "OtaStatusWaveFunction.STAGE",
                "OtaSyncVinFunction.CAMPAIGNS", "OtaSyncVinFunction.CAR_READ_AT_MS", "OtaSyncVinFunction.CONTROL",
                "OtaSyncVinFunction.INSTALLED", "OtaSyncVinFunction.SIGNALS", "OtaSyncVinFunction.SIGNALS_READ_AT_MS",
                "OtaSyncVinFunction.TERMINAL", "OtaSyncVinFunction.TIME_ZONE",
                "OtaSyncWaveFunction.ADMISSION"), new ArrayList<>(d.keySet()));
        // A descriptor built anywhere else (inline in open(), say) would escape the checks below.
        Pattern created = Pattern.compile("new (Value|Map|List|Reducing|Aggregating)StateDescriptor<");
        int inSource = 0;
        try (Stream<Path> files = Files.list(Paths.get("src/main/java/com/cms/telemetry/ota"))) {
            for (Path p : (Iterable<Path>) files::iterator) {
                Matcher m = created.matcher(new String(Files.readAllBytes(p), StandardCharsets.UTF_8));
                while (m.find()) {
                    inSource++;
                }
            }
        }
        assertEquals("descriptors created in OTA sources = the static ones above", d.size(), inSource);
    }

    @Test
    public void everyStateDescriptorBuildsWithGenericTypesDisabledAndHasNoGenericType() throws Exception {
        for (Map.Entry<String, StateDescriptor<?, ?>> e : descriptors().entrySet()) {
            TypeInformation<?> info = typeInfoOf(e.getValue());
            assertNoGeneric(e.getKey(), info);
            TypeSerializer<?> s;
            try {
                s = info.createSerializer(noGenerics());
            } catch (UnsupportedOperationException generic) {
                throw new AssertionError(e.getKey() + " needs a generic (Kryo) serializer: " + info, generic);
            }
            assertNoKryo(e.getKey(), s);
        }
    }

    @Test
    public void noStateDescriptorHasTtl() throws Exception {
        for (Map.Entry<String, StateDescriptor<?, ?>> e : descriptors().entrySet()) {
            assertFalse(e.getKey() + " has no TTL (architect's decision, R-C2)",
                    e.getValue().getTtlConfig().isEnabled());
        }
    }

    @Test
    public void syncJobDisablesGenericTypesHasNoKryoEdgeAndPinsKeyedMaxParallelism() {
        StreamExecutionEnvironment env = StreamExecutionEnvironment.getExecutionEnvironment();
        OtaSyncProcessor.buildJob(env, OtaSyncJobGraphTest.stagingLikeParams());
        checkJob("sync", env, List.of("ota-sync-vin-stage", "ota-sync-wave-admission"));
    }

    @Test
    public void statusJobDisablesGenericTypesHasNoKryoEdgeAndPinsKeyedMaxParallelism() {
        StreamExecutionEnvironment env = StreamExecutionEnvironment.getExecutionEnvironment();
        OtaStatusProcessor.buildJob(env, OtaStatusJobGraphTest.stagingLikeParams());
        checkJob("status", env, List.of("ota-status-vehicle-status", "ota-status-wave-health"));
    }

    private static void checkJob(String job, StreamExecutionEnvironment env, List<String> keyedUids) {
        assertTrue(job + ": buildJob calls disableGenericTypes()", env.getConfig().hasGenericTypesDisabled());
        StreamGraph graph = env.getStreamGraph();
        List<String> keyed = new ArrayList<>();
        for (StreamNode n : graph.getStreamNodes()) {
            String where = job + " " + n.getTransformationUID();
            for (TypeSerializer<?> in : n.getTypeSerializersIn()) {
                if (in != null) {
                    assertNoKryo(where + " in", in);
                }
            }
            if (n.getTypeSerializerOut() != null) {
                assertNoKryo(where + " out", n.getTypeSerializerOut());
            }
            if (n.getStateKeySerializer() != null) {
                assertNoKryo(where + " key", n.getStateKeySerializer());
                keyed.add(n.getTransformationUID());
                assertEquals(where + ": explicit max parallelism on a keyed operator",
                        OtaTypes.KEYED_MAX_PARALLELISM, maxParallelism(n));
            }
        }
        keyed.sort(null);
        assertEquals(job + ": keyed operators", keyedUids, keyed);
        assertEquals(256, OtaTypes.KEYED_MAX_PARALLELISM);
    }

    // ------------------------------------------------------------------ walkers

    /** {@code StreamNode.getMaxParallelism()} is package-private in 1.18. */
    private static int maxParallelism(StreamNode n) {
        try {
            java.lang.reflect.Method m = StreamNode.class.getDeclaredMethod("getMaxParallelism");
            m.setAccessible(true);
            return (Integer) m.invoke(n);
        } catch (ReflectiveOperationException e) {
            throw new IllegalStateException(e);
        }
    }

    private static TypeInformation<?> typeInfoOf(StateDescriptor<?, ?> d) throws Exception {
        Field f = StateDescriptor.class.getDeclaredField("typeInfo");
        f.setAccessible(true);
        TypeInformation<?> info = (TypeInformation<?>) f.get(d);
        if (info == null) {
            fail(d.getName() + " has no type info");
        }
        return info;
    }

    private static void assertNoGeneric(String where, TypeInformation<?> info) {
        if (info instanceof GenericTypeInfo) {
            fail(where + " is a GenericTypeInfo (Kryo): " + info);
        }
        if (info instanceof MapTypeInfo) {
            assertNoGeneric(where + " key", ((MapTypeInfo<?, ?>) info).getKeyTypeInfo());
            assertNoGeneric(where + " value", ((MapTypeInfo<?, ?>) info).getValueTypeInfo());
        } else if (info instanceof ListTypeInfo) {
            assertNoGeneric(where + " element", ((ListTypeInfo<?>) info).getElementTypeInfo());
        } else if (info instanceof CompositeType) {
            CompositeType<?> c = (CompositeType<?>) info;
            for (int i = 0; i < c.getArity(); i++) {
                assertNoGeneric(where + "[" + i + "]", c.getTypeAt(i));
            }
        }
    }

    private static void assertNoKryo(String where, TypeSerializer<?> s) {
        if (s instanceof KryoSerializer) {
            fail(where + " uses Kryo: " + s);
        }
        TypeSerializerSnapshot<?> snap;
        try {
            snap = s.snapshotConfiguration();
        } catch (UnsupportedOperationException notForState) {
            return; // sink committable wrapper (SimpleVersionedSerializer): a leaf, not Kryo
        }
        assertNoKryo(where, snap);
    }

    private static void assertNoKryo(String where, TypeSerializerSnapshot<?> snap) {
        if (snap.getClass().getName().contains("Kryo")) {
            fail(where + " uses Kryo: " + snap.getClass().getName());
        }
        if (snap instanceof CompositeTypeSerializerSnapshot) {
            for (TypeSerializerSnapshot<?> nested
                    : ((CompositeTypeSerializerSnapshot<?, ?>) snap).getNestedSerializerSnapshots()) {
                assertNoKryo(where, nested);
            }
        }
    }
}
