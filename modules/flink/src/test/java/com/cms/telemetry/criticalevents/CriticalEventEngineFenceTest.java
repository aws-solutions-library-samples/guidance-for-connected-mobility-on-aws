// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.cms.telemetry.criticalevents.geofence.FenceSource;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.streaming.api.operators.KeyedProcessOperator;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;
import org.junit.After;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;

import static org.junit.Assert.*;

/**
 * Geofencing T4.1a: the engine wires {@link FenceSource}, {@code fence-state} and {@code parked-anchor} into the
 * episode path (spec D1, D4, D5, D7; README-interfaces caller contracts). All texts and numbers are literals.
 */
public class CriticalEventEngineFenceTest {

    private static final long T0 = 1_766_000_000_000L;
    private static final long YEAR_MS = 365L * 24 * 60 * 60 * 1000;
    private static final String V = "V1";
    private static final String GF = "gf-n01";
    private static final double IN_LAT = 47.6062, IN_LNG = -122.3321;
    private static final double OUT_LAT = 47.6242, OUT_LNG = -122.3321;
    private static final String ENTER = "critical_event.geofence_enter@gf-n01";
    private static final String EXIT = "critical_event.geofence_exit@gf-n01";
    private static final String SPEED = "critical_event.geofence_speed@gf-n01";
    private static final String MOVED = "critical_event.vehicle_moved";

    /** Test scanner backed by a static registry (the operator may be serialized). Table "rules" → RULES. */
    static final class SwitchScanner implements EventRuleSource.TableScanner {
        static final Map<String, List<Map<String, AttributeValue>>> ROWS = new ConcurrentHashMap<>();
        static final Map<String, List<Map<String, AttributeValue>>> RULES = new ConcurrentHashMap<>();
        static final Map<String, Boolean> FAIL = new ConcurrentHashMap<>();
        static final Map<String, Integer> RULE_SCANS = new ConcurrentHashMap<>();
        final String id;
        SwitchScanner(String id) { this.id = id; }
        @Override
        public List<Map<String, AttributeValue>> scanAll(String tableName) {
            if (FAIL.getOrDefault(id, false)) throw new RuntimeException("scan failed");
            if ("rules".equals(tableName)) {
                RULE_SCANS.merge(id, 1, Integer::sum);
                return RULES.getOrDefault(id, List.of());
            }
            return ROWS.getOrDefault(id, List.of());
        }
    }

    private KeyedOneInputStreamOperatorTestHarness<String, String, String> h;
    private CriticalEventEngine engine;
    private InMemoryEpisodeStore store;

    @After
    public void close() throws Exception {
        if (h != null) h.close();
        speedUnit = "mph";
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

    /** A schema-2 vehicle-scoped 1 km circle around (47.6062, -122.3321) for V1. */
    private static Map<String, AttributeValue> fence(List<AttributeValue> rules) {
        return fence(GF, "2026-12-01T00:00:00+00:00", rules);
    }

    private static Map<String, AttributeValue> fence(String gf, String createdAt, List<AttributeValue> rules) {
        Map<String, AttributeValue> item = new LinkedHashMap<>();
        item.put("geofenceId", s(gf));
        item.put("schemaVersion", n("2"));
        item.put("scope", s("vehicle"));
        item.put("vehicleId", s(V));
        item.put("name", s("North Depot"));
        item.put("shape", s("circle"));
        item.put("centerLat", n("47.6062"));
        item.put("centerLng", n("-122.3321"));
        item.put("radiusKm", n("1.0"));
        item.put("rules", AttributeValue.builder().l(rules).build());
        item.put("active", AttributeValue.builder().bool(true).build());
        item.put("createdAt", s(createdAt));
        item.put("version", n("1"));
        return item;
    }

    /** One family: geofence catalog row as seed_critical_events.py writes it (values are literals here). */
    static Map<String, AttributeValue> catalogRow(String eventId, String fenceRule, boolean enabled, String severity,
                                                  String delivery, String addressee, String param, String min,
                                                  String max) {
        Map<String, AttributeValue> r = new LinkedHashMap<>();
        r.put("event_id", s(eventId));
        r.put("kind", s("event"));
        r.put("family", s("geofence"));
        r.put("severity", s(severity));
        r.put("delivery", s(delivery));
        r.put("addressee", s(addressee));
        if (fenceRule != null) r.put("fence_rule", s(fenceRule));
        Map<String, AttributeValue> pb = new LinkedHashMap<>();
        if (param != null) {
            pb.put(param, AttributeValue.builder().m(Map.of("min", n(min), "max", n(max))).build());
        }
        r.put("param_bounds", AttributeValue.builder().m(pb).build());
        r.put("enabled", AttributeValue.builder().bool(enabled).build());
        return r;
    }

    /** The six D8 rows, all enabled; {@code withArrival=false} leaves the arrival row out. */
    static List<Map<String, AttributeValue>> catalogRows(boolean withArrival, String disabledEventId) {
        List<Map<String, AttributeValue>> rows = new ArrayList<>();
        String[][] spec = {
            {"critical_event.geofence_enter", "enter", "info", "record", "fleet", null, null, null},
            {"critical_event.geofence_exit", "exit", "info", "record", "fleet", null, null, null},
            {"critical_event.geofence_dwell", "dwell", "info", "record", "fleet", "minutes", "5", "1440"},
            {"critical_event.geofence_speed", "speed", "high", "notice", "driver", "limit_kph", "5", "130"},
            {"critical_event.geofence_missed_arrival", "arrival", "info", "record", "fleet", "window_minutes", "1",
                    "720"},
            {"critical_event.vehicle_moved", null, "high", "notice", "owner_or_fleet", null, null, null},
        };
        for (String[] r : spec) {
            if (!withArrival && "arrival".equals(r[1])) continue;
            rows.add(catalogRow(r[0], r[1], !r[0].equals(disabledEventId), r[2], r[3], r[4], r[5], r[6], r[7]));
        }
        return rows;
    }

    /** Speed signal unit for the next start(); reset after each test. */
    private static String speedUnit = "mph";

    private static SignalCatalog catalog() {
        List<SignalCatalog.Entry> e = new ArrayList<>();
        e.add(new SignalCatalog.Entry(60, "ignitionOn", List.of(), "bool", null, "Vehicle.CMS.Powertrain.IgnitionOn"));
        e.add(new SignalCatalog.Entry(66, "speed", List.of(), speedUnit, null, "Vehicle.Speed"));
        return SignalCatalog.of(e);
    }

    private void start(String id, List<AttributeValue> rules, List<Map<String, AttributeValue>> catalogRows)
            throws Exception {
        startFences(id, List.of(fence(rules)), catalogRows);
    }

    void startFences(String id, List<Map<String, AttributeValue>> fenceItems,
                     List<Map<String, AttributeValue>> catalogRows) throws Exception {
        startFences(id, fenceItems, catalogRows, null);
    }

    void startFences(String id, List<Map<String, AttributeValue>> fenceItems,
                     List<Map<String, AttributeValue>> catalogRows, FleetTypeLookup fleetTypes) throws Exception {
        store = InMemoryEpisodeStore.register(id);
        FixedRuleSource.set(id, catalog(), List.of());
        SwitchScanner.ROWS.put(id, fenceItems);
        SwitchScanner.RULES.put(id, catalogRows);
        SwitchScanner.FAIL.put(id, false);
        SwitchScanner.RULE_SCANS.put(id, 0);
        FenceSource fences = FenceSource.reloadingBounds("fences", new SwitchScanner(id), "rules",
                com.cms.telemetry.criticalevents.geofence.FenceSource.DirectExecutor.INSTANCE);
        engine = new CriticalEventEngine(FixedRuleSource.ref(id), InMemoryEpisodeStore.factory(id),
                vehicleId -> null, null, fences, fleetTypes);
        h = new KeyedOneInputStreamOperatorTestHarness<>(new KeyedProcessOperator<>(engine),
                CriticalEventEngine.VEHICLE_ID, Types.STRING);
        h.open();
    }

    private void start(String id, List<AttributeValue> rules) throws Exception {
        start(id, rules, catalogRows(true, null));
    }

    /** One record at car time {@code carMs}, processed at {@code procMs}. */
    private void feed(long carMs, long procMs, double lat, double lng, Double ignition, Double speedMph)
            throws Exception {
        Records r = Records.sim(V, carMs).put("lat", lat).put("lng", lng);
        if (ignition != null) r.put("ignitionOn", ignition);
        if (speedMph != null) r.put("speed", speedMph);
        h.setStateTtlProcessingTime(procMs);
        h.setProcessingTime(procMs);
        h.processElement(r.json(), procMs);
    }

    private void loc(long carMs, double lat, double lng) throws Exception {
        feed(carMs, carMs + 500, lat, lng, null, null);
    }

    private static List<AttributeValue> enterExit() {
        return List.of(rule("enter", null, null), rule("exit", null, null));
    }

    // ── tests ────────────────────────────────────────────────────────────────

    @Test
    public void enterOpensThenExitClearsForOneFence() throws Exception {
        start("fence-enter-exit", enterExit());
        loc(T0, OUT_LAT, OUT_LNG);
        loc(T0 + 2_000, OUT_LAT, OUT_LNG);          // learns OUTSIDE, opens nothing
        assertTrue(store.episodes(V, ENTER).isEmpty());
        loc(T0 + 4_000, IN_LAT, IN_LNG);
        loc(T0 + 6_000, IN_LAT, IN_LNG);            // second inside reading: ENTERED
        List<InMemoryEpisodeStore.Stored> enters = store.episodes(V, ENTER);
        assertEquals(1, enters.size());
        assertEquals("EP#critical_event.geofence_enter@gf-n01#" + (T0 + 6_000), enters.get(0).opened.episodeKey);
        assertEquals(Episode.Status.OPEN, enters.get(0).status);
        assertTrue(enters.get(0).notified);
        assertEquals("EVT_GEOFENCE_ENTER", enters.get(0).opened.alertCode);
        assertEquals("gf-n01", enters.get(0).opened.attributes.get("geofenceId"));
        assertEquals("North Depot", enters.get(0).opened.attributes.get("fenceName"));

        loc(T0 + 8_000, OUT_LAT, OUT_LNG);
        loc(T0 + 10_000, OUT_LAT, OUT_LNG);         // EXITED
        assertEquals(Episode.Status.CLEARED, store.episodes(V, ENTER).get(0).status);
        assertEquals(Long.valueOf(T0 + 10_000), store.episodes(V, ENTER).get(0).closedAtCarMs);
        List<InMemoryEpisodeStore.Stored> exits = store.episodes(V, EXIT);
        assertEquals(1, exits.size());
        assertEquals(Episode.Status.OPEN, exits.get(0).status);
    }

    @Test
    public void fenceListNotLoadedEvaluatesNoFence() throws Exception {
        start("fence-not-loaded", enterExit());
        loc(T0, OUT_LAT, OUT_LNG);
        loc(T0 + 2_000, OUT_LAT, OUT_LNG);          // learns OUTSIDE on a loaded list
        SwitchScanner.FAIL.put("fence-not-loaded", true);
        // every reload fails from here; 11 min later the list is NOT_RECEIVED (stale limit 10 min)
        long t = T0 + 660_000;
        loc(t, IN_LAT, IN_LNG);
        loc(t + 2_000, IN_LAT, IN_LNG);
        loc(t + 4_000, IN_LAT, IN_LNG);
        assertTrue("no fence action on a list that is not LOADED", store.episodes(V, ENTER).isEmpty());
    }

    /**
     * Security review f68-2 c1 W1: the reload thread can publish between {@code current()} and the gate. The gate
     * must refuse the snapshot the record holds when that snapshot is EMPTY (first load failed) or older than the
     * stale limit, even while the source's newest publish is LOADED with all five bounds.
     */
    @Test
    public void fenceGateTakesFreshnessFromTheSnapshotItEvaluates() {
        String id = "fence-gate-snapshot";
        SwitchScanner.ROWS.put(id, List.of(fence(enterExit())));
        SwitchScanner.RULES.put(id, catalogRows(true, null));
        SwitchScanner.FAIL.put(id, false);
        SwitchScanner.RULE_SCANS.put(id, 0);
        FenceSource live = FenceSource.reloadingBounds("fences", new SwitchScanner(id), "rules",
                com.cms.telemetry.criticalevents.geofence.FenceSource.DirectExecutor.INSTANCE);
        CriticalEventEngine e = new CriticalEventEngine(null, null, vehicleId -> null, null, live, null);
        FenceSource.Snapshot first = live.current(T0);
        assertTrue(e.fencesEvaluable(T0, first));

        String failed = id + "-failed";
        SwitchScanner.FAIL.put(failed, true);
        FenceSource.Snapshot never = FenceSource.reloadingBounds("fences", new SwitchScanner(failed), "rules",
                com.cms.telemetry.criticalevents.geofence.FenceSource.DirectExecutor.INSTANCE).current(T0);
        assertEquals(-1L, never.loadedAtMs);
        assertFalse("EMPTY under a LOADED gate", e.fencesEvaluable(T0, never));

        long later = T0 + FenceSource.STALE_LIMIT_MS;
        FenceSource.Snapshot newer = live.current(later);          // idle gap: a new good publish
        assertEquals(FenceSource.Status.LOADED, live.status(later));
        assertFalse("a snapshot at the stale limit under a newer LOADED publish", e.fencesEvaluable(later, first));
        assertTrue(e.fencesEvaluable(later - 1, first));
        assertTrue(e.fencesEvaluable(later, newer));
    }

    /**
     * Security review f68-2 c2 W1: a snapshot parsed under bounds missing a rule type stays refused when a
     * full-bounds reload publishes between {@code current()} and the gate.
     */
    @Test
    public void fenceGateTakesBoundsFromTheSnapshotItEvaluates() {
        String id = "fence-gate-bounds";
        SwitchScanner.ROWS.put(id, List.of(fence(enterExit())));
        SwitchScanner.RULES.put(id, catalogRows(false, null));          // four rule types
        SwitchScanner.FAIL.put(id, false);
        SwitchScanner.RULE_SCANS.put(id, 0);
        FenceSource live = FenceSource.reloadingBounds("fences", new SwitchScanner(id), "rules",
                com.cms.telemetry.criticalevents.geofence.FenceSource.DirectExecutor.INSTANCE);
        CriticalEventEngine e = new CriticalEventEngine(null, null, vehicleId -> null, null, live, null);
        FenceSource.Snapshot partial = live.current(T0);
        assertFalse(partial.parsedWithAllRuleTypes);
        assertFalse(e.fencesEvaluable(T0, partial));

        SwitchScanner.RULES.put(id, catalogRows(true, null));           // repaired: five types
        long t = T0 + FenceSource.REFRESH_INTERVAL_MS;
        FenceSource.Snapshot full = live.current(t);                    // the reload publishes (direct executor)
        assertTrue(live.bounds().holdsAllRuleTypes());
        assertEquals(FenceSource.Status.LOADED, live.status(t));
        assertFalse("partial-bounds snapshot under a newer full-bounds publish", e.fencesEvaluable(t, partial));
        assertTrue(e.fencesEvaluable(t, full));
    }

    @Test
    public void boundsWithoutAllFiveRuleTypesEvaluateNoFence() throws Exception {
        start("fence-four-types", enterExit(), catalogRows(false, null));
        loc(T0, OUT_LAT, OUT_LNG);
        loc(T0 + 2_000, OUT_LAT, OUT_LNG);
        loc(T0 + 4_000, IN_LAT, IN_LNG);
        loc(T0 + 6_000, IN_LAT, IN_LNG);
        assertTrue(store.episodes(V, ENTER).isEmpty());
    }

    @Test
    public void futureDatedReadingDoesNotFreezeFenceEnter() throws Exception {
        // security review g3 cycle 1 W1, probe 1
        start("fence-future", enterExit());
        loc(T0, OUT_LAT, OUT_LNG);
        loc(T0 + 2_000, OUT_LAT, OUT_LNG);          // learns OUTSIDE
        feed(T0 + YEAR_MS, T0 + 3_000, OUT_LAT, OUT_LNG, null, null);   // dated one year ahead
        assertEquals(1, engine.fenceFutureSkipped());
        loc(T0 + 4_000, IN_LAT, IN_LNG);
        loc(T0 + 6_000, IN_LAT, IN_LNG);
        loc(T0 + 8_000, IN_LAT, IN_LNG);
        assertEquals("geofence_enter still opens after a +1 year reading", 1, store.episodes(V, ENTER).size());
        assertEquals(Episode.Status.OPEN, store.episodes(V, ENTER).get(0).status);
    }

    @Test
    public void futureDatedReadingDoesNotBlindVehicleMoved() throws Exception {
        // security review g3 cycle 1 W1, probe 2: ignition-off anchor, one +1 year 20 mph reading, then a tow
        start("moved-future", enterExit());
        feed(T0, T0 + 500, OUT_LAT, OUT_LNG, 1.0, 0.0);              // ignition on: anchor location
        feed(T0 + 2_000, T0 + 2_500, OUT_LAT, OUT_LNG, 0.0, 0.0);    // ignition off: anchor set
        feed(T0 + YEAR_MS, T0 + 3_000, OUT_LAT, OUT_LNG, 0.0, 20.0); // dated one year ahead
        assertEquals(1, engine.fenceFutureSkipped());
        for (int i = 1; i <= 8; i++) {                               // towed: 12 mph, every 15 s, 120 s
            long t = T0 + 2_000 + i * 15_000L;
            feed(t, t + 500, OUT_LAT + i * 0.001, OUT_LNG, 0.0, 12.0);
        }
        List<InMemoryEpisodeStore.Stored> moved = store.episodes(V, MOVED);
        assertEquals("vehicle_moved still opens after a +1 year reading", 1, moved.size());
        assertEquals(Episode.Status.OPEN, moved.get(0).status);
        assertEquals("EVT_VEHICLE_MOVED", moved.get(0).opened.alertCode);
        assertEquals("moving_ignition_off", moved.get(0).opened.form);
    }

    @Test
    public void speedingEpisodeCarriesLimitKphAndSpeedUnit() throws Exception {
        start("fence-speed", List.of(rule("enter", null, null), rule("speed", "limit_kph", "50")));
        loc(T0, OUT_LAT, OUT_LNG);
        loc(T0 + 2_000, OUT_LAT, OUT_LNG);
        for (int i = 0; i <= 10; i++) {                              // inside at 40 mph (64.4 km/h > 50) for 20 s
            long t = T0 + 4_000 + i * 2_000L;
            feed(t, t + 500, IN_LAT, IN_LNG, 1.0, 40.0);
        }
        List<InMemoryEpisodeStore.Stored> speeding = store.episodes(V, SPEED);
        assertEquals(1, speeding.size());
        Map<String, Object> a = speeding.get(0).opened.attributes;
        assertEquals(50.0, (Double) a.get("limitKph"), 0.0);
        assertEquals("mph", a.get("speedUnit"));
        assertEquals("EVT_GEOFENCE_SPEEDING", speeding.get(0).opened.alertCode);
        // T4.1b: D8 catalog values for the speed row
        assertEquals("geofence", a.get("family"));
        assertEquals("notice", a.get("delivery"));
        assertEquals("driver", a.get("addressee"));
        assertEquals("high", a.get("severity"));
    }

    // ── T4.1b ────────────────────────────────────────────────────────────────

    private void crossIn(long t0) throws Exception {
        loc(t0, OUT_LAT, OUT_LNG);
        loc(t0 + 2_000, OUT_LAT, OUT_LNG);
        loc(t0 + 4_000, IN_LAT, IN_LNG);
        loc(t0 + 6_000, IN_LAT, IN_LNG);
    }

    private List<EpisodeStore.CoverageItem> coverage(String subject) {
        List<EpisodeStore.CoverageItem> out = new ArrayList<>();
        for (EpisodeStore.CoverageItem c : store.coverageWrites()) if (subject.equals(c.eventId)) out.add(c);
        return out;
    }

    private static EpisodeStore.CoverageItem.FormCoverage only(EpisodeStore.CoverageItem c) {
        assertEquals(1, c.forms.size());
        return c.forms.values().iterator().next();
    }

    @Test
    public void enterEpisodeCarriesFamilyDeliveryAddresseeSeverityAndFence() throws Exception {
        start("b-attrs", enterExit());
        crossIn(T0);
        Map<String, Object> a = store.episodes(V, ENTER).get(0).opened.attributes;
        assertEquals("geofence", a.get("family"));
        assertEquals("record", a.get("delivery"));
        assertEquals("fleet", a.get("addressee"));
        assertEquals("info", a.get("severity"));
        assertEquals(1L, ((Number) a.get("fenceVersion")).longValue());
        assertEquals("North Depot", a.get("fenceName"));
        assertEquals("gf-n01", a.get("geofenceId"));
    }

    /** Raw fleetType per test id (the operator may be serialized); "!" = the read throws. */
    static final Map<String, String> FLEET_TYPES = new ConcurrentHashMap<>();

    static final class RegistryFleetTypes implements FleetTypeLookup.Getter {
        final String id;
        RegistryFleetTypes(String id) { this.id = id; }
        @Override
        public String fleetTypeOf(String vehicleId) {
            String v = FLEET_TYPES.get(id);
            if ("!".equals(v)) throw new RuntimeException("GetItem failed");
            return v;
        }
    }

    /** A vehicle_moved episode for V1 with the car's fleetType {@code raw} (null = absent, "!" = read error). */
    private Map<String, Object> movedAttributes(String id, String raw, boolean withLookup) throws Exception {
        if (raw != null) FLEET_TYPES.put(id, raw); else FLEET_TYPES.remove(id);
        FleetTypeLookup lookup = withLookup
                ? new FleetTypeLookup("vehicles", "us-west-2", new RegistryFleetTypes(id), null) : null;
        startFences(id, List.of(fence(enterExit())), catalogRows(true, null), lookup);
        feed(T0, T0 + 500, OUT_LAT, OUT_LNG, 1.0, 0.0);
        feed(T0 + 2_000, T0 + 2_500, OUT_LAT, OUT_LNG, 0.0, 0.0);
        for (int i = 1; i <= 8; i++) {
            long t = T0 + 2_000 + i * 15_000L;
            feed(t, t + 500, OUT_LAT + i * 0.001, OUT_LNG, 0.0, 12.0);
        }
        return store.episodes(V, MOVED).get(0).opened.attributes;
    }

    @Test
    public void vehicleMovedCarriesCatalogValues() throws Exception {
        Map<String, Object> a = movedAttributes("b-moved-attrs", "oem-owner", true);
        assertEquals("geofence", a.get("family"));
        assertEquals("notice", a.get("delivery"));
        assertEquals("high", a.get("severity"));
    }

    @Test
    public void vehicleMovedOemOwnerCarIsAddressedToOwner() throws Exception {
        Map<String, Object> a = movedAttributes("c-moved-owner", "oem-owner", true);
        assertEquals("owner", a.get("addressee"));
        assertEquals(0, engine.geofenceAddresseeUnresolved());
    }

    @Test
    public void vehicleMovedRentalCarIsAddressedToFleet() throws Exception {
        Map<String, Object> a = movedAttributes("c-moved-rental", "rental", true);
        assertEquals("fleet", a.get("addressee"));
        assertEquals(0, engine.geofenceAddresseeUnresolved());
    }

    @Test
    public void vehicleMovedCommercialCarIsAddressedToFleet() throws Exception {
        Map<String, Object> a = movedAttributes("c-moved-commercial", "commercial", true);
        assertEquals("fleet", a.get("addressee"));
        assertEquals(0, engine.geofenceAddresseeUnresolved());
    }

    @Test
    public void vehicleMovedMissingFleetTypeIsFleetAndCounted() throws Exception {
        Map<String, Object> a = movedAttributes("c-moved-missing", null, true);
        assertEquals("fleet", a.get("addressee"));
        assertEquals(1, engine.geofenceAddresseeUnresolved());
    }

    @Test
    public void vehicleMovedLookupErrorIsFleetAndCounted() throws Exception {
        Map<String, Object> a = movedAttributes("c-moved-error", "!", true);
        assertEquals("fleet", a.get("addressee"));
        assertEquals(1, engine.geofenceAddresseeUnresolved());
    }

    @Test
    public void vehicleMovedWithoutLookupIsFleetAndCounted() throws Exception {
        Map<String, Object> a = movedAttributes("c-moved-nolookup", "oem-owner", false);
        assertEquals("fleet", a.get("addressee"));
        assertEquals(1, engine.geofenceAddresseeUnresolved());
    }

    @Test
    public void noEpisodeEverCarriesOwnerOrFleet() throws Exception {
        for (String raw : new String[]{"oem-owner", "rental", null, "!"}) {
            String id = "c-moved-raw-" + raw;
            Map<String, Object> a = movedAttributes(id, raw, true);
            assertNotEquals("owner_or_fleet", a.get("addressee"));
            h.close();
            h = null;
        }
    }

    @Test
    public void disabledEnterRowOpensNoEnterButExitStillOpens() throws Exception {
        // call 52: per-type kill switch; bounds still load from the disabled row (enter stays a known rule type)
        start("b-disabled-enter", enterExit(), catalogRows(true, "critical_event.geofence_enter"));
        crossIn(T0);
        assertTrue("disabled enter row opens no enter episode", store.episodes(V, ENTER).isEmpty());
        loc(T0 + 8_000, OUT_LAT, OUT_LNG);
        loc(T0 + 10_000, OUT_LAT, OUT_LNG);
        assertEquals("exit still opens", 1, store.episodes(V, EXIT).size());
    }

    /** The six rows with the enter row's {@code enabled} replaced by {@code enabled} (null = attribute absent). */
    private static List<Map<String, AttributeValue>> rowsWithEnterEnabled(AttributeValue enabled) {
        List<Map<String, AttributeValue>> rows = catalogRows(true, null);
        for (Map<String, AttributeValue> r : rows) {
            if (!"critical_event.geofence_enter".equals(r.get("event_id").s())) continue;
            if (enabled == null) r.remove("enabled");
            else r.put("enabled", enabled);
        }
        return rows;
    }

    @Test
    public void enterRowWithoutEnabledOpensNoEnterButExitStillOpens() throws Exception {
        // security review g4 S1: a row with no `enabled` attribute is disabled (fail closed)
        start("b-enabled-absent", enterExit(), rowsWithEnterEnabled(null));
        crossIn(T0);
        assertTrue("enabled absent opens no enter episode", store.episodes(V, ENTER).isEmpty());
        loc(T0 + 8_000, OUT_LAT, OUT_LNG);
        loc(T0 + 10_000, OUT_LAT, OUT_LNG);
        assertEquals("exit still opens", 1, store.episodes(V, EXIT).size());
    }

    @Test
    public void enterRowWithStringEnabledOpensNoEnterButExitStillOpens() throws Exception {
        // security review g4 S1: only a BOOL true enables a row; the string "true" does not
        start("b-enabled-string", enterExit(), rowsWithEnterEnabled(s("true")));
        crossIn(T0);
        assertTrue("enabled \"true\" (a string) opens no enter episode", store.episodes(V, ENTER).isEmpty());
        loc(T0 + 8_000, OUT_LAT, OUT_LNG);
        loc(T0 + 10_000, OUT_LAT, OUT_LNG);
        assertEquals("exit still opens", 1, store.episodes(V, EXIT).size());
    }

    @Test
    public void disabledVehicleMovedRowOpensNoMovedEpisode() throws Exception {
        start("b-disabled-moved", enterExit(), catalogRows(true, "critical_event.vehicle_moved"));
        feed(T0, T0 + 500, OUT_LAT, OUT_LNG, 1.0, 0.0);
        feed(T0 + 2_000, T0 + 2_500, OUT_LAT, OUT_LNG, 0.0, 0.0);
        for (int i = 1; i <= 8; i++) {
            long t = T0 + 2_000 + i * 15_000L;
            feed(t, t + 500, OUT_LAT + i * 0.001, OUT_LNG, 0.0, 12.0);
        }
        assertTrue(store.episodes(V, MOVED).isEmpty());
    }

    @Test
    public void catalogRowsSeededAfterStartTakeEffectWithinOneScan() throws Exception {
        start("b-late-seed", enterExit(), List.of());
        crossIn(T0);
        assertTrue("no rows: fences not evaluated", store.episodes(V, ENTER).isEmpty());
        SwitchScanner.RULES.put("b-late-seed", catalogRows(true, null));
        long t = T0 + 61_000;                         // one FenceSource scan later
        crossIn(t);
        assertEquals(1, store.episodes(V, ENTER).size());
        assertTrue(SwitchScanner.RULE_SCANS.get("b-late-seed") >= 2);
    }

    @Test
    public void fenceListNotLoadedWritesNotReceivedCoverageAndCountsStale() throws Exception {
        start("b-not-received", enterExit());
        loc(T0, OUT_LAT, OUT_LNG);
        SwitchScanner.FAIL.put("b-not-received", true);
        long t = T0 + 660_000;
        loc(t, OUT_LAT, OUT_LNG);
        loc(t + 2_000, OUT_LAT, OUT_LNG);
        assertTrue(engine.fenceSourceStale() >= 1);
        for (String id : new String[]{"critical_event.geofence_enter", "critical_event.geofence_exit",
                "critical_event.geofence_dwell", "critical_event.geofence_speed",
                "critical_event.geofence_missed_arrival"}) {
            List<EpisodeStore.CoverageItem> c = coverage(id);
            assertEquals(id + " written once", 1, c.size());
            assertEquals(EpisodeStore.CoverageItem.FormState.NOT_RECEIVED, only(c.get(0)).state);
            assertEquals("fence list not loaded", only(c.get(0)).reason);
        }
        SwitchScanner.FAIL.put("b-not-received", false);
        loc(t + 62_000, OUT_LAT, OUT_LNG);            // reload succeeds: back to RUNNABLE, written once
        List<EpisodeStore.CoverageItem> c = coverage("critical_event.geofence_enter");
        assertEquals(2, c.size());
        assertEquals(EpisodeStore.CoverageItem.FormState.RUNNABLE, only(c.get(1)).state);
    }

    @Test
    public void fiftyFirstFenceIsNotApplicableAndCountedOnce() throws Exception {
        List<Map<String, AttributeValue>> fences = new ArrayList<>();
        for (int i = 0; i < 51; i++) {
            fences.add(fence(String.format("gf-x%02d", i), String.format("2026-11-01T00:%02d:00+00:00", i),
                    List.of(rule("enter", null, null))));
        }
        startFences("b-excess", fences, catalogRows(true, null));
        loc(T0, OUT_LAT, OUT_LNG);
        loc(T0 + 2_000, OUT_LAT, OUT_LNG);
        loc(T0 + 4_000, OUT_LAT, OUT_LNG);
        List<EpisodeStore.CoverageItem> c = coverage("critical_event.geofence_enter@gf-x50");
        assertEquals(1, c.size());
        assertEquals(EpisodeStore.CoverageItem.FormState.NOT_APPLICABLE, only(c.get(0)).state);
        assertEquals("more than 50 fences", only(c.get(0)).reason);
        assertTrue(coverage("critical_event.geofence_enter@gf-x49").isEmpty());
        assertEquals(1, engine.geofenceExcessFences());
    }

    @Test
    public void refusedRuleIsNotApplicableWithReasonAndCounted() throws Exception {
        start("b-refused", List.of(rule("enter", null, null), rule("dwell", "minutes", "2")));
        loc(T0, OUT_LAT, OUT_LNG);
        loc(T0 + 2_000, OUT_LAT, OUT_LNG);
        assertEquals(1, engine.geofenceRulesRefused());
        List<EpisodeStore.CoverageItem> c = coverage("critical_event.geofence_dwell@gf-n01");
        assertEquals(1, c.size());
        assertEquals(EpisodeStore.CoverageItem.FormState.NOT_APPLICABLE, only(c.get(0)).state);
        assertTrue(only(c.get(0)).reason.contains("minutes out of bounds"));
    }

    @Test
    public void unsupportedSpeedUnitIsNotApplicableCoverage() throws Exception {
        speedUnit = "m/s";
        start("b-speed-unit", List.of(rule("enter", null, null), rule("speed", "limit_kph", "50")));
        loc(T0, OUT_LAT, OUT_LNG);
        loc(T0 + 2_000, OUT_LAT, OUT_LNG);
        for (int i = 0; i <= 3; i++) {
            long t = T0 + 4_000 + i * 2_000L;
            feed(t, t + 500, IN_LAT, IN_LNG, 1.0, 20.0);
        }
        List<EpisodeStore.CoverageItem> c = coverage("critical_event.geofence_speed@gf-n01");
        assertEquals("written once, on change", 1, c.size());
        assertEquals(EpisodeStore.CoverageItem.FormState.NOT_APPLICABLE, only(c.get(0)).state);
        assertTrue(only(c.get(0)).reason.contains("m/s"));
        assertTrue(store.episodes(V, SPEED).isEmpty());
    }

    @Test
    public void sideLearnedWithoutMarkerCountsColdStartUnknown() throws Exception {
        start("b-cold", enterExit());
        loc(T0, OUT_LAT, OUT_LNG);
        loc(T0 + 2_000, OUT_LAT, OUT_LNG);            // side learned OUTSIDE, no episode
        loc(T0 + 4_000, OUT_LAT, OUT_LNG);
        assertEquals(1, engine.geofenceColdStartUnknown());
        assertTrue(store.episodes(V, ENTER).isEmpty());
    }

    // ── issue 2026-12-16-geofence-episode-empty-evidence: evidence + inputsHash ──

    private static final String DWELL = "critical_event.geofence_dwell@gf-n01";
    private static final String EMPTY_HASH = DynamoEpisodeStore.inputsHash(List.of());

    private static String hashOf(InMemoryEpisodeStore.Stored s) {
        return DynamoEpisodeStore.inputsHash(s.opened.evidence, s.opened.evidenceFacts);
    }

    private static Map<String, Object> fact(InMemoryEpisodeStore.Stored s, String kind) {
        for (Map<String, Object> f : s.opened.evidenceFacts) if (kind.equals(f.get("kind"))) return f;
        fail("no evidence entry of kind " + kind + " in " + s.opened.evidenceFacts);
        return null;
    }

    /** No coordinate-named key, and no number equal to a test coordinate under any key name (S18). */
    private static void assertNoCoordinateKey(Object v) {
        if (v instanceof Number) {
            double d = ((Number) v).doubleValue();
            for (double c : new double[]{IN_LAT, IN_LNG, OUT_LAT, OUT_LNG}) assertNotEquals(c, d, 1e-3);
        }
        if (v instanceof Map) {
            for (Map.Entry<?, ?> e : ((Map<?, ?>) v).entrySet()) {
                assertFalse("coordinate key " + e.getKey(), DynamoEpisodeStore.isCoordinateKey(String.valueOf(e.getKey())));
                assertNoCoordinateKey(e.getValue());
            }
        } else if (v instanceof List) {
            for (Object x : (List<?>) v) assertNoCoordinateKey(x);
        }
    }

    private void crossOut(long t0) throws Exception {
        loc(t0, OUT_LAT, OUT_LNG);
        loc(t0 + 2_000, OUT_LAT, OUT_LNG);
    }

    @Test
    public void enterEpisodeEvidenceNamesFenceRuleAndCompletingReading() throws Exception {
        start("ev-enter", enterExit());
        crossIn(T0);
        InMemoryEpisodeStore.Stored ep = store.episodes(V, ENTER).get(0);
        assertEquals(3, ep.opened.evidenceFacts.size());
        Map<String, Object> f = fact(ep, "geofence.fence");
        assertEquals("gf-n01", f.get("geofenceId"));
        assertEquals(1L, ((Number) f.get("fenceVersion")).longValue());
        Map<String, Object> r = fact(ep, "geofence.rule");
        assertEquals("enter", r.get("ruleType"));
        assertEquals(Map.of(), r.get("params"));
        assertFalse(r.containsKey("activeHours"));
        Map<String, Object> rd = fact(ep, "geofence.reading");
        assertEquals(T0 + 6_000, ((Number) rd.get("carTimeMs")).longValue());
        assertFalse("S18: the fence side stays in keyed state", rd.containsKey("side"));
        assertEquals(2, ((Number) rd.get("readingsRequired")).intValue());
        assertNoCoordinateKey(ep.opened.evidenceFacts);
        assertNotEquals(EMPTY_HASH, hashOf(ep));
    }

    @Test
    public void exitEpisodeEvidenceNamesExitRule() throws Exception {
        start("ev-exit", enterExit());
        crossIn(T0);
        crossOut(T0 + 8_000);
        InMemoryEpisodeStore.Stored ep = store.episodes(V, EXIT).get(0);
        assertEquals("exit", fact(ep, "geofence.rule").get("ruleType"));
        assertFalse(fact(ep, "geofence.reading").containsKey("side"));
        assertEquals(T0 + 10_000, ((Number) fact(ep, "geofence.reading").get("carTimeMs")).longValue());
    }

    @Test
    public void twoDistinctCrossingsOfOneFenceHashDifferently() throws Exception {
        start("ev-two-crossings", enterExit());
        crossIn(T0);                 // enter at T0+6 s
        crossOut(T0 + 8_000);        // exit clears it
        crossIn(T0 + 20_000);        // enter again at T0+26 s
        List<InMemoryEpisodeStore.Stored> enters = store.episodes(V, ENTER);
        assertEquals(2, enters.size());
        assertNotEquals(hashOf(enters.get(0)), hashOf(enters.get(1)));
        assertNotEquals(EMPTY_HASH, hashOf(enters.get(0)));
        assertNotEquals(EMPTY_HASH, hashOf(enters.get(1)));
    }

    @Test
    public void oneReadingCrossingTwoFencesHashesDifferently() throws Exception {
        startFences("ev-two-fences", List.of(fence(enterExit()),
                fence("gf-n02", "2026-12-01T00:00:00+00:00", enterExit())), catalogRows(true, null));
        crossIn(T0);
        InMemoryEpisodeStore.Stored a = store.episodes(V, ENTER).get(0);
        InMemoryEpisodeStore.Stored b = store.episodes(V, "critical_event.geofence_enter@gf-n02").get(0);
        assertEquals(a.opened.openedAtCarMs, b.opened.openedAtCarMs);
        assertNotEquals(hashOf(a), hashOf(b));
    }

    @Test
    public void replayOfTheSameCrossingHashesTheSame() throws Exception {
        start("ev-replay-1", enterExit());
        crossIn(T0);
        String first = hashOf(store.episodes(V, ENTER).get(0));
        h.close();
        h = null;
        // a fresh engine (cold start), the same readings processed at other processing times
        start("ev-replay-2", enterExit());
        loc(T0, OUT_LAT, OUT_LNG);
        feed(T0 + 2_000, T0 + 9_000, OUT_LAT, OUT_LNG, null, null);
        feed(T0 + 4_000, T0 + 9_500, IN_LAT, IN_LNG, null, null);
        feed(T0 + 6_000, T0 + 9_900, IN_LAT, IN_LNG, null, null);
        assertEquals(first, hashOf(store.episodes(V, ENTER).get(0)));
    }

    @Test
    public void dwellEvidenceCarriesMinutesAndStayStart() throws Exception {
        start("ev-dwell", List.of(rule("enter", null, null), rule("dwell", "minutes", "5")));
        crossIn(T0);                                     // inside since T0+6 s
        for (int i = 1; i <= 21; i++) loc(T0 + 6_000 + i * 15_000L, IN_LAT, IN_LNG);   // to T0+321 s
        List<InMemoryEpisodeStore.Stored> dwell = store.episodes(V, DWELL);
        assertEquals(1, dwell.size());
        assertEquals(Map.of("minutes", 5.0), fact(dwell.get(0), "geofence.rule").get("params"));
        Map<String, Object> rd = fact(dwell.get(0), "geofence.reading");
        assertEquals(T0 + 6_000, ((Number) rd.get("insideSinceCarMs")).longValue());
        assertEquals(dwell.get(0).opened.openedAtCarMs, ((Number) rd.get("carTimeMs")).longValue());
    }

    @Test
    public void speedEvidenceCarriesLimitPeakAndHold() throws Exception {
        start("ev-speed", List.of(rule("enter", null, null), rule("speed", "limit_kph", "50")));
        loc(T0, OUT_LAT, OUT_LNG);
        loc(T0 + 2_000, OUT_LAT, OUT_LNG);
        for (int i = 0; i <= 10; i++) {
            long t = T0 + 4_000 + i * 2_000L;
            feed(t, t + 500, IN_LAT, IN_LNG, 1.0, i == 7 ? 45.0 : 40.0);
        }
        InMemoryEpisodeStore.Stored ep = store.episodes(V, SPEED).get(0);
        assertEquals(Map.of("limit_kph", 50.0), fact(ep, "geofence.rule").get("params"));
        Map<String, Object> rd = fact(ep, "geofence.reading");
        assertEquals(10_000L, ((Number) rd.get("holdMs")).longValue());
        assertEquals(ep.opened.attributes.get("peakSpeedKph"), rd.get("peakSpeedKph"));
        assertNotNull(rd.get("peakSpeedKph"));
    }

    @Test
    public void vehicleMovedEvidenceCarriesRuleAndReading() throws Exception {
        movedAttributes("ev-moved", "oem-owner", true);
        InMemoryEpisodeStore.Stored ep = store.episodes(V, MOVED).get(0);
        Map<String, Object> r = fact(ep, "vehicle_moved.rule");
        assertEquals("moving_ignition_off", r.get("form"));
        assertEquals(60_000L, ((Number) r.get("holdMs")).longValue());
        assertEquals(5.0, ((Number) r.get("speedThresholdMph")).doubleValue(), 0.0);
        assertEquals(200.0, ((Number) r.get("distanceThresholdM")).doubleValue(), 0.0);
        Map<String, Object> rd = fact(ep, "vehicle_moved.reading");
        assertEquals(ep.opened.openedAtCarMs, ((Number) rd.get("carTimeMs")).longValue());
        assertEquals(Boolean.FALSE, rd.get("ignitionOn"));
        assertEquals(12.0, ((Number) rd.get("peakSpeedMph")).doubleValue(), 0.0);
        assertNoCoordinateKey(ep.opened.evidenceFacts);
        assertNotEquals(EMPTY_HASH, hashOf(ep));
    }
}
