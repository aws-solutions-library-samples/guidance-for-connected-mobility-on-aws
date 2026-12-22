// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import org.apache.flink.api.common.state.MapState;
import org.apache.flink.core.execution.SavepointFormatType;
import org.apache.flink.runtime.checkpoint.OperatorSubtaskState;
import org.apache.flink.runtime.checkpoint.SavepointType;
import org.apache.flink.runtime.state.KeyedStateBackend;
import org.apache.flink.runtime.state.VoidNamespace;
import org.apache.flink.runtime.state.VoidNamespaceSerializer;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;
import org.apache.flink.streaming.util.OperatorSnapshotUtil;

import java.io.File;

/**
 * Geofencing T7.1: the {@code fence-state} bytes the deployed engine (v11, CMS {@code main} {@code 6b7befd2d}) writes,
 * so {@code FenceStateEvolutionTest} can restore them with the arrival fields T7.1 adds to {@link FenceState}.
 *
 * <p>The fixture {@value #FIXTURE} was written ONCE by {@link #main} on {@code 6b7befd2d}'s {@link FenceState} (before
 * T7.1 changed it). Do not regenerate it with later code: that would test the new POJO against itself.
 *
 * <p>State (car {@link FenceSnapshotScenario#V}, RocksDB, canonical savepoint): {@code fence-state} key {@link #GF_IN}
 * side INSIDE since {@link #SINCE}, version 3, last reading {@link #LAST}, {@code geofence_enter} open; key
 * {@link #GF_OUT} side OUTSIDE, version 1, pending INSIDE x1.
 */
public final class FenceStateV11Scenario {
    private FenceStateV11Scenario() {}

    public static final String FIXTURE = "src/test/resources/critical-events/engine-v11-fence-state.snapshot";
    public static final String GF_IN = "gf-v11-in";
    public static final String GF_OUT = "gf-v11-out";
    public static final long SINCE = 1_700_000_010_000L;
    public static final long LAST = 1_700_000_030_000L;

    public static void write(String path) throws Exception {
        String id = "fence-v11-writer";
        FenceSnapshotScenario.register(id);
        KeyedOneInputStreamOperatorTestHarness<String, String, String> h = FenceSnapshotScenario.harness(id);
        h.open();
        try {
            KeyedStateBackend<String> b = h.getOperator().getKeyedStateBackend();
            b.setCurrentKey(FenceSnapshotScenario.V);
            h.setStateTtlProcessingTime(LAST + 500L);
            MapState<String, FenceState> m = b.getPartitionedState(VoidNamespace.INSTANCE,
                    VoidNamespaceSerializer.INSTANCE, FenceState.descriptor());
            FenceState in = FenceState.unknown(3L);
            in.setSide(FenceState.Side.INSIDE);
            in.setSideSinceCarMs(SINCE);
            in.setLastReadingCarMs(LAST);
            in.markOpen("critical_event.geofence_enter");
            m.put(GF_IN, in);
            FenceState out = FenceState.unknown(1L);
            out.setSide(FenceState.Side.OUTSIDE);
            out.setPendingSide(FenceState.Side.INSIDE);
            out.setPendingCount(1);
            out.setLastReadingCarMs(LAST);
            m.put(GF_OUT, out);
            OperatorSubtaskState s = h.snapshotWithLocalState(1L, LAST + 500L,
                    SavepointType.savepoint(SavepointFormatType.CANONICAL)).getJobManagerOwnedState();
            File f = new File(path);
            f.getParentFile().mkdirs();
            OperatorSnapshotUtil.writeStateHandle(s, f.getPath());
        } finally {
            h.close();
        }
    }

    public static void main(String[] args) throws Exception {
        String path = args.length > 0 ? args[0] : FIXTURE;
        write(path);
        System.out.println("wrote " + path);
    }
}
