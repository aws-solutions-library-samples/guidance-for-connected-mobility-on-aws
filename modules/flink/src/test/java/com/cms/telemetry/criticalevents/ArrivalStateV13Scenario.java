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
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.io.File;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;

/**
 * Geofencing F7.5 (security g7 c3 S1): the arrival keyed state the engine writes before F7.5 added
 * {@code arrival-resume-after}, so {@code CriticalEventEngineArrivalTest} can restore it into the new engine.
 *
 * <p>The fixture {@value #FIXTURE} was written ONCE by {@link #main} on {@code wip/geofencing-f75} at
 * {@code 0f3419ba9}'s engine (the v13 state shape, before F7.5). Do not regenerate it with later code: that would test
 * the new engine against itself.
 *
 * <p>Written on the heap backend: the pre-F7.5 engine's {@code arrivalTimerState.update(null)} throws on RocksDB with
 * TTL (a TTL wrapper around a null {@code Long}), so that engine can't run an arrival fire on RocksDB at all (F7.5
 * replaced those calls with {@code clear()}). A canonical savepoint is backend-neutral; the test restores it into
 * RocksDB, the production backend.
 *
 * <p>State (car {@link #V}, heap, canonical savepoint): 4 vehicle-scoped arrival fences {@code gf-p0}..{@code gf-p3},
 * window every day 08:00-10:00 UTC; the car reports 1 km outside at Mon 07:00, 07:00:15 and 09:00, so every fence's
 * state is tracked from before the window and the car's one arrival timer is set for Mon 10:00. Nothing opened yet.
 * Snapshot at processing time Mon 09:00:00.5.
 */
public final class ArrivalStateV13Scenario {
    private ArrivalStateV13Scenario() {}

    public static final String FIXTURE = "src/test/resources/critical-events/engine-v13-arrival.snapshot";
    public static final String V = "V-ARR-V13";
    private static final long H = 3_600_000L;
    public static final long MON_0000 = 1_799_020_800_000L;   // 2027-01-04T00:00:00Z, a Monday
    public static final long MON_0700 = MON_0000 + 7 * H;
    public static final long MON_0900 = MON_0000 + 9 * H;
    public static final long MON_1000 = MON_0000 + 10 * H;
    public static final double OUT_LAT = 47.6242, OUT_LNG = -122.3321;   // 1.0 km outside the edge

    public static List<Map<String, AttributeValue>> fences() {
        List<Map<String, AttributeValue>> out = new ArrayList<>();
        for (int i = 0; i < 4; i++) {
            out.add(CriticalEventEngineArrivalTest.arrivalFence("gf-p" + i, V, "vehicle",
                    CriticalEventEngineArrivalTest.arrivalRule("08:00", "10:00", "120")));
        }
        return out;
    }

    /** Registers an empty store, no condition rules, the 4 fences and the geofence catalog under id. */
    public static InMemoryEpisodeStore register(String id) {
        InMemoryEpisodeStore store = InMemoryEpisodeStore.register(id);
        List<SignalCatalog.Entry> e = List.of(
                new SignalCatalog.Entry(60, "ignitionOn", List.of(), "bool", null, "Vehicle.CMS.Powertrain.IgnitionOn"),
                new SignalCatalog.Entry(66, "speed", List.of(), "mph", null, "Vehicle.Speed"));
        FixedRuleSource.set(id, SignalCatalog.of(e), List.of());
        CriticalEventEngineFenceTest.SwitchScanner.ROWS.put(id, fences());
        CriticalEventEngineFenceTest.SwitchScanner.RULES.put(id, CriticalEventEngineFenceTest.catalogRows(true, null));
        CriticalEventEngineFenceTest.SwitchScanner.FAIL.put(id, false);
        CriticalEventEngineFenceTest.SwitchScanner.RULE_SCANS.put(id, 0);
        return store;
    }

    /** An engine harness with fences (not opened), RocksDB-backed when {@code rocksDb}. */
    public static KeyedOneInputStreamOperatorTestHarness<String, String, String> harness(String id, boolean rocksDb)
            throws Exception {
        FenceSource fences = FenceSource.reloadingBounds("fences", new CriticalEventEngineFenceTest.SwitchScanner(id),
                "rules", FenceSource.DirectExecutor.INSTANCE);
        CriticalEventEngine engine = new CriticalEventEngine(FixedRuleSource.ref(id), InMemoryEpisodeStore.factory(id),
                vehicleId -> null, null, fences, null);
        KeyedOneInputStreamOperatorTestHarness<String, String, String> h = new KeyedOneInputStreamOperatorTestHarness<>(
                new KeyedProcessOperator<>(engine), CriticalEventEngine.VEHICLE_ID, Types.STRING);
        if (rocksDb) h.setStateBackend(new EmbeddedRocksDBStateBackend());
        return h;
    }

    /** A record at car time {@code carMs}, 1 km outside the fences, processed 500 ms later. */
    public static void out(KeyedOneInputStreamOperatorTestHarness<String, String, String> h, long carMs)
            throws Exception {
        long pt = carMs + 500L;
        h.setStateTtlProcessingTime(pt);
        h.setProcessingTime(pt);
        h.processElement(Records.sim(V, carMs).put("lat", OUT_LAT).put("lng", OUT_LNG).json(), pt);
    }

    public static void write(String path) throws Exception {
        String id = "arrival-v13-writer";
        InMemoryEpisodeStore store = register(id);
        KeyedOneInputStreamOperatorTestHarness<String, String, String> h = harness(id, false);
        h.open();
        try {
            out(h, MON_0700);
            out(h, MON_0700 + 15_000L);
            out(h, MON_0900);
            for (int i = 0; i < 4; i++) {
                if (!store.episodes(V, "critical_event.geofence_missed_arrival@gf-p" + i).isEmpty())
                    throw new IllegalStateException("a missed arrival opened before its deadline");
            }
            OperatorSubtaskState s = h.snapshotWithLocalState(1L, MON_0900 + 500L,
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
