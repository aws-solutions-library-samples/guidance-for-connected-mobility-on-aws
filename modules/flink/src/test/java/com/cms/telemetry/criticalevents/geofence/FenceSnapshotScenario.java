// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import com.cms.telemetry.criticalevents.CriticalEventEngine;
import com.cms.telemetry.criticalevents.EngineHarness;
import com.cms.telemetry.criticalevents.EventRule;
import com.cms.telemetry.criticalevents.FixedRuleSource;
import com.cms.telemetry.criticalevents.InMemoryEpisodeStore;
import com.cms.telemetry.criticalevents.PowertrainLookup;
import com.cms.telemetry.criticalevents.TestCatalog;
import com.fasterxml.jackson.databind.ObjectMapper;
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
 * The stage 2a engine scenario behind {@code FenceSnapshotCompatTest} (spec D4: "a test restores 2a snapshot bytes
 * with the stage 3 serializer"). Compiles against stage 2a code only, so the fixture can be written before stage 3
 * exists.
 *
 * <p>The fixture {@value #FIXTURE} was written ONCE by {@link #main} on stage 2a's engine (branch
 * {@code wip/geofencing-main-r3}, red commit {@code fc12e4233}'s engine, before any stage 3 engine change). Do not
 * regenerate it with stage 3 code: that would test stage 3 against itself. Regenerate (only for a deliberate 2a state
 * change) from {@code modules/flink}: compile this class with the test classpath and run its {@code main}.
 *
 * <p>State in the snapshot (car {@link #V}, RocksDB, canonical savepoint): {@code rule-state} for {@link #EVT} (Kryo
 * {@code RuleState}), {@code hold-state} key {@link #HOLD_KEY} with two TRUE readings at 30 s and 34 s (4 s of 5 s
 * held), {@code newest-car-time} = {@code T0 + 34 000}, {@code rehydrated} = true.
 */
public final class FenceSnapshotScenario {
    private FenceSnapshotScenario() {}

    /** Relative to the module (surefire's working directory). */
    public static final String FIXTURE = "src/test/resources/critical-events/engine-2a-hold.snapshot";

    public static final String EVT = "critical_event.fence_compat_hold_fixture";
    public static final String HOLD_KEY = EVT + "#default#0";
    public static final String V = "V-FENCE-COMPAT";
    public static final long T0 = 1_700_000_000_000L;
    public static final long LAG = 500L;

    private static final ObjectMapper MAPPER = new ObjectMapper();

    public static List<EventRule> holdRules() throws Exception {
        String json = "{\"event_id\":\"" + EVT + "\",\"kind\":\"event\",\"rule_version\":1,"
                + "\"alert_code\":\"EVT_TIRE_FAST_LEAK\",\"severity_hint\":\"P0\",\"rule_type\":\"hold\","
                + "\"hold_ms\":5000,\"enabled\":true,"
                + "\"any_of\":[{\"label\":\"FL\",\"condition\":\"signal(196) < 20\"}],"
                + "\"clear\":{\"condition\":\"signal(196) >= 28\",\"hold_ms\":120000,\"max_open_ms\":86400000},"
                + "\"inputs\":[{\"signal_id\":196,\"unit\":\"PSI\",\"max_interval_ms\":30000,"
                + "\"valid_min\":1,\"valid_max\":80}]}";
        return EngineHarness.rules(List.of(MAPPER.readTree(json)));
    }

    /** Registers rules and an empty store under {@code id}; returns the store. */
    public static InMemoryEpisodeStore register(String id) throws Exception {
        InMemoryEpisodeStore store = InMemoryEpisodeStore.register(id);
        FixedRuleSource.set(id, TestCatalog.catalog(), holdRules());
        return store;
    }

    /** A RocksDB-backed engine harness (not opened). Same constructor as the job's keyed operator. */
    public static KeyedOneInputStreamOperatorTestHarness<String, String, String> harness(String id) throws Exception {
        CriticalEventEngine engine = new CriticalEventEngine(FixedRuleSource.ref(id), InMemoryEpisodeStore.factory(id),
                (PowertrainLookup.Source) v -> null, null);
        KeyedOneInputStreamOperatorTestHarness<String, String, String> h = new KeyedOneInputStreamOperatorTestHarness<>(
                new KeyedProcessOperator<>(engine), CriticalEventEngine.VEHICLE_ID, Types.STRING);
        h.setStateBackend(new EmbeddedRocksDBStateBackend());
        return h;
    }

    public static void feed(KeyedOneInputStreamOperatorTestHarness<String, String, String> h, long offsetMs, double fl)
            throws Exception {
        long pt = T0 + offsetMs + LAG;
        h.setStateTtlProcessingTime(pt);
        h.setProcessingTime(pt);
        h.processElement(EngineHarness.tires(V, T0 + offsetMs, fl, 30, 30, 30).json(), pt);
    }

    /** 30 PSI warm-up, then two TRUE readings (30 s, 34 s): the hold is 4 s into its 5 s. */
    public static void drive(KeyedOneInputStreamOperatorTestHarness<String, String, String> h) throws Exception {
        feed(h, 0, 30);
        feed(h, 10_000, 30);
        feed(h, 20_000, 30);
        feed(h, 30_000, 15);
        feed(h, 34_000, 15);
    }

    public static void write(String path) throws Exception {
        String id = "fence-snapshot-writer";
        InMemoryEpisodeStore store = register(id);
        KeyedOneInputStreamOperatorTestHarness<String, String, String> h = harness(id);
        h.open();
        try {
            drive(h);
            if (!store.episodes(V, EVT).isEmpty()) throw new IllegalStateException("hold opened before hold_ms");
            OperatorSubtaskState s = h.snapshotWithLocalState(1L, T0 + 34_000 + LAG,
                    SavepointType.savepoint(SavepointFormatType.CANONICAL)).getJobManagerOwnedState();
            File f = new File(path);
            f.getParentFile().mkdirs();
            OperatorSnapshotUtil.writeStateHandle(s, f.getPath());
        } finally {
            h.close();
        }
    }

    /** One-off fixture writer; see the class comment. Argument: output path (default {@link #FIXTURE}). */
    public static void main(String[] args) throws Exception {
        String path = args.length > 0 ? args[0] : FIXTURE;
        write(path);
        System.out.println("wrote " + path);
    }
}
