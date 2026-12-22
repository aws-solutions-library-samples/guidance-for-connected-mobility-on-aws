// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.cms.telemetry.criticalevents.geofence.FenceSource;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.runtime.checkpoint.OperatorSubtaskState;
import org.apache.flink.streaming.api.operators.KeyedProcessOperator;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;
import org.junit.After;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.util.AbstractList;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicLong;

import static org.junit.Assert.*;

/**
 * Geofencing review g4 engine fixes: W1 (a failed fleet read is not "no fleet"), ui W2 (dwell episodes carry
 * {@code minutes}), S6 (a geofencing failure does not stop the stage 1/2 rules). All texts and numbers are literals.
 */
public class CriticalEventEngineG4FixTest {

    private static final long T0 = 1_766_000_000_000L;
    private static final String V = "V1";
    private static final String GF = "gf-n01";
    private static final double IN_LAT = 47.6062, IN_LNG = -122.3321;
    private static final double OUT_LAT = 47.6242, OUT_LNG = -122.3321;
    private static final String ENTER = "critical_event.geofence_enter@gf-n01";
    private static final String EXIT = "critical_event.geofence_exit@gf-n01";
    private static final String DWELL = "critical_event.geofence_dwell@gf-n01";
    private static final String MOVED = "critical_event.vehicle_moved";
    private static final String SPEED = "critical_event.geofence_speed@gf-n01";

    /** Raw vehicle-row fleetId per test id; "!" = the GetItem throws. */
    static final Map<String, String> FLEETS = new ConcurrentHashMap<>();
    /** KnownPlaceLookup clock per test id. */
    static final Map<String, AtomicLong> CLOCKS = new ConcurrentHashMap<>();
    /** Fence-table and rules-table rows per test id; a null rules entry = the rules scan result throws on use. */
    static final Map<String, List<Map<String, AttributeValue>>> FENCES = new ConcurrentHashMap<>();
    static final Map<String, Boolean> RULES_THROW = new ConcurrentHashMap<>();

    static final class Scanner implements EventRuleSource.TableScanner {
        final String id;
        Scanner(String id) { this.id = id; }
        @Override
        public List<Map<String, AttributeValue>> scanAll(String tableName) {
            if ("rules".equals(tableName)) {
                if (RULES_THROW.getOrDefault(id, false)) return new ExplodingList();
                return CriticalEventEngineFenceTest.catalogRows(true, null);
            }
            return FENCES.getOrDefault(id, List.of());
        }
    }

    /** A scan result that throws an unchecked exception when read (outside FenceSource's scan try/catch). */
    static final class ExplodingList extends AbstractList<Map<String, AttributeValue>> {
        @Override public Map<String, AttributeValue> get(int i) { throw new IllegalStateException("boom"); }
        @Override public int size() { throw new IllegalStateException("boom"); }
    }

    private KeyedOneInputStreamOperatorTestHarness<String, String, String> h;
    private CriticalEventEngine engine;
    private FenceSource fences;
    private InMemoryEpisodeStore store;

    @After
    public void close() throws Exception {
        if (h != null) h.close();
    }

    // ── fixtures ─────────────────────────────────────────────────────────────

    private static AttributeValue s(String v) { return AttributeValue.builder().s(v).build(); }
    private static AttributeValue n(String v) { return AttributeValue.builder().n(v).build(); }

    private static AttributeValue rule(String type, String param, String value) {
        Map<String, AttributeValue> r = new LinkedHashMap<>();
        r.put("type", s(type));
        if (param != null) r.put(param, n(value));
        return AttributeValue.builder().m(r).build();
    }

    /** A schema-2 1 km circle around (47.6062, -122.3321); {@code fleetId} null → vehicle-scoped for V1. */
    private static Map<String, AttributeValue> fence(String fleetId, List<AttributeValue> rules) {
        Map<String, AttributeValue> item = new LinkedHashMap<>();
        item.put("geofenceId", s(GF));
        item.put("schemaVersion", n("2"));
        if (fleetId != null) {
            item.put("scope", s("fleet"));
            item.put("fleetId", s(fleetId));
        } else {
            item.put("scope", s("vehicle"));
            item.put("vehicleId", s(V));
        }
        item.put("name", s("North Depot"));
        item.put("shape", s("circle"));
        item.put("centerLat", n("47.6062"));
        item.put("centerLng", n("-122.3321"));
        item.put("radiusKm", n("1.0"));
        item.put("rules", AttributeValue.builder().l(rules).build());
        item.put("active", AttributeValue.builder().bool(true).build());
        item.put("createdAt", s("2026-12-01T00:00:00+00:00"));
        item.put("version", n("1"));
        return item;
    }

    private static KnownPlaceLookup places(String id) {
        KnownPlaceLookup.FleetGetter fleet = vehicleId -> {
            String f = FLEETS.get(id);
            if ("!".equals(f)) throw new RuntimeException("GetItem failed");
            return f;
        };
        return new KnownPlaceLookup("vehicles", "geofences", "fleet-locations", "us-west-2",
                fleet, fleetId -> List.of(), vehicleId -> List.of(), () -> CLOCKS.get(id).get());
    }

    private CriticalEventEngine newEngine(String id, List<EventRule> rules, SignalCatalog catalog) {
        FixedRuleSource.set(id, catalog, rules);
        fences = FenceSource.reloadingBounds("fences", new Scanner(id), "rules",
                com.cms.telemetry.criticalevents.geofence.FenceSource.DirectExecutor.INSTANCE);
        return new CriticalEventEngine(FixedRuleSource.ref(id), InMemoryEpisodeStore.factory(id),
                vehicleId -> null, places(id), fences, null);
    }

    private void open(String id, List<EventRule> rules, SignalCatalog catalog, OperatorSubtaskState restore)
            throws Exception {
        engine = newEngine(id, rules, catalog);
        h = new KeyedOneInputStreamOperatorTestHarness<>(new KeyedProcessOperator<>(engine),
                CriticalEventEngine.VEHICLE_ID, Types.STRING);
        if (restore != null) {
            h.setup();
            h.initializeState(restore);
        }
        h.open();
    }

    private void startFence(String id, String fleetId, List<AttributeValue> rules) throws Exception {
        store = InMemoryEpisodeStore.register(id);
        FENCES.put(id, List.of(fence(fleetId, rules)));
        RULES_THROW.put(id, false);
        CLOCKS.put(id, new AtomicLong(0));
        open(id, List.of(), fenceCatalog(), null);
    }

    private static SignalCatalog fenceCatalog() {
        List<SignalCatalog.Entry> e = new ArrayList<>();
        e.add(new SignalCatalog.Entry(60, "ignitionOn", List.of(), "bool", null, "Vehicle.CMS.Powertrain.IgnitionOn"));
        e.add(new SignalCatalog.Entry(66, "speed", List.of(), "mph", null, "Vehicle.Speed"));
        return SignalCatalog.of(e);
    }

    private void feed(long carMs, double lat, double lng, Double speedMph) throws Exception {
        Records r = Records.sim(V, carMs).put("lat", lat).put("lng", lng);
        if (speedMph != null) r.put("speed", speedMph);
        long proc = carMs + 500;
        h.setStateTtlProcessingTime(proc);
        h.setProcessingTime(proc);
        h.processElement(r.json(), proc);
    }

    private void loc(long carMs, double lat, double lng) throws Exception {
        feed(carMs, lat, lng, null);
    }

    // ── W1: fleet unknown is not "no fleet" ──────────────────────────────────

    @Test
    public void fleetReadFailureLeavesFleetFenceEpisodeOpenAndCounts() throws Exception {
        String id = "g4-w1";
        FLEETS.put(id, "F1");
        startFence(id, "F1", List.of(rule("enter", null, null), rule("exit", null, null)));
        loc(T0, OUT_LAT, OUT_LNG);
        loc(T0 + 2_000, OUT_LAT, OUT_LNG);
        loc(T0 + 4_000, IN_LAT, IN_LNG);
        loc(T0 + 6_000, IN_LAT, IN_LNG);
        assertEquals(1, store.episodes(V, ENTER).size());
        assertEquals(Episode.Status.OPEN, store.episodes(V, ENTER).get(0).status);

        // Task restart from a snapshot: keyed state kept, the lookup's fleet cache empty, and the GetItem fails.
        OperatorSubtaskState snap = h.snapshot(1L, T0 + 6_500);
        h.close();
        FLEETS.put(id, "!");
        open(id, List.of(), fenceCatalog(), snap);
        loc(T0 + 8_000, IN_LAT, IN_LNG);
        loc(T0 + 10_000, IN_LAT, IN_LNG);
        assertEquals(1, store.episodes(V, ENTER).size());
        assertEquals("episode not closed CLOSED_FENCE_CHANGED", Episode.Status.OPEN,
                store.episodes(V, ENTER).get(0).status);
        assertTrue(store.episodes(V, EXIT).isEmpty());
        assertEquals("fleet unknown, counted per record", 2, engine.geofenceFleetUnknown());

        // The read recovers (failed read cached 60 s); the car stays inside: the same episode, no new one.
        FLEETS.put(id, "F1");
        CLOCKS.get(id).set(61_000);
        loc(T0 + 12_000, IN_LAT, IN_LNG);
        loc(T0 + 14_000, IN_LAT, IN_LNG);
        assertEquals(2, engine.geofenceFleetUnknown());
        assertEquals(1, store.episodes(V, ENTER).size());
        assertEquals(Episode.Status.OPEN, store.episodes(V, ENTER).get(0).status);
        assertEquals("EP#critical_event.geofence_enter@gf-n01#" + (T0 + 6_000),
                store.episodes(V, ENTER).get(0).opened.episodeKey);
        assertTrue(store.episodes(V, EXIT).isEmpty());
        // fence-state intact: leaving still closes the enter and opens exit
        loc(T0 + 16_000, OUT_LAT, OUT_LNG);
        loc(T0 + 18_000, OUT_LAT, OUT_LNG);
        assertEquals(Episode.Status.CLEARED, store.episodes(V, ENTER).get(0).status);
        assertEquals(1, store.episodes(V, EXIT).size());
    }

    /** One record with ignition and speed (mph), processed 0.5 s after car time. */
    private void feedIgn(long carMs, double lat, double lng, double ignition, double speedMph) throws Exception {
        Records r = Records.sim(V, carMs).put("lat", lat).put("lng", lng).put("ignitionOn", ignition)
                .put("speed", speedMph);
        long proc = carMs + 500;
        h.setStateTtlProcessingTime(proc);
        h.setProcessingTime(proc);
        h.processElement(r.json(), proc);
    }

    @Test
    public void fleetUnknownSkipsFencesButVehicleMovedStillOpens() throws Exception {
        // review g4 cycle 2 W1: vehicle_moved needs no fleet, so a failed fleet read must not suppress it
        String id = "g4-w1-moved";
        FLEETS.put(id, "!");
        startFence(id, "F1", List.of(rule("enter", null, null), rule("exit", null, null)));
        feedIgn(T0, IN_LAT, IN_LNG, 1.0, 0.0);              // parked inside the fleet fence, ignition on
        feedIgn(T0 + 2_000, IN_LAT, IN_LNG, 0.0, 0.0);      // ignition off: the parked anchor
        for (int i = 1; i <= 8; i++) {                       // towed north at 12 mph, every 15 s, ignition off
            long t = T0 + 2_000 + i * 15_000L;
            feedIgn(t, IN_LAT + i * 0.003, IN_LNG, 0.0, 12.0);
        }
        assertEquals("vehicle_moved opens with the fleet unknown", 1, store.episodes(V, MOVED).size());
        assertEquals(Episode.Status.OPEN, store.episodes(V, MOVED).get(0).status);
        assertTrue("no fence episode while the fleet is unknown", store.episodes(V, ENTER).isEmpty());
        assertTrue(store.episodes(V, EXIT).isEmpty());
        assertEquals("every fence record counted", 10, engine.geofenceFleetUnknown());
    }

    @Test
    public void failedFleetReadAfterAGoodReadReturnsLastKnownFleet() throws Exception {
        // review g4 cycle 2 S1: the "last-known" half of fleetOf's contract
        String id = "g4-s1-lastknown";
        FLEETS.put(id, "F1");
        CLOCKS.put(id, new AtomicLong(0));
        KnownPlaceLookup lookup = places(id);
        assertEquals("F1", lookup.fleetOf(V));
        FLEETS.put(id, "!");
        CLOCKS.get(id).set(KnownPlaceLookup.PLACES_TTL_MS + 1);  // cache expired, the re-read fails
        assertEquals("last-known fleet kept, no throw", "F1", lookup.fleetOf(V));
    }

    @Test
    public void fleetReadFailureWithIgnitionRecordsLeavesFleetFenceEpisodeOpen() throws Exception {
        // review g4 cycle 3 W1: records carrying ignition (the normal telemetry shape) reach the moved block, so
        // only the fence-block guard keeps the fleet fence's episode from closing CLOSED_FENCE_CHANGED
        String id = "g4-w1-ign";
        FLEETS.put(id, "F1");
        startFence(id, "F1", List.of(rule("enter", null, null), rule("exit", null, null)));
        feedIgn(T0, OUT_LAT, OUT_LNG, 1.0, 0.0);
        feedIgn(T0 + 2_000, OUT_LAT, OUT_LNG, 1.0, 0.0);
        feedIgn(T0 + 4_000, IN_LAT, IN_LNG, 1.0, 0.0);
        feedIgn(T0 + 6_000, IN_LAT, IN_LNG, 1.0, 0.0);
        assertEquals(Episode.Status.OPEN, store.episodes(V, ENTER).get(0).status);

        OperatorSubtaskState snap = h.snapshot(1L, T0 + 6_500);
        h.close();
        FLEETS.put(id, "!");
        open(id, List.of(), fenceCatalog(), snap);
        feedIgn(T0 + 8_000, IN_LAT, IN_LNG, 1.0, 0.0);
        feedIgn(T0 + 10_000, IN_LAT, IN_LNG, 1.0, 0.0);
        assertEquals(1, store.episodes(V, ENTER).size());
        assertEquals("episode not closed CLOSED_FENCE_CHANGED", Episode.Status.OPEN,
                store.episodes(V, ENTER).get(0).status);
        assertTrue(store.episodes(V, EXIT).isEmpty());
        assertEquals(2, engine.geofenceFleetUnknown());
    }

    @Test
    public void carWithNoFleetIsNotFleetUnknown() throws Exception {
        String id = "g4-w1-nofleet";
        FLEETS.remove(id);
        startFence(id, null, List.of(rule("enter", null, null), rule("exit", null, null)));
        loc(T0, OUT_LAT, OUT_LNG);
        loc(T0 + 2_000, OUT_LAT, OUT_LNG);
        loc(T0 + 4_000, IN_LAT, IN_LNG);
        loc(T0 + 6_000, IN_LAT, IN_LNG);
        assertEquals(0, engine.geofenceFleetUnknown());
        assertEquals(1, store.episodes(V, ENTER).size());
    }

    // ── ui W2: dwell episodes carry minutes ──────────────────────────────────

    @Test
    public void dwellEpisodeCarriesRuleMinutesOthersDoNot() throws Exception {
        String id = "g4-dwell";
        FLEETS.remove(id);
        startFence(id, null, List.of(rule("enter", null, null), rule("exit", null, null),
                rule("dwell", "minutes", "7.6"), rule("speed", "limit_kph", "50")));
        loc(T0, OUT_LAT, OUT_LNG);
        loc(T0 + 2_000, OUT_LAT, OUT_LNG);
        for (int i = 0; i <= 10; i++) {                   // inside at 40 mph (64.4 km/h > 50) for 20 s
            feed(T0 + 4_000 + i * 2_000L, IN_LAT, IN_LNG, 40.0);
        }
        for (int i = 1; i <= 48; i++) {                   // then parked inside, every 10 s for 8 min
            feed(T0 + 24_000 + i * 10_000L, IN_LAT, IN_LNG, 0.0);
        }
        long t = T0 + 24_000 + 49 * 10_000L;
        loc(t, OUT_LAT, OUT_LNG);
        loc(t + 2_000, OUT_LAT, OUT_LNG);

        List<InMemoryEpisodeStore.Stored> dwell = store.episodes(V, DWELL);
        assertEquals(1, dwell.size());
        Object minutes = dwell.get(0).opened.attributes.get("minutes");
        assertTrue("minutes is an integer", minutes instanceof Integer);
        assertEquals("floor of the rule's 7.6 min (the text says \"for over\")", 7, minutes);
        for (String subject : new String[]{ENTER, EXIT, SPEED}) {
            List<InMemoryEpisodeStore.Stored> eps = store.episodes(V, subject);
            assertEquals(subject, 1, eps.size());
            assertFalse(subject + " has no minutes", eps.get(0).opened.attributes.containsKey("minutes"));
        }
    }

    // ── S6: a geofencing failure does not stop the stage 1/2 rules ───────────

    @Test
    public void geofenceRuntimeFailureStillOpensStage1P0Episode() throws Exception {
        String id = "g4-s6";
        store = InMemoryEpisodeStore.register(id);
        FENCES.put(id, List.of());
        RULES_THROW.put(id, true);                         // every FenceSource load throws an unchecked exception
        CLOCKS.put(id, new AtomicLong(0));
        open(id, EngineHarness.stage1Rules(), TestCatalog.catalog(), null);
        long base = T0;
        for (int i = 0; i < 4; i++) {
            long ct = base + i * 15_000L;
            tires(ct, 32);
        }
        for (int i = 0; i < 4; i++) {
            long ct = base + 60_000 + i * 15_000L;
            tires(ct, 25);
        }
        tires(base + 120_000, 25);
        // F68.2: FenceSource absorbs an unchecked load exception and counts it as FenceSourceStale
        assertTrue("geofence failure counted", fences.staleCount() >= 1);
        List<InMemoryEpisodeStore.Stored> eps = store.episodes(V, TestCatalog.EVT_FAST_LEAK);
        assertEquals("stage 1 P0 fast leak still opens", 1, eps.size());
        assertEquals(Episode.Status.OPEN, eps.get(0).status);
    }

    /** Review f68-2 c1 W2: a failure the fence source doesn't absorb reaches S6; stage 1 P0 still opens. */
    @Test
    public void geofenceFailureOutsideTheFenceSourceStillOpensStage1P0Episode() throws Exception {
        String id = "g4-s6-reach";
        store = InMemoryEpisodeStore.register(id);
        FENCES.put(id, List.of(fence("F1", List.of(rule("enter", null, null)))));
        RULES_THROW.put(id, false);
        FLEETS.put(id, "F1");
        CLOCKS.put(id, new AtomicLong(0));
        open(id, EngineHarness.stage1Rules(), TestCatalog.catalog(), null);
        CLOCKS.remove(id);   // KnownPlaceLookup's clock now throws (an NPE) inside evaluateGeofencing
        long base = T0;
        for (int i = 0; i < 4; i++) tiresAt(base + i * 15_000L, 32);
        for (int i = 0; i < 4; i++) tiresAt(base + 60_000 + i * 15_000L, 25);
        tiresAt(base + 120_000, 25);
        assertTrue("S6 counted", engine.geofenceEvaluationFailed() >= 1);
        assertEquals("not a fence-source failure", 0L, fences.staleCount());
        List<InMemoryEpisodeStore.Stored> eps = store.episodes(V, TestCatalog.EVT_FAST_LEAK);
        assertEquals("stage 1 P0 fast leak still opens", 1, eps.size());
        assertEquals(Episode.Status.OPEN, eps.get(0).status);
    }

    private void tiresAt(long ct, double fl) throws Exception {
        long proc = ct + 1_000;
        h.setStateTtlProcessingTime(proc);
        h.setProcessingTime(proc);
        h.processElement(EngineHarness.tires(V, ct, fl, 32, 32, 32).put("lat", IN_LAT).put("lng", IN_LNG).json(), proc);
    }

    /** F68.2: closing the engine stops its fence source's reload thread. */
    @Test
    public void closingTheEngineClosesItsFenceSource() throws Exception {
        String id = "g4-close";
        store = InMemoryEpisodeStore.register(id);
        FENCES.put(id, List.of());
        RULES_THROW.put(id, false);
        CLOCKS.put(id, new AtomicLong(0));
        open(id, EngineHarness.stage1Rules(), TestCatalog.catalog(), null);
        tires(T0, 32);
        assertFalse(fences.isClosed());
        h.close();
        h = null;
        assertTrue("engine close() closes the fence source", fences.isClosed());
    }

    private void tires(long ct, double fl) throws Exception {
        long proc = ct + 1_000;
        h.setStateTtlProcessingTime(proc);
        h.setProcessingTime(proc);
        h.processElement(EngineHarness.tires(V, ct, fl, 32, 32, 32).json(), proc);
    }
}
