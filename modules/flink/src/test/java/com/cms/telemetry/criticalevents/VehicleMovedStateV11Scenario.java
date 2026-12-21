// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.cms.telemetry.criticalevents.geofence.FenceSource;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.contrib.streaming.state.EmbeddedRocksDBStateBackend;
import org.apache.flink.core.execution.SavepointFormatType;
import org.apache.flink.runtime.checkpoint.OperatorSubtaskState;
import org.apache.flink.runtime.checkpoint.SavepointType;
import org.apache.flink.streaming.api.operators.KeyedProcessOperator;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;
import org.apache.flink.streaming.util.OperatorSnapshotUtil;

import java.io.File;
import java.util.List;

/**
 * Geofencing T7.2: the {@code parked-anchor} ({@code VehicleMovedState}) bytes the engine writes before T7.2 added
 * {@code lastReadingCarMs}, so {@code VehicleMovedStateEvolutionTest} can restore them into the new POJO.
 *
 * <p>The fixture {@value #FIXTURE} was written ONCE by {@link #main} on {@code wip/geofencing-g7} {@code 36d8318f3}'s
 * {@code VehicleMovedState} (before T7.2 changed it). Do not regenerate it with later code: that would test the new
 * POJO against itself.
 *
 * <p>State (car {@link #V}, RocksDB, canonical savepoint): ignition on at {@link #T0} at ({@link #LAT}, {@link #LNG}),
 * off at T0 + 2 s (the anchor), then towed at 20 km/h: readings at T0 + 15 s and T0 + 30 s, 300 m and 600 m north,
 * so the hold is 15 s into its 60 s with 2 TRUE readings. No episode yet.
 */
public final class VehicleMovedStateV11Scenario {
    private VehicleMovedStateV11Scenario() {}

    public static final String FIXTURE = "src/test/resources/critical-events/engine-v11-parked-anchor.snapshot";
    public static final String V = "V-MOVED-V11";
    public static final long T0 = 1_700_000_000_000L;
    public static final double LAT = 47.6062, LNG = -122.3321;
    /** Degrees of latitude per 300 m. */
    public static final double STEP_DEG = 0.0026979;

    /** Registers an empty store, no condition rules and the geofence catalog (vehicle_moved enabled) under id. */
    public static InMemoryEpisodeStore register(String id) {
        InMemoryEpisodeStore store = InMemoryEpisodeStore.register(id);
        List<SignalCatalog.Entry> e = List.of(
                new SignalCatalog.Entry(60, "ignitionOn", List.of(), "bool", null, "Vehicle.CMS.Powertrain.IgnitionOn"),
                new SignalCatalog.Entry(66, "speed", List.of(), "km/h", null, "Vehicle.Speed"));
        FixedRuleSource.set(id, SignalCatalog.of(e), List.of());
        CriticalEventEngineFenceTest.SwitchScanner.ROWS.put(id, List.of());
        CriticalEventEngineFenceTest.SwitchScanner.RULES.put(id, CriticalEventEngineFenceTest.catalogRows(true, null));
        CriticalEventEngineFenceTest.SwitchScanner.FAIL.put(id, false);
        CriticalEventEngineFenceTest.SwitchScanner.RULE_SCANS.put(id, 0);
        return store;
    }

    /** A RocksDB-backed engine harness with fences (not opened). */
    public static KeyedOneInputStreamOperatorTestHarness<String, String, String> harness(String id) throws Exception {
        FenceSource fences = FenceSource.reloadingBounds("fences", new CriticalEventEngineFenceTest.SwitchScanner(id),
                "rules");
        CriticalEventEngine engine = new CriticalEventEngine(FixedRuleSource.ref(id), InMemoryEpisodeStore.factory(id),
                vehicleId -> null, null, fences, null);
        KeyedOneInputStreamOperatorTestHarness<String, String, String> h = new KeyedOneInputStreamOperatorTestHarness<>(
                new KeyedProcessOperator<>(engine), CriticalEventEngine.VEHICLE_ID, Types.STRING);
        h.setStateBackend(new EmbeddedRocksDBStateBackend());
        return h;
    }

    /** A simulator record at T0 + {@code offsetMs}, {@code steps} * 300 m north, processed 500 ms later. */
    public static void feed(KeyedOneInputStreamOperatorTestHarness<String, String, String> h, long offsetMs,
                            int steps, double ignition, double kmh) throws Exception {
        long pt = T0 + offsetMs + 500L;
        h.setStateTtlProcessingTime(pt);
        h.setProcessingTime(pt);
        h.processElement(Records.sim(V, T0 + offsetMs).put("lat", LAT + steps * STEP_DEG).put("lng", LNG)
                .put("ignitionOn", ignition).put("speed", kmh).json(), pt);
    }

    public static void write(String path) throws Exception {
        String id = "moved-v11-writer";
        InMemoryEpisodeStore store = register(id);
        KeyedOneInputStreamOperatorTestHarness<String, String, String> h = harness(id);
        h.open();
        try {
            feed(h, 0, 0, 1.0, 0.0);
            feed(h, 2_000, 0, 0.0, 0.0);
            feed(h, 15_000, 1, 0.0, 20.0);
            feed(h, 30_000, 2, 0.0, 20.0);
            if (!store.episodes(V, "critical_event.vehicle_moved").isEmpty())
                throw new IllegalStateException("vehicle_moved opened before its hold");
            OperatorSubtaskState s = h.snapshotWithLocalState(1L, T0 + 30_500L,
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
