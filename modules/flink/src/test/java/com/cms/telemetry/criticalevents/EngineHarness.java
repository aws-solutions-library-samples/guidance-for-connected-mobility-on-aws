// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.streaming.api.operators.KeyedProcessOperator;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

/**
 * Keyed-harness wrapper for engine tests (architect-owned shared fixture). One instance = one operator run; a
 * {@link #restart} is a new operator with NO snapshot restore and the same {@link InMemoryEpisodeStore}, which is what
 * a Makefile start with {@code SKIP_RESTORE_FROM_SNAPSHOT} does (spec D5). State TTL runs on the harness's separate
 * TTL clock ({@code setStateTtlProcessingTime}), which {@link #feed} and {@link #advanceTo} move with processing time.
 */
public final class EngineHarness implements AutoCloseable {

    public final String id;
    public final InMemoryEpisodeStore store;
    public CriticalEventEngine engine;
    public KeyedOneInputStreamOperatorTestHarness<String, String, String> h;
    private final HashMap<String, String> fuelTypes;

    private EngineHarness(String id, InMemoryEpisodeStore store, HashMap<String, String> fuelTypes) {
        this.id = id;
        this.store = store;
        this.fuelTypes = fuelTypes;
    }

    /** Validates the given rows against {@link TestCatalog#catalog()} (fails the test on a refused row). */
    public static List<EventRule> rules(List<com.fasterxml.jackson.databind.JsonNode> rows) {
        return rules(rows, TestCatalog.catalog());
    }

    /** Validates the given rows against the provided catalog (fails the test on a refused row). */
    public static List<EventRule> rules(List<com.fasterxml.jackson.databind.JsonNode> rows, SignalCatalog catalog) {
        List<EventRule> out = new ArrayList<>();
        for (com.fasterxml.jackson.databind.JsonNode row : rows) {
            EventRuleValidator.Result r = EventRuleValidator.validate(row, catalog);
            if (!r.isOk()) throw new AssertionError("fixture row refused: " + r.eventId + " " + r.errorCode + " " + r.errorMessage);
            out.add(r.rule);
        }
        return out;
    }

    public static List<EventRule> stage1Rules() {
        return rules(TestCatalog.stage1Rows());
    }

    /**
     * Starts an operator with a fresh store registered under {@code id}.
     * @param fuelTypes vehicleId → registry fuel type; a vehicle absent from the map is "unknown"
     */
    public static EngineHarness start(String id, List<EventRule> rules, Map<String, String> fuelTypes) throws Exception {
        EngineHarness e = new EngineHarness(id, InMemoryEpisodeStore.register(id), new HashMap<>(fuelTypes));
        FixedRuleSource.set(id, TestCatalog.catalog(), rules);
        e.openOperator();
        return e;
    }

    /** Start with an explicit SignalCatalog (for VSS-unit tests). */
    public static EngineHarness start(String id, List<EventRule> rules, SignalCatalog catalog) throws Exception {
        EngineHarness e = new EngineHarness(id, InMemoryEpisodeStore.register(id), new HashMap<>());
        FixedRuleSource.set(id, catalog, rules);
        e.openOperator();
        return e;
    }

    /** Start with an explicit SignalCatalog and fuel-type map. */
    public static EngineHarness start(String id, List<EventRule> rules, SignalCatalog catalog,
                                       Map<String, String> fuelTypes) throws Exception {
        EngineHarness e = new EngineHarness(id, InMemoryEpisodeStore.register(id), new HashMap<>(fuelTypes));
        FixedRuleSource.set(id, catalog, rules);
        e.openOperator();
        return e;
    }

    public static EngineHarness start(String id, List<EventRule> rules) throws Exception {
        return start(id, rules, Map.of());
    }

    /** Start with an explicit FuelTypeLookup (e.g. one that throws, to verify fail-open). */
    public static EngineHarness startWith(String id, List<EventRule> rules,
                                           CriticalEventEngine.FuelTypeLookup lookup) throws Exception {
        EngineHarness e = new EngineHarness(id, InMemoryEpisodeStore.register(id), new HashMap<>());
        FixedRuleSource.set(id, TestCatalog.catalog(), rules);
        e.openOperatorWith(lookup);
        return e;
    }

    private void openOperatorWith(CriticalEventEngine.FuelTypeLookup lookup) throws Exception {
        engine = new CriticalEventEngine(FixedRuleSource.ref(id), InMemoryEpisodeStore.factory(id), lookup);
        h = new KeyedOneInputStreamOperatorTestHarness<>(new KeyedProcessOperator<>(engine),
                CriticalEventEngine.VEHICLE_ID, Types.STRING);
        h.open();
    }

    private void openOperatorWithBackend(CriticalEventEngine.FuelTypeLookup lookup,
                                          org.apache.flink.runtime.state.StateBackend backend) throws Exception {
        engine = new CriticalEventEngine(FixedRuleSource.ref(id), InMemoryEpisodeStore.factory(id), lookup);
        h = new KeyedOneInputStreamOperatorTestHarness<>(new KeyedProcessOperator<>(engine),
                CriticalEventEngine.VEHICLE_ID, Types.STRING);
        if (backend != null) h.setStateBackend(backend);
        h.open();
    }

    /** Creates a RocksDB-backed harness (EmbeddedRocksDBStateBackend). Used by {@code CriticalEventEngineRocksDbTest}. */
    public static EngineHarness startWithRocksDb(String id, List<EventRule> rules) throws Exception {
        EngineHarness e = new EngineHarness(id, InMemoryEpisodeStore.register(id), new HashMap<>());
        FixedRuleSource.set(id, TestCatalog.catalog(), rules);
        e.openOperatorWithBackend(vehicleId -> null,
                new org.apache.flink.contrib.streaming.state.EmbeddedRocksDBStateBackend());
        return e;
    }

    /** RocksDB-backed harness with an explicit catalog (onset tests: RocksDB {@code get} returns a copy). */
    public static EngineHarness startWithRocksDb(String id, List<EventRule> rules, SignalCatalog catalog)
            throws Exception {
        EngineHarness e = new EngineHarness(id, InMemoryEpisodeStore.register(id), new HashMap<>());
        FixedRuleSource.set(id, catalog, rules);
        e.openOperatorWithBackend(vehicleId -> null,
                new org.apache.flink.contrib.streaming.state.EmbeddedRocksDBStateBackend());
        return e;
    }

    private void openOperator() throws Exception {
        final HashMap<String, String> fuel = fuelTypes;
        CriticalEventEngine.FuelTypeLookup lookup = vehicleId -> fuel.get(vehicleId);
        engine = new CriticalEventEngine(FixedRuleSource.ref(id), InMemoryEpisodeStore.factory(id), lookup);
        h = new KeyedOneInputStreamOperatorTestHarness<>(new KeyedProcessOperator<>(engine),
                CriticalEventEngine.VEHICLE_ID, Types.STRING);
        h.open();
    }

    /** New operator, no state restore, same store and rules (a restart without a snapshot). */
    public EngineHarness restart() throws Exception {
        long now = h.getProcessingTime();
        h.close();
        openOperator();
        h.setStateTtlProcessingTime(now);
        h.setProcessingTime(now);
        return this;
    }

    /** Replaces the rules the operator sees from its next record (rule-version tests). */
    public void setRules(List<EventRule> rules) {
        FixedRuleSource.set(id, TestCatalog.catalog(), rules);
    }

    /** Sets processing time, then feeds one record. Processing time must not go backwards. */
    public void feed(Records record, long processingTimeMs) throws Exception {
        h.setStateTtlProcessingTime(processingTimeMs);
        h.setProcessingTime(processingTimeMs);
        h.processElement(record.json(), processingTimeMs);
    }

    /** Advances processing time (fires due processing-time timers). */
    public void advanceTo(long processingTimeMs) throws Exception {
        h.setStateTtlProcessingTime(processingTimeMs);
        h.setProcessingTime(processingTimeMs);
    }

    /** A simulator record with the four tire pressures (fields tire_pressure_fl..rr, PSI). */
    public static Records tires(String vehicleId, long carTimeMs, double fl, double fr, double rl, double rr) {
        return Records.sim(vehicleId, carTimeMs)
                .put("tire_pressure_fl", fl).put("tire_pressure_fr", fr)
                .put("tire_pressure_rl", rl).put("tire_pressure_rr", rr);
    }

    @Override
    public void close() throws Exception {
        if (h != null) h.close();
    }
}
