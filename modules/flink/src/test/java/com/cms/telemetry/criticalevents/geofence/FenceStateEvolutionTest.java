// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import org.apache.flink.api.common.state.MapState;
import org.apache.flink.runtime.checkpoint.OperatorSubtaskState;
import org.apache.flink.runtime.state.KeyedStateBackend;
import org.apache.flink.runtime.state.VoidNamespace;
import org.apache.flink.runtime.state.VoidNamespaceSerializer;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;
import org.apache.flink.streaming.util.OperatorSnapshotUtil;
import org.junit.Test;

import java.io.File;

import static org.junit.Assert.*;

/**
 * Geofencing T7.1: the deployed engine's (v11) {@code fence-state} bytes restore with the arrival fields T7.1 added to
 * {@link FenceState} (the deploy restores from the latest snapshot). Old fields keep their values; the new ones start
 * at their initial values, which mean "no reading inside / not tracked / nothing judged / no clear". Fixture:
 * {@link FenceStateV11Scenario#FIXTURE}, written on {@code 6b7befd2d}'s FenceState.
 */
public class FenceStateEvolutionTest {

    private static MapState<String, FenceState> restore(String id) throws Exception {
        File f = new File(FenceStateV11Scenario.FIXTURE);
        assertTrue("fixture missing: " + f.getAbsolutePath(), f.isFile());
        OperatorSubtaskState state = OperatorSnapshotUtil.readStateHandle(f.getPath());
        FenceSnapshotScenario.register(id);
        KeyedOneInputStreamOperatorTestHarness<String, String, String> h = FenceSnapshotScenario.harness(id);
        h.setup();
        h.initializeState(state);
        h.open();
        h.setStateTtlProcessingTime(FenceStateV11Scenario.LAST + 1_000L);
        KeyedStateBackend<String> b = h.getOperator().getKeyedStateBackend();
        b.setCurrentKey(FenceSnapshotScenario.V);
        return b.getPartitionedState(VoidNamespace.INSTANCE, VoidNamespaceSerializer.INSTANCE, FenceState.descriptor());
    }

    @Test
    public void v11FenceStateRestoresWithArrivalFieldsAtTheirDefaults() throws Exception {
        MapState<String, FenceState> m = restore("fence-v11-restore");
        FenceState in = m.get(FenceStateV11Scenario.GF_IN);
        assertNotNull("v11 fence-state lost across restore", in);
        assertEquals(FenceState.Side.INSIDE, in.getSide());
        assertEquals(FenceStateV11Scenario.SINCE, in.getSideSinceCarMs());
        assertEquals(FenceStateV11Scenario.LAST, in.getLastReadingCarMs());
        assertEquals(3L, in.getFenceVersion());
        assertTrue(in.getOpenEventIds().contains("critical_event.geofence_enter"));
        assertEquals(Long.MIN_VALUE, in.getArrivalCreditDeadlineMs());
        assertEquals(Long.MIN_VALUE, in.getTrackedSinceCarMs());
        assertEquals(Long.MIN_VALUE, in.getArrivalDoneDeadlineMs());
        assertEquals(0L, in.getArrivalClearAtMs());

        FenceState out = m.get(FenceStateV11Scenario.GF_OUT);
        assertEquals(FenceState.Side.OUTSIDE, out.getSide());
        assertEquals(FenceState.Side.INSIDE, out.getPendingSide());
        assertEquals(1, out.getPendingCount());
    }

    @Test
    public void aRestoredStateKeepsWorking() throws Exception {
        MapState<String, FenceState> m = restore("fence-v11-observe");
        FenceState out = m.get(FenceStateV11Scenario.GF_OUT);
        long t = FenceStateV11Scenario.LAST + 15_000L;
        assertEquals("the pending INSIDE reading survived: one more enters", FenceState.Transition.ENTERED,
                out.observe(t, FenceState.Side.INSIDE));
        assertEquals("tracked from the first reading after the restore", t, out.getTrackedSinceCarMs());
        out.setArrivalCreditDeadlineMs(t + 60_000L);
        m.put(FenceStateV11Scenario.GF_OUT, out);
        assertEquals(t + 60_000L, m.get(FenceStateV11Scenario.GF_OUT).getArrivalCreditDeadlineMs());
        assertEquals(t, m.get(FenceStateV11Scenario.GF_OUT).getTrackedSinceCarMs());
    }
}
