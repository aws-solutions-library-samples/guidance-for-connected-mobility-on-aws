// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.cms.telemetry.criticalevents.geofence.FenceSource;
import org.apache.flink.api.common.ExecutionConfig;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.api.java.ClosureCleaner;
import org.apache.flink.streaming.api.operators.KeyedProcessOperator;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;
import org.apache.flink.util.InstantiationUtil;
import org.junit.After;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

import static org.junit.Assert.*;

/**
 * Geofencing review g4 engine: C1 (cold-start rehydration of open fence and vehicle_moved markers into
 * {@code fence-state} / {@code parked-anchor}, spec D4 / D7), W3 (stale completing readings open fence and
 * vehicle_moved episodes un-notified) and S3 (the job's production wiring passes Flink's serializer). Each operator
 * here starts with empty keyed state (no snapshot), as a {@code SKIP_RESTORE_FROM_SNAPSHOT} start does. Literals only.
 */
public class CriticalEventEngineG4RehydrateTest {

    private static final long T0 = 1_766_000_000_000L;
    private static final long DAY_MS = 86_400_000L;
    private static final String V = "V1";
    private static final double IN_LAT = 47.6062, IN_LNG = -122.3321;
    private static final double OUT_LAT = 47.6242, OUT_LNG = -122.3321;
    private static final String ENTER_ID = "critical_event.geofence_enter";
    private static final String EXIT_ID = "critical_event.geofence_exit";
    private static final String ENTER = "critical_event.geofence_enter@gf-n01";
    private static final String EXIT = "critical_event.geofence_exit@gf-n01";
    private static final String MOVED = "critical_event.vehicle_moved";

    /**
     * Delegates to the registered {@link InMemoryEpisodeStore} and, like {@code DynamoEpisodeStore.openMarkers},
     * returns each OPEN marker with its episode's attributes read back (empty for an old-style episode).
     */
    static final class AttributeStore implements EpisodeStore {
        private final InMemoryEpisodeStore d;
        AttributeStore(InMemoryEpisodeStore d) { this.d = d; }

        static EpisodeStore.Factory factory(String id) {
            EpisodeStore.Factory inner = InMemoryEpisodeStore.factory(id);
            return () -> new AttributeStore((InMemoryEpisodeStore) inner.create());
        }

        @Override public OpenResult open(Episode e, long nowMs) throws EpisodeStoreException { return d.open(e, nowMs); }
        @Override public boolean promote(String v, String ev, String k, long t) throws EpisodeStoreException {
            return d.promote(v, ev, k, t);
        }
        @Override public boolean close(String v, String ev, String k, Episode.Status s, long c, long t)
                throws EpisodeStoreException {
            return d.close(v, ev, k, s, c, t);
        }
        @Override public void putCoverage(CoverageItem item) throws EpisodeStoreException { d.putCoverage(item); }
        @Override public void putUnconfirmedCarTrigger(UnconfirmedCarTrigger item) throws EpisodeStoreException {
            d.putUnconfirmedCarTrigger(item);
        }
        @Override
        public List<Marker> openMarkers(String vehicleId) throws EpisodeStoreException {
            List<Marker> out = new ArrayList<>();
            for (Marker m : d.openMarkers(vehicleId)) {
                Map<String, Object> attrs = null;
                for (InMemoryEpisodeStore.Stored s : d.episodes(vehicleId, m.eventId)) {
                    if (s.opened.episodeKey.equals(m.episodeKey)) attrs = s.opened.attributes;
                }
                out.add(new Marker(m.vehicleId, m.eventId, m.episodeKey, m.status, m.notified, m.expiresAtMs, m.form,
                        m.openedAtCarMs, m.ruleVersion, attrs));
            }
            return out;
        }
    }

    private KeyedOneInputStreamOperatorTestHarness<String, String, String> h;
    private CriticalEventEngine engine;
    private InMemoryEpisodeStore store;

    @After
    public void close() throws Exception {
        if (h != null) h.close();
    }

    // ── fixtures ─────────────────────────────────────────────────────────────

    private static AttributeValue s(String v) { return AttributeValue.builder().s(v).build(); }
    private static AttributeValue n(String v) { return AttributeValue.builder().n(v).build(); }

    private static AttributeValue rule(String type) {
        return AttributeValue.builder().m(Map.of("type", s(type))).build();
    }

    /** Schema-2 vehicle-scoped 1 km circle around (47.6062, -122.3321) for V1, version 1, enter + exit rules. */
    private static Map<String, AttributeValue> fence() {
        Map<String, AttributeValue> item = new LinkedHashMap<>();
        item.put("geofenceId", s("gf-n01"));
        item.put("schemaVersion", n("2"));
        item.put("scope", s("vehicle"));
        item.put("vehicleId", s(V));
        item.put("name", s("North Depot"));
        item.put("shape", s("circle"));
        item.put("centerLat", n("47.6062"));
        item.put("centerLng", n("-122.3321"));
        item.put("radiusKm", n("1.0"));
        item.put("rules", AttributeValue.builder().l(List.of(rule("enter"), rule("exit"))).build());
        item.put("active", AttributeValue.builder().bool(true).build());
        item.put("createdAt", s("2026-12-01T00:00:00+00:00"));
        item.put("version", n("1"));
        return item;
    }

    private static SignalCatalog catalog() {
        List<SignalCatalog.Entry> e = new ArrayList<>();
        e.add(new SignalCatalog.Entry(60, "ignitionOn", List.of(), "bool", null, "Vehicle.CMS.Powertrain.IgnitionOn"));
        e.add(new SignalCatalog.Entry(66, "speed", List.of(), "mph", null, "Vehicle.Speed"));
        return SignalCatalog.of(e);
    }

    /** Registers the store under {@code id} (seed it before {@link #open}). */
    private void register(String id) {
        store = InMemoryEpisodeStore.register(id);
        FixedRuleSource.set(id, catalog(), List.of());
        CriticalEventEngineFenceTest.SwitchScanner.ROWS.put(id, List.of(fence()));
        CriticalEventEngineFenceTest.SwitchScanner.RULES.put(id, CriticalEventEngineFenceTest.catalogRows(true, null));
        CriticalEventEngineFenceTest.SwitchScanner.FAIL.put(id, false);
        CriticalEventEngineFenceTest.SwitchScanner.RULE_SCANS.put(id, 0);
    }

    /** A new operator with empty keyed state (no snapshot) over the store registered under {@code id}. */
    private void open(String id) throws Exception {
        FenceSource fences = FenceSource.reloadingBounds("fences",
                new CriticalEventEngineFenceTest.SwitchScanner(id), "rules",
                com.cms.telemetry.criticalevents.geofence.FenceSource.DirectExecutor.INSTANCE);
        engine = new CriticalEventEngine(FixedRuleSource.ref(id), AttributeStore.factory(id),
                vehicleId -> null, null, fences, null);
        h = new KeyedOneInputStreamOperatorTestHarness<>(new KeyedProcessOperator<>(engine),
                CriticalEventEngine.VEHICLE_ID, Types.STRING);
        h.open();
    }

    /** An OPEN episode + marker written before the restart; {@code eventId}/{@code geofenceId} only when newStyle. */
    private void seedFenceEpisode(String eventId, String form, long openedAtCarMs, boolean newStyle) {
        Map<String, Object> attrs = null;
        if (newStyle) {
            attrs = new LinkedHashMap<>();
            attrs.put("family", "geofence");
            attrs.put("eventId", eventId);
            attrs.put("geofenceId", "gf-n01");
            attrs.put("fenceVersion", 1L);
        }
        String subject = eventId + "@gf-n01";
        store.seedOpen(new Episode(V, subject, "EP#" + subject + "#" + openedAtCarMs, "EVT_X", 1,
                CriticalEventEngine.ENGINE_VERSION, form, null, true, openedAtCarMs, openedAtCarMs, openedAtCarMs,
                T0 + DAY_MS, openedAtCarMs, null, List.of(), List.of(), false, 0, Episode.TRIGGER_CLOUD, null, null,
                attrs));
    }

    private void seedMovedEpisode(long openedAtCarMs) {
        store.seedOpen(new Episode(V, MOVED, "EP#" + MOVED + "#" + openedAtCarMs, "EVT_VEHICLE_MOVED", 1,
                CriticalEventEngine.ENGINE_VERSION, "moving_ignition_off", null, true, openedAtCarMs, openedAtCarMs,
                openedAtCarMs, T0 + DAY_MS, openedAtCarMs, null, List.of(), List.of(), false, 0,
                Episode.TRIGGER_CLOUD, null, null, Map.of("family", "geofence")));
    }

    /** One record at car time {@code carMs}, processed at {@code procMs}; null ignition/speed = not in the record. */
    private void feed(long carMs, long procMs, double lat, double lng, Double ignition, Double speedMph)
            throws Exception {
        Records r = Records.sim(V, carMs).put("lat", lat).put("lng", lng);
        if (ignition != null) r.put("ignitionOn", ignition);
        if (speedMph != null) r.put("speed", speedMph);
        h.setStateTtlProcessingTime(procMs);
        h.setProcessingTime(procMs);
        h.processElement(r.json(), procMs);
    }

    /** Location-only record (no ignition, no speed), processed 0.5 s after car time. */
    private void loc(long carMs, double lat, double lng) throws Exception {
        feed(carMs, carMs + 500, lat, lng, null, null);
    }

    // ── C1: cold-start rehydration ───────────────────────────────────────────

    private void openEnterMarkerIsClearedOnExit(String id, boolean newStyle) throws Exception {
        register(id);
        seedFenceEpisode(ENTER_ID, "enter", T0 - 3_600_000L, newStyle);
        open(id);
        loc(T0, OUT_LAT, OUT_LNG);                     // first record: location only, outside
        loc(T0 + 2_000, OUT_LAT, OUT_LNG);             // second outside reading: EXITED (side was INSIDE)
        List<InMemoryEpisodeStore.Stored> enters = store.episodes(V, ENTER);
        assertEquals(1, enters.size());
        assertEquals("open enter marker cleared on exit", Episode.Status.CLEARED, enters.get(0).status);
        assertEquals(Long.valueOf(T0 + 2_000), enters.get(0).closedAtCarMs);
        List<InMemoryEpisodeStore.Stored> exits = store.episodes(V, EXIT);
        assertEquals("exit opens", 1, exits.size());
        assertEquals(Episode.Status.OPEN, exits.get(0).status);
        assertEquals("EP#critical_event.geofence_exit@gf-n01#" + (T0 + 2_000), exits.get(0).opened.episodeKey);
        assertEquals(0, engine.geofenceColdStartUnknown());
    }

    @Test
    public void coldStartNewStyleEnterMarkerIsClearedAndExitOpens() throws Exception {
        openEnterMarkerIsClearedOnExit("g4r-enter-new", true);
    }

    @Test
    public void coldStartOldStyleEnterMarkerIsClearedAndExitOpens() throws Exception {
        openEnterMarkerIsClearedOnExit("g4r-enter-old", false);
    }

    @Test
    public void coldStartOpenExitMarkerIsClearedAndEnterOpens() throws Exception {
        // D4: an open exit marker sets OUTSIDE; 2 inside readings are ENTERED (clear exit, open enter)
        String id = "g4r-exit";
        register(id);
        seedFenceEpisode(EXIT_ID, "exit", T0 - 3_600_000L, true);
        open(id);
        loc(T0, IN_LAT, IN_LNG);
        loc(T0 + 2_000, IN_LAT, IN_LNG);
        List<InMemoryEpisodeStore.Stored> exits = store.episodes(V, EXIT);
        assertEquals(1, exits.size());
        assertEquals("open exit marker cleared on entry", Episode.Status.CLEARED, exits.get(0).status);
        List<InMemoryEpisodeStore.Stored> enters = store.episodes(V, ENTER);
        assertEquals("enter opens", 1, enters.size());
        assertEquals(Episode.Status.OPEN, enters.get(0).status);
        assertEquals(0, engine.geofenceColdStartUnknown());
    }

    @Test
    public void coldStartOpenVehicleMovedMarkerClearsAfter30sIgnitionOn() throws Exception {
        String id = "g4r-moved";
        register(id);
        seedMovedEpisode(T0 - 600_000L);
        open(id);
        for (int i = 0; i <= 7; i++) {                // ignition on, parked, every 5 s for 35 s
            long t = T0 + i * 5_000L;
            feed(t, t + 500, OUT_LAT, OUT_LNG, 1.0, 0.0);
        }
        List<InMemoryEpisodeStore.Stored> moved = store.episodes(V, MOVED);
        assertEquals(1, moved.size());
        assertEquals("open vehicle_moved marker cleared by 30 s ignition on", Episode.Status.CLEARED,
                moved.get(0).status);
    }

    // ── W3: freshness of fence and vehicle_moved opens ───────────────────────

    /** Crosses in; the completing (2nd inside) reading is processed {@code lagMs} after its car time. */
    private InMemoryEpisodeStore.Stored enterWithCompletingLag(String id, long lagMs) throws Exception {
        register(id);
        open(id);
        loc(T0, OUT_LAT, OUT_LNG);
        loc(T0 + 2_000, OUT_LAT, OUT_LNG);
        loc(T0 + 4_000, IN_LAT, IN_LNG);
        feed(T0 + 6_000, T0 + 6_000 + lagMs, IN_LAT, IN_LNG, null, null);
        List<InMemoryEpisodeStore.Stored> enters = store.episodes(V, ENTER);
        assertEquals(1, enters.size());
        return enters.get(0);
    }

    @Test
    public void staleCompletingReadingOpensEnterUnnotifiedAndCounts() throws Exception {
        InMemoryEpisodeStore.Stored e = enterWithCompletingLag("g4r-enter-stale",
                CriticalEventEngine.FRESHNESS_CUTOFF_MS + 1_000);
        assertFalse("stale enter not notified", e.notified);
        assertNull(e.notifiedAtMs);
        assertEquals(1, engine.staleMatches());
    }

    @Test
    public void freshCompletingReadingOpensEnterNotified() throws Exception {
        InMemoryEpisodeStore.Stored e = enterWithCompletingLag("g4r-enter-fresh", 500);
        assertTrue(e.notified);
        assertEquals(0, engine.staleMatches());
    }

    /** Ignition-off anchor, then towed at 12 mph every 15 s for 120 s, each reading processed {@code lagMs} late. */
    private InMemoryEpisodeStore.Stored movedWithLag(String id, long lagMs) throws Exception {
        register(id);
        open(id);
        feed(T0, T0 + 500, OUT_LAT, OUT_LNG, 1.0, 0.0);
        feed(T0 + 2_000, T0 + 2_500, OUT_LAT, OUT_LNG, 0.0, 0.0);
        for (int i = 1; i <= 8; i++) {
            long t = T0 + 2_000 + i * 15_000L;
            feed(t, t + lagMs, OUT_LAT + i * 0.001, OUT_LNG, 0.0, 12.0);
        }
        List<InMemoryEpisodeStore.Stored> moved = store.episodes(V, MOVED);
        assertEquals(1, moved.size());
        assertEquals("EVT_VEHICLE_MOVED", moved.get(0).opened.alertCode);
        return moved.get(0);
    }

    @Test
    public void staleCompletingReadingOpensVehicleMovedUnnotifiedAndCounts() throws Exception {
        InMemoryEpisodeStore.Stored e = movedWithLag("g4r-moved-stale", CriticalEventEngine.FRESHNESS_CUTOFF_MS + 1_000);
        assertFalse("stale vehicle_moved not notified", e.notified);
        assertNull(e.notifiedAtMs);
        assertEquals(1, engine.staleMatches());
    }

    @Test
    public void freshCompletingReadingOpensVehicleMovedNotified() throws Exception {
        InMemoryEpisodeStore.Stored e = movedWithLag("g4r-moved-fresh", 500);
        assertTrue(e.notified);
        assertEquals(0, engine.staleMatches());
    }

    // ── S3: the job's production wiring passes Flink's serializer ────────────

    /** Built exactly as {@code CriticalEventEngineJob.run} builds it (no AWS call: clients are created lazily). */
    private static CriticalEventEngine productionEngine() {
        String region = "us-west-2";
        String vehicles = "cms-test-storage-vehicles";
        EventRuleSource ruleSource = new EventRuleSource("cms-test-critical-event-rules", "cms-test-signal-catalog",
                EventRuleSource.dynamoScanner(region));
        EpisodeStore.Factory storeFactory = DynamoEpisodeStore.factory("cms-test-critical-event-episodes", region);
        PowertrainLookup powertrainLookup = new PowertrainLookup(vehicles, "cms-test-model-manifest", region);
        KnownPlaceLookup knownPlaceLookup = new KnownPlaceLookup(vehicles, "cms-test-geofences",
                "cms-test-fleet-locations", region);
        FleetTypeLookup fleetTypeLookup = new FleetTypeLookup(vehicles, region);
        FenceSource fenceSource = FenceSource.reloadingBounds("cms-test-geofences", FenceSource.dynamoScanner(region),
                "cms-test-critical-event-rules");
        return new CriticalEventEngine(ruleSource, storeFactory, powertrainLookup.asSource(), knownPlaceLookup,
                fenceSource, fleetTypeLookup);
    }

    @Test
    public void productionWiringPassesClosureCleanerRecursive() {
        ClosureCleaner.clean(productionEngine(), ExecutionConfig.ClosureCleanerLevel.RECURSIVE, true);
    }

    @Test
    public void productionWiringRoundTripsThroughInstantiationUtil() throws Exception {
        byte[] bytes = InstantiationUtil.serializeObject(productionEngine());
        CriticalEventEngine back = InstantiationUtil.deserializeObject(bytes, getClass().getClassLoader());
        assertNotNull(back);
    }
}
