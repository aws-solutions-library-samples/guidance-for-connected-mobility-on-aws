// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import com.cms.telemetry.criticalevents.HoldTracker;
import com.cms.telemetry.criticalevents.InMemoryEpisodeStore;
import org.apache.flink.api.common.state.MapState;
import org.apache.flink.api.common.state.MapStateDescriptor;
import org.apache.flink.api.common.state.StateTtlConfig;
import org.apache.flink.api.common.time.Time;
import org.apache.flink.api.common.typeinfo.TypeInformation;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.api.java.typeutils.PojoTypeInfo;
import org.apache.flink.core.execution.SavepointFormatType;
import org.apache.flink.runtime.checkpoint.OperatorSubtaskState;
import org.apache.flink.runtime.checkpoint.SavepointType;
import org.apache.flink.runtime.state.KeyedStateBackend;
import org.apache.flink.runtime.state.VoidNamespace;
import org.apache.flink.runtime.state.VoidNamespaceSerializer;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;
import org.apache.flink.streaming.util.OperatorSnapshotUtil;
import org.junit.Test;

import java.io.File;

import static com.cms.telemetry.criticalevents.geofence.FenceSnapshotScenario.*;
import static org.junit.Assert.*;

/**
 * Spec D4 / stage 2 L5 / review C1: stage 2a's keyed state ({@code rule-state} Kryo {@code RuleState},
 * {@code hold-state} POJO {@link HoldTracker}) restores unchanged from bytes written by 2a's engine when the stage 3
 * {@code fence-state} descriptor is also registered. Decision 30: {@code fence-state} is a POJO with
 * {@code OnReadAndWrite} TTL.
 *
 * <p>Fixture: {@code src/test/resources/critical-events/engine-2a-hold.snapshot}, written once by
 * {@link FenceSnapshotScenario#main} on stage 2a's engine (RocksDB, canonical savepoint). Values asserted here are the
 * scenario's literals: hold started at car time 1 700 000 030 000, last TRUE at 1 700 000 034 000, 2 TRUE readings.
 */
public class FenceSnapshotCompatTest {

    private static final long SEVEN_DAYS_MS = 604_800_000L;

    /** Today's (2a) {@code hold-state} descriptor, copied literally from {@code CriticalEventEngine.open}. */
    private static MapStateDescriptor<String, HoldTracker> holdStateDescriptor2a() {
        StateTtlConfig ttl = StateTtlConfig.newBuilder(Time.milliseconds(SEVEN_DAYS_MS))
                .setUpdateType(StateTtlConfig.UpdateType.OnCreateAndWrite)
                .setStateVisibility(StateTtlConfig.StateVisibility.NeverReturnExpired)
                .cleanupInRocksdbCompactFilter(1000)
                .cleanupFullSnapshot()
                .build();
        MapStateDescriptor<String, HoldTracker> d =
                new MapStateDescriptor<>("hold-state", Types.STRING, Types.POJO(HoldTracker.class));
        d.enableTimeToLive(ttl);
        return d;
    }

    private static OperatorSubtaskState fixture() throws Exception {
        File f = new File(FIXTURE);
        assertTrue("fixture missing: " + f.getAbsolutePath(), f.isFile());
        return OperatorSnapshotUtil.readStateHandle(f.getPath());
    }

    private static KeyedOneInputStreamOperatorTestHarness<String, String, String> restored(String id,
            OperatorSubtaskState state) throws Exception {
        KeyedOneInputStreamOperatorTestHarness<String, String, String> h = harness(id);
        h.setup();
        h.initializeState(state);
        h.open();
        long pt = T0 + 34_000L + LAG;
        h.setStateTtlProcessingTime(pt);
        h.setProcessingTime(pt);
        return h;
    }

    private static <UK, UV> MapState<UK, UV> state(KeyedOneInputStreamOperatorTestHarness<String, String, String> h,
            MapStateDescriptor<UK, UV> d) throws Exception {
        KeyedStateBackend<String> b = h.getOperator().getKeyedStateBackend();
        b.setCurrentKey(V);
        return b.getPartitionedState(VoidNamespace.INSTANCE, VoidNamespaceSerializer.INSTANCE, d);
    }

    // ── decision 30: fence-state shape ───────────────────────────────────────

    @Test
    public void fenceStateIsAFlinkPojo() {
        assertTrue("FenceState must be a Flink POJO, not Kryo",
                TypeInformation.of(FenceState.class) instanceof PojoTypeInfo);
    }

    @Test
    public void fenceStateDescriptorNameTypeAndTtl() {
        MapStateDescriptor<String, FenceState> d = FenceState.descriptor();
        assertEquals("fence-state", d.getName());
        assertTrue(d.getTtlConfig().isEnabled());
        assertEquals(StateTtlConfig.UpdateType.OnReadAndWrite, d.getTtlConfig().getUpdateType());
        assertEquals(StateTtlConfig.StateVisibility.NeverReturnExpired, d.getTtlConfig().getStateVisibility());
        assertEquals(SEVEN_DAYS_MS, d.getTtlConfig().getTtl().toMilliseconds());
    }

    // ── 2a bytes restore with fence-state registered ─────────────────────────

    @Test
    public void holdStateFrom2aBytesRestoresWithFenceStateRegistered() throws Exception {
        String id = "fence-compat-hold-values";
        register(id);
        KeyedOneInputStreamOperatorTestHarness<String, String, String> h = restored(id, fixture());
        try {
            MapState<String, FenceState> fences = state(h, FenceState.descriptor());
            fences.put("gf-n01", FenceState.unknown(1L));
            HoldTracker t = state(h, holdStateDescriptor2a()).get(HOLD_KEY);
            assertNotNull("hold-state lost across restore", t);
            assertEquals(1_700_000_030_000L, t.holdStartCarMs);
            assertEquals(1_700_000_034_000L, t.lastTrueCarMs);
            assertEquals(2, t.trueCount);
            assertEquals(1L, fences.get("gf-n01").getFenceVersion());
        } finally {
            h.close();
        }
    }

    @Test
    public void holdCompletesAfterRestoreWithFenceStateRegistered() throws Exception {
        String id = "fence-compat-hold-completes";
        InMemoryEpisodeStore store = register(id);
        KeyedOneInputStreamOperatorTestHarness<String, String, String> h = restored(id, fixture());
        try {
            state(h, FenceState.descriptor()).put("gf-n01", FenceState.unknown(1L));
            feed(h, 35_000L, 15); // 5 s held since 30 s: opens only if 2a's hold-state and rule-state restored
            assertEquals("hold progress lost across restore", 1, store.episodes(V, EVT).size());
            assertEquals(1_700_000_035_000L, store.episodes(V, EVT).get(0).opened.openedAtCarMs);
        } finally {
            h.close();
        }
    }

    @Test
    public void fenceStateAndHoldStateSurviveASecondSnapshot() throws Exception {
        String id = "fence-compat-second-snapshot";
        register(id);
        OperatorSubtaskState second;
        KeyedOneInputStreamOperatorTestHarness<String, String, String> h = restored(id, fixture());
        try {
            FenceState fs = FenceState.unknown(4L);
            fs.markOpen("critical_event.geofence_exit");
            state(h, FenceState.descriptor()).put("gf-n01", fs);
            second = h.snapshotWithLocalState(2L, T0 + 34_000L + LAG,
                    SavepointType.savepoint(SavepointFormatType.CANONICAL)).getJobManagerOwnedState();
        } finally {
            h.close();
        }
        KeyedOneInputStreamOperatorTestHarness<String, String, String> h2 = restored(id, second);
        try {
            FenceState back = state(h2, FenceState.descriptor()).get("gf-n01");
            assertNotNull("fence-state lost across snapshot", back);
            assertEquals(4L, back.getFenceVersion());
            assertTrue(back.getOpenEventIds().contains("critical_event.geofence_exit"));
            assertEquals(2, state(h2, holdStateDescriptor2a()).get(HOLD_KEY).trueCount);
        } finally {
            h2.close();
        }
    }
}
