// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import org.apache.flink.api.common.ExecutionConfig;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.api.common.typeutils.TypeSerializer;
import org.apache.flink.api.java.ClosureCleaner;
import org.apache.flink.core.memory.DataInputDeserializer;
import org.apache.flink.core.memory.DataOutputSerializer;
import org.apache.flink.util.InstantiationUtil;
import org.junit.Test;

import static org.junit.Assert.*;

/**
 * Stage 2 serialization: the engine built with the production stage 2 lookups survives the job graph's
 * {@code ClosureCleaner} and Java serialization (the pattern of {@link EventRuleSourceFlinkSerializableTest}), and a
 * {@code hold} rule's {@link HoldTracker} round-trips through Java and the POJO serializer of the engine's
 * {@code hold-state} ({@code Types.POJO}); {@link AbsenceTracker} (2b) does the same.
 */
public class RuleTypeSerializationTest {

    private static CriticalEventEngine stage2Engine() {
        PowertrainLookup powertrains = new PowertrainLookup(
                "cms-staging-storage-vehicles", "cms-staging-model-manifest", "us-west-2");
        KnownPlaceLookup places = new KnownPlaceLookup("cms-staging-storage-vehicles",
                "cms-staging-storage-geofences", "cms-staging-storage-fleet-locations", "us-west-2");
        return new CriticalEventEngine(
                new EventRuleSource("cms-staging-critical-event-rules", "cms-staging-signal-catalog",
                        EventRuleSource.dynamoScanner("us-west-2")),
                (EpisodeStore.Factory) () -> { throw new UnsupportedOperationException("not used"); },
                powertrains.asSource(), places);
    }

    @Test
    public void stage2EnginePassesClosureCleaner() {
        ClosureCleaner.clean(stage2Engine(), ExecutionConfig.ClosureCleanerLevel.RECURSIVE, true);
    }

    @Test
    public void stage2EngineRoundTrips() throws Exception {
        byte[] bytes = InstantiationUtil.serializeObject(stage2Engine());
        assertNotNull(InstantiationUtil.deserializeObject(bytes, getClass().getClassLoader()));
    }

    @Test
    public void stage2EngineWithNullKnownPlaces_roundTrips() throws Exception {
        CriticalEventEngine e = new CriticalEventEngine(
                FixedRuleSource.of("rule-type-ser", TestCatalog.catalog(), java.util.List.of()),
                (EpisodeStore.Factory) () -> { throw new UnsupportedOperationException("not used"); },
                (PowertrainLookup.Source) v -> null, null);
        ClosureCleaner.clean(e, ExecutionConfig.ClosureCleanerLevel.RECURSIVE, true);
        assertNotNull(InstantiationUtil.deserializeObject(InstantiationUtil.serializeObject(e),
                getClass().getClassLoader()));
    }

    private static HoldTracker holdState() {
        HoldTracker t = new HoldTracker();
        t.update(CriticalEventEvaluator.Truth.TRUE, 30_000L, 5_000L, 32_000L);
        t.update(CriticalEventEvaluator.Truth.TRUE, 33_000L, 5_000L, 32_000L);
        return t;
    }

    private static void assertHold(HoldTracker t) {
        assertNotNull(t);
        assertEquals(30_000L, t.holdStartCarMs);
        assertEquals(33_000L, t.lastTrueCarMs);
        assertEquals(2, t.trueCount);
    }

    @Test
    public void holdTracker_javaRoundTrip() throws Exception {
        byte[] bytes = InstantiationUtil.serializeObject(holdState());
        assertHold(InstantiationUtil.deserializeObject(bytes, getClass().getClassLoader()));
    }

    /** {@code hold-state} values use the POJO serializer (fields are tagged by name, so they can evolve). */
    @Test
    public void holdTracker_pojoRoundTrip() throws Exception {
        TypeSerializer<HoldTracker> ser = Types.POJO(HoldTracker.class).createSerializer(new ExecutionConfig());
        assertTrue(ser instanceof org.apache.flink.api.java.typeutils.runtime.PojoSerializer);
        DataOutputSerializer out = new DataOutputSerializer(64);
        ser.serialize(holdState(), out);
        assertHold(ser.deserialize(new DataInputDeserializer(out.getCopyOfBuffer())));
    }

    private static AbsenceTracker absenceState() {
        AbsenceTracker t = new AbsenceTracker();
        t.onReading(CriticalEventEvaluator.Truth.TRUE, 40_000L, 9_000_000L, 30_000L);
        return t;
    }

    private static void assertAbsence(AbsenceTracker t) {
        assertNotNull(t);
        assertTrue(t.armed);
        assertEquals(40_000L, t.lastTrueCarMs);
        assertEquals(9_030_000L, t.timerProcMs);
        // the restored tracker still recognises its own timer
        assertEquals(AbsenceTracker.Decision.FIRE, t.onTimer(9_030_000L, 70_000L, 30_000L, 120_000L));
    }

    @Test
    public void absenceTracker_javaRoundTrip() throws Exception {
        byte[] bytes = InstantiationUtil.serializeObject(absenceState());
        assertAbsence(InstantiationUtil.deserializeObject(bytes, getClass().getClassLoader()));
    }

    /** {@code absence} state values use the POJO serializer, as {@code hold-state} does. */
    @Test
    public void absenceTracker_pojoRoundTrip() throws Exception {
        TypeSerializer<AbsenceTracker> ser = Types.POJO(AbsenceTracker.class).createSerializer(new ExecutionConfig());
        assertTrue(ser instanceof org.apache.flink.api.java.typeutils.runtime.PojoSerializer);
        DataOutputSerializer out = new DataOutputSerializer(64);
        ser.serialize(absenceState(), out);
        assertAbsence(ser.deserialize(new DataInputDeserializer(out.getCopyOfBuffer())));
    }
}
