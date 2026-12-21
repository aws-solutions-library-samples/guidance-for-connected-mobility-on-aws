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
import software.amazon.awssdk.services.dynamodb.model.TransactWriteItem;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

import static org.junit.Assert.*;

/**
 * Security review g4 engine W1 (spec S18, § Tier/seams item 4): fence (enter, exit, dwell, speed) and
 * {@code vehicle_moved} episodes carry no coordinates. Drives the real engine, then checks each episode's attributes
 * as the engine built them AND the episode and marker items as {@link DynamoEpisodeStore} writes them (through its
 * own item builders, against a fake DynamoDB client). The denylist is this test's own copy on purpose: a change to
 * the store's guard must not weaken the test.
 */
public class CriticalEventEngineNoCoordinatesTest {

    private static final long T0 = 1_766_000_000_000L;
    private static final String V = "V1";
    private static final String GF = "gf-n01";
    private static final double IN_LAT = 47.6062, IN_LNG = -122.3321;
    private static final double OUT_LAT = 47.6242, OUT_LNG = -122.3321;
    private static final String ENTER = "critical_event.geofence_enter@gf-n01";
    private static final String EXIT = "critical_event.geofence_exit@gf-n01";
    private static final String DWELL = "critical_event.geofence_dwell@gf-n01";
    private static final String SPEED = "critical_event.geofence_speed@gf-n01";
    private static final String MOVED = "critical_event.vehicle_moved";

    static final class Scanner implements EventRuleSource.TableScanner {
        @Override
        public List<Map<String, AttributeValue>> scanAll(String tableName) {
            if ("rules".equals(tableName)) return CriticalEventEngineFenceTest.catalogRows(true, null);
            return List.of(fence());
        }
    }

    private KeyedOneInputStreamOperatorTestHarness<String, String, String> h;
    private InMemoryEpisodeStore store;

    @After
    public void close() throws Exception {
        if (h != null) h.close();
    }

    // ── fixtures (as CriticalEventEngineG4FixTest) ───────────────────────────

    private static AttributeValue s(String v) { return AttributeValue.builder().s(v).build(); }
    private static AttributeValue n(String v) { return AttributeValue.builder().n(v).build(); }

    private static AttributeValue rule(String type, String param, String value) {
        Map<String, AttributeValue> r = new LinkedHashMap<>();
        r.put("type", s(type));
        if (param != null) r.put(param, n(value));
        return AttributeValue.builder().m(r).build();
    }

    /** A schema-2 vehicle-scoped 1 km circle around (47.6062, -122.3321) with all four rule types. */
    private static Map<String, AttributeValue> fence() {
        Map<String, AttributeValue> item = new LinkedHashMap<>();
        item.put("geofenceId", s(GF));
        item.put("schemaVersion", n("2"));
        item.put("scope", s("vehicle"));
        item.put("vehicleId", s(V));
        item.put("name", s("North Depot"));
        item.put("shape", s("circle"));
        item.put("centerLat", n("47.6062"));
        item.put("centerLng", n("-122.3321"));
        item.put("radiusKm", n("1.0"));
        item.put("rules", AttributeValue.builder().l(List.of(rule("enter", null, null), rule("exit", null, null),
                rule("dwell", "minutes", "7"), rule("speed", "limit_kph", "50"))).build());
        item.put("active", AttributeValue.builder().bool(true).build());
        item.put("createdAt", s("2026-12-01T00:00:00+00:00"));
        item.put("version", n("1"));
        return item;
    }

    private static SignalCatalog fenceCatalog() {
        List<SignalCatalog.Entry> e = new ArrayList<>();
        e.add(new SignalCatalog.Entry(60, "ignitionOn", List.of(), "bool", null, "Vehicle.CMS.Powertrain.IgnitionOn"));
        e.add(new SignalCatalog.Entry(66, "speed", List.of(), "mph", null, "Vehicle.Speed"));
        return SignalCatalog.of(e);
    }

    private void start(String id) throws Exception {
        store = InMemoryEpisodeStore.register(id);
        FixedRuleSource.set(id, fenceCatalog(), List.of());
        FenceSource fences = FenceSource.reloadingBounds("fences", new Scanner(), "rules",
                com.cms.telemetry.criticalevents.geofence.FenceSource.DirectExecutor.INSTANCE);
        KnownPlaceLookup places = new KnownPlaceLookup("vehicles", "geofences", "fleet-locations", "us-west-2",
                vehicleId -> null, fleetId -> List.of(), vehicleId -> List.of(), () -> 0L);
        CriticalEventEngine engine = new CriticalEventEngine(FixedRuleSource.ref(id), InMemoryEpisodeStore.factory(id),
                vehicleId -> null, places, fences, null);
        h = new KeyedOneInputStreamOperatorTestHarness<>(new KeyedProcessOperator<>(engine),
                CriticalEventEngine.VEHICLE_ID, Types.STRING);
        h.open();
    }

    private void feed(long carMs, double lat, double lng, Double ignition, Double speedMph) throws Exception {
        Records r = Records.sim(V, carMs).put("lat", lat).put("lng", lng);
        if (ignition != null) r.put("ignitionOn", ignition);
        if (speedMph != null) r.put("speed", speedMph);
        long proc = carMs + 500;
        h.setStateTtlProcessingTime(proc);
        h.setProcessingTime(proc);
        h.processElement(r.json(), proc);
    }

    // ── coordinate-key checks ────────────────────────────────────────────────

    private static boolean coordinateKey(String key) {
        if (key.equals("locationStale") || key.equals("lastLocationAgeMs")) return false;   // D6, not coordinates
        String k = key.toLowerCase(Locale.ROOT);
        return k.equals("lat") || k.equals("lon") || k.equals("lng") || k.equals("latitude")
                || k.equals("longitude") || k.contains("anchor") || k.contains("location") || k.contains("coord");
    }

    /** The engine-built attributes map (before the store's guard), recursively through maps and lists. */
    private static void assertNoCoordinateKeyRaw(Object v, String path) {
        if (v instanceof Map) {
            for (Map.Entry<?, ?> en : ((Map<?, ?>) v).entrySet()) {
                String k = String.valueOf(en.getKey());
                assertFalse("coordinate key in engine attributes: " + path + k, coordinateKey(k));
                assertNoCoordinateKeyRaw(en.getValue(), path + k + ".");
            }
        } else if (v instanceof List) {
            for (Object x : (List<?>) v) assertNoCoordinateKeyRaw(x, path);
        }
    }

    private static void assertNoCoordinateKeyItem(Map<String, AttributeValue> m, String path) {
        for (Map.Entry<String, AttributeValue> en : m.entrySet()) {
            assertFalse("coordinate key in item: " + path + en.getKey(), coordinateKey(en.getKey()));
            AttributeValue v = en.getValue();
            if (v.hasM()) assertNoCoordinateKeyItem(v.m(), path + en.getKey() + ".");
            if (v.hasL()) {
                for (AttributeValue x : v.l()) {
                    if (x.hasM()) assertNoCoordinateKeyItem(x.m(), path + en.getKey() + ".");
                }
            }
        }
    }

    /** Every stored episode for {@code subject}: its attributes, and its episode and marker items as written. */
    private void assertNoCoordinates(String subject) throws Exception {
        List<InMemoryEpisodeStore.Stored> eps = store.episodes(V, subject);
        assertFalse(subject + " opened (else this check is vacuous)", eps.isEmpty());
        for (InMemoryEpisodeStore.Stored st : eps) {
            Episode e = st.opened;
            assertFalse(subject + " carries fence/moved attributes", e.attributes.isEmpty());
            assertNoCoordinateKeyRaw(e.attributes, subject + ":");
            DynamoEpisodeStoreTest.FakeDdb fake = new DynamoEpisodeStoreTest.FakeDdb();
            new DynamoEpisodeStore(fake, "critical-event-episodes", ms -> {}).open(e, e.detectedAtMs);
            List<TransactWriteItem> items = fake.transactWrites.get(0).transactItems();
            assertEquals(2, items.size());
            assertNoCoordinateKeyItem(items.get(0).put().item(), subject + " episode:");
            assertNoCoordinateKeyItem(items.get(1).put().item(), subject + " marker:");
            assertTrue(subject + " marker is the OPEN# item",
                    items.get(1).put().item().get("episodeKey").s().startsWith("OPEN#"));
        }
    }

    // ── tests ────────────────────────────────────────────────────────────────

    @Test
    public void enterExitDwellSpeedEpisodeAndMarkerItemsCarryNoCoordinates() throws Exception {
        start("nocoord-fence");
        feed(T0, OUT_LAT, OUT_LNG, null, null);
        feed(T0 + 2_000, OUT_LAT, OUT_LNG, null, null);
        for (int i = 0; i <= 10; i++) {                   // inside at 40 mph (64.4 km/h > 50) for 20 s
            feed(T0 + 4_000 + i * 2_000L, IN_LAT, IN_LNG, null, 40.0);
        }
        for (int i = 1; i <= 48; i++) {                   // parked inside, every 10 s for 8 min (dwell 7 min)
            feed(T0 + 24_000 + i * 10_000L, IN_LAT, IN_LNG, null, 0.0);
        }
        long t = T0 + 24_000 + 49 * 10_000L;
        feed(t, OUT_LAT, OUT_LNG, null, null);
        feed(t + 2_000, OUT_LAT, OUT_LNG, null, null);
        for (String subject : new String[]{ENTER, SPEED, DWELL, EXIT}) assertNoCoordinates(subject);
    }

    private static final String MISSED = "critical_event.geofence_missed_arrival@gf-n02";

    @Test
    public void missedArrivalItemsCarryNoCoordinatesAndKeepTheStaleLocationFields() throws Exception {
        long mon0000 = 1_799_020_800_000L;   // 2027-01-04T00:00:00Z
        long h = 3_600_000L;
        store = InMemoryEpisodeStore.register("nocoord-arrival");
        FixedRuleSource.set("nocoord-arrival", fenceCatalog(), List.of());
        CriticalEventEngineFenceTest.SwitchScanner.ROWS.put("nocoord-arrival", List.of(
                CriticalEventEngineArrivalTest.arrivalFence("gf-n02", V, "vehicle",
                        CriticalEventEngineArrivalTest.arrivalRule("08:00", "10:00", "120"))));
        CriticalEventEngineFenceTest.SwitchScanner.RULES.put("nocoord-arrival",
                CriticalEventEngineFenceTest.catalogRows(true, null));
        CriticalEventEngineFenceTest.SwitchScanner.FAIL.put("nocoord-arrival", false);
        CriticalEventEngineFenceTest.SwitchScanner.RULE_SCANS.put("nocoord-arrival", 0);
        FenceSource fs = FenceSource.reloadingBounds("fences",
                new CriticalEventEngineFenceTest.SwitchScanner("nocoord-arrival"), "rules",
                com.cms.telemetry.criticalevents.geofence.FenceSource.DirectExecutor.INSTANCE);
        CriticalEventEngine engine = new CriticalEventEngine(FixedRuleSource.ref("nocoord-arrival"),
                InMemoryEpisodeStore.factory("nocoord-arrival"), vehicleId -> null, null, fs, null);
        this.h = new KeyedOneInputStreamOperatorTestHarness<>(new KeyedProcessOperator<>(engine),
                CriticalEventEngine.VEHICLE_ID, Types.STRING);
        this.h.open();
        feed(mon0000 + 7 * h, OUT_LAT, OUT_LNG, null, null);
        feed(mon0000 + 7 * h + 15_000L, OUT_LAT, OUT_LNG, null, null);   // then silent: stale at the deadline
        this.h.setStateTtlProcessingTime(mon0000 + 10 * h + 1_000L);
        this.h.setProcessingTime(mon0000 + 10 * h + 1_000L);
        assertNoCoordinates(MISSED);
        Episode e = store.episodes(V, MISSED).get(0).opened;
        DynamoEpisodeStoreTest.FakeDdb fake = new DynamoEpisodeStoreTest.FakeDdb();
        new DynamoEpisodeStore(fake, "critical-event-episodes", ms -> {}).open(e, e.detectedAtMs);
        Map<String, AttributeValue> item = fake.transactWrites.get(0).transactItems().get(0).put().item();
        assertEquals("the stale flag survives the store's S18 guard", Boolean.TRUE, item.get("locationStale").bool());
        AttributeValue deadline = null;
        for (AttributeValue f : item.get("evidence").l()) {
            if (f.hasM() && f.m().containsKey("kind") && "geofence.deadline".equals(f.m().get("kind").s())) deadline = f;
        }
        assertNotNull("the geofence.deadline fact is written", deadline);
        assertTrue(deadline.m().containsKey("locationStale"));
        assertTrue(deadline.m().containsKey("lastLocationAgeMs"));
        assertTrue(deadline.m().containsKey("distanceToFenceM"));
    }

    @Test
    public void vehicleMovedEpisodeAndMarkerItemsCarryNoCoordinates() throws Exception {
        start("nocoord-moved");
        feed(T0, OUT_LAT, OUT_LNG, 1.0, 0.0);              // parked outside the fence, ignition on
        feed(T0 + 2_000, OUT_LAT, OUT_LNG, 0.0, 0.0);      // ignition off: the parked anchor
        for (int i = 1; i <= 8; i++) {                     // towed north at 12 mph, every 15 s, ignition off
            long ct = T0 + 2_000 + i * 15_000L;
            feed(ct, OUT_LAT + i * 0.003, OUT_LNG, 0.0, 12.0);
        }
        assertNoCoordinates(MOVED);
    }
}
