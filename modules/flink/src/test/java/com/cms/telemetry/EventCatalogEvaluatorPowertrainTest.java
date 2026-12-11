package com.cms.telemetry;

import org.apache.flink.util.Collector;
import org.junit.After;
import org.junit.Before;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.lang.reflect.Field;
import java.util.*;
import java.util.stream.Collectors;

import static org.junit.Assert.*;

/**
 * Engine-only catalog rules (catalog BOOL {@code requires_engine}) raise nothing for a car the
 * registry lists as electric. CMS issue 2026-11-11-flink-engine-rules-on-electric-cars (prompt
 * 426, backlog row "EV turbo rule"): {@code maintenance.turbo_underboost} ({@code turbo_boost < 5},
 * P0299) raised a HIGH alert on MRDN0000000000015 after every drive, because an EV's frames carry
 * turbo boost 0 while its ignition is on.
 *
 * The rule rows and the message shape are the live ones (cms-staging-event-catalog, 2026-11-11;
 * FWTelemetryProcessor's top-level fields).
 */
public class EventCatalogEvaluatorPowertrainTest {

    private static final String CATALOG = "cms-test-event-catalog";
    private static final String VEHICLES = "cms-test-storage-vehicles";
    private static final String ALERTS_TABLE = "cms-test-storage-maintenance-alerts";
    private static final String TRIPS_TABLE = "cms-test-storage-trips";
    private static final Collector<String> NO_OP = new Collector<String>() {
        @Override public void collect(String r) {}
        @Override public void close() {}
    };

    private StubDdb ddb;
    private long now;

    @Before
    public void setUp() {
        ddb = new StubDdb();
        now = 1_794_400_000_000L;
        ddb.catalog.add(engineOnly(rule("maintenance.turbo_underboost", "turbo_boost", "<", "5", 3, "P0299")));
        ddb.catalog.add(rule("maintenance.system_voltage_low_minor", "batteryVoltage", "<", "12.4", 1, "P0562"));
    }

    // ── the fix ──────────────────────────────────────────────────────────────────

    /** Mutation caught: the requires_engine check removed from evaluate(). */
    @Test
    public void engineOnlyRuleRaisesNothingForAnElectricCar() {
        ddb.fuelType("EV-1", "electric");
        assertEquals(Collections.emptyList(), codes(evaluator().evaluate(msg("EV-1", 0.0, 12.8), ddb)));
    }

    /** Mutations caught: unknown treated as electric; hybrid in the no-engine set. */
    @Test
    public void engineOnlyRuleStillRaisesForEveryCarNotKnownToBeElectric() {
        ddb.fuelType("ICE-1", "gasoline");
        ddb.fuelType("DSL-1", "diesel");
        ddb.fuelType("HEV-1", "hybrid");
        ddb.fuelType("PHEV-1", "plug-in hybrid");
        ddb.vehicles.put("NOFT-1", new HashMap<>(Map.of("vehicleId", s("NOFT-1"))));
        // NOROW-1 has no registry row.
        EventCatalogEvaluator ev = evaluator();
        for (String vid : List.of("ICE-1", "DSL-1", "HEV-1", "PHEV-1", "NOFT-1", "NOROW-1")) {
            assertEquals(vid, List.of("P0299"), codes(ev.evaluate(msg(vid, 0.0, 12.8), ddb)));
        }
    }

    /** A failed registry read leaves the rule on; a message without a vehicleId too. */
    @Test
    public void aFailedReadOrAMissingVehicleIdKeepsTheRule() {
        ddb.fuelType("EV-1", "electric");
        ddb.failGetItems = 1;
        EventCatalogEvaluator ev = evaluator();
        assertEquals("read failed: the rule applies", List.of("P0299"), codes(ev.evaluate(msg("EV-1", 0.0, 12.8), ddb)));
        String noVid = "{\"timestamp\":1,\"ignitionOn\":true,\"turbo_boost\":0.0,\"batteryVoltage\":12.8}";
        assertEquals(List.of("P0299"), codes(ev.evaluate(noVid, ddb)));
    }

    /** Mutation caught: fuelType compared without trimming or case folding. */
    @Test
    public void electricSpellingsAreTrimmedAndCaseFolded() {
        ddb.fuelType("EV-A", "Electric");
        ddb.fuelType("EV-B", " EV ");
        ddb.fuelType("EV-C", "BEV");
        EventCatalogEvaluator ev = evaluator();
        for (String vid : List.of("EV-A", "EV-B", "EV-C")) {
            assertEquals(vid, Collections.emptyList(), codes(ev.evaluate(msg(vid, 0.0, 12.8), ddb)));
        }
    }

    /** Untagged rules keep raising for an EV, in the same message the engine rule is dropped from. */
    @Test
    public void untaggedRulesStillRaiseForAnElectricCar() {
        ddb.fuelType("EV-1", "electric");
        assertEquals(List.of("P0562"), codes(evaluator().evaluate(msg("EV-1", 0.0, 11.9), ddb)));

        ddb.catalog.clear();
        ddb.catalog.add(rule("maintenance.turbo_underboost", "turbo_boost", "<", "5", 3, "P0299"));
        assertEquals("the same rule without the tag applies to every car",
                List.of("P0299"), codes(evaluator().evaluate(msg("EV-1", 0.0, 12.8), ddb)));
    }

    /** Mutation caught: a string "true" accepted as the tag. Only BOOL true scopes a rule. */
    @Test
    public void onlyABoolTrueTagScopesTheRule() {
        ddb.fuelType("EV-1", "electric");
        ddb.catalog.clear();
        Map<String, AttributeValue> str = rule("maintenance.turbo_underboost", "turbo_boost", "<", "5", 3, "P0299");
        str.put("requires_engine", s("true"));
        ddb.catalog.add(str);
        Map<String, AttributeValue> off = rule("maintenance.lean_fuel_mixture", "fuel_mixture_bank1", "<", "14", 2, "P0171");
        off.put("requires_engine", AttributeValue.builder().bool(false).build());
        ddb.catalog.add(off);
        String m = "{\"vehicleId\":\"EV-1\",\"ignitionOn\":true,\"turbo_boost\":0.0,\"fuel_mixture_bank1\":0.0}";
        assertEquals(List.of("P0171", "P0299"), sorted(codes(evaluator().evaluate(m, ddb))));
    }

    /** A tagged composite rule is scoped the same way. */
    @Test
    public void aTaggedCompositeRuleIsScopedToo() {
        ddb.catalog.clear();
        Map<String, AttributeValue> comp = rule("maintenance.engine_combo", "x", "<", "0", 2, "P0300");
        comp.put("condition_type", s("composite"));
        comp.put("composite_condition", AttributeValue.builder().m(Map.of(
                "logic", s("AND"),
                "conditions", AttributeValue.builder().l(AttributeValue.builder().m(Map.of(
                        "signal", s("misfire_count"), "operator", s(">"),
                        "value", AttributeValue.builder().n("50").build())).build()).build())).build());
        ddb.catalog.add(engineOnly(comp));
        ddb.fuelType("EV-1", "electric");
        ddb.fuelType("ICE-1", "gasoline");
        String m = "{\"vehicleId\":\"%s\",\"ignitionOn\":true,\"misfire_count\":80}";
        EventCatalogEvaluator ev = evaluator();
        assertEquals(Collections.emptyList(), codes(ev.evaluate(String.format(m, "EV-1"), ddb)));
        assertEquals(List.of("P0300"), codes(ev.evaluate(String.format(m, "ICE-1"), ddb)));
    }

    // ── cost and shape of the registry read ──────────────────────────────────────

    /**
     * Mutations caught: the registry read moved before the rules (every message reads it); the
     * cache removed; the unknown entry cached as long as a known one.
     */
    @Test
    public void theRegistryIsReadOnlyWhenAnEngineRuleWouldRaiseAndIsCachedPerCar() {
        ddb.fuelType("EV-1", "electric");
        EventCatalogEvaluator ev = evaluator();
        ev.evaluate(msg("EV-1", 9.0, 12.8), ddb);
        assertEquals("only an untagged rule raises",
                List.of("P0562"), codes(ev.evaluate(msg("EV-1", 9.0, 11.0), ddb)));
        assertEquals("no engine rule would raise: no read", 0, ddb.getItems.size());

        for (int i = 0; i < 5; i++) ev.evaluate(msg("EV-1", 0.0, 12.8), ddb);
        assertEquals("one read for five messages", 1, ddb.getItems.size());
        now += EventCatalogEvaluator.FUEL_TYPE_TTL_MS - 1;
        ev.evaluate(msg("EV-1", 0.0, 12.8), ddb);
        assertEquals("still cached just inside the TTL", 1, ddb.getItems.size());
        now += 1;
        ev.evaluate(msg("EV-1", 0.0, 12.8), ddb);
        assertEquals("read again once the TTL passes", 2, ddb.getItems.size());

        ev.evaluate(msg("NOROW-1", 0.0, 12.8), ddb);
        assertEquals(3, ddb.getItems.size());
        now += EventCatalogEvaluator.FUEL_TYPE_UNKNOWN_TTL_MS;
        ev.evaluate(msg("NOROW-1", 0.0, 12.8), ddb);
        assertEquals("an unknown car is read again after the short TTL", 4, ddb.getItems.size());
        assertTrue(EventCatalogEvaluator.FUEL_TYPE_UNKNOWN_TTL_MS < EventCatalogEvaluator.FUEL_TYPE_TTL_MS);
    }

    /**
     * Review c1 W2. Mutations caught: an unknown car not cached (TTL 0); the failure path's short
     * TTL removed (a failed read cached for the full TTL).
     */
    @Test
    public void unknownCarsAndFailedReadsAreCachedForTheShortTtl() {
        EventCatalogEvaluator ev = evaluator();
        ev.evaluate(msg("NOROW-1", 0.0, 12.8), ddb);
        ev.evaluate(msg("NOROW-1", 0.0, 12.8), ddb);
        assertEquals("an unknown car is cached: one read for two messages", 1, ddb.getItems.size());

        ddb.fuelType("EV-2", "electric");
        ddb.failGetItems = 1;
        assertEquals("failed first read: the rule applies", List.of("P0299"), codes(ev.evaluate(msg("EV-2", 0.0, 12.8), ddb)));
        now += EventCatalogEvaluator.FUEL_TYPE_UNKNOWN_TTL_MS - 1;
        assertEquals(List.of("P0299"), codes(ev.evaluate(msg("EV-2", 0.0, 12.8), ddb)));
        assertEquals("the failed read is cached inside the short TTL", 2, ddb.getItems.size());
        now += 1;
        assertEquals("re-read after the short TTL: electric, skipped",
                Collections.emptyList(), codes(ev.evaluate(msg("EV-2", 0.0, 12.8), ddb)));
        assertEquals(3, ddb.getItems.size());
    }

    /** Review c1 suggestion. Mutation caught: a failed re-read drops the known fuel type. */
    @Test
    public void aFailedReReadKeepsTheKnownFuelType() {
        ddb.fuelType("EV-1", "electric");
        EventCatalogEvaluator ev = evaluator();
        assertEquals(Collections.emptyList(), codes(ev.evaluate(msg("EV-1", 0.0, 12.8), ddb)));
        now += EventCatalogEvaluator.FUEL_TYPE_TTL_MS;
        ddb.failGetItems = 1;
        assertEquals("the re-read fails: still electric, no P0299",
                Collections.emptyList(), codes(ev.evaluate(msg("EV-1", 0.0, 12.8), ddb)));
        assertEquals(2, ddb.getItems.size());
        now += EventCatalogEvaluator.FUEL_TYPE_UNKNOWN_TTL_MS - 1;
        ev.evaluate(msg("EV-1", 0.0, 12.8), ddb);
        assertEquals("kept for the short TTL only", 2, ddb.getItems.size());
        now += 1;
        ev.evaluate(msg("EV-1", 0.0, 12.8), ddb);
        assertEquals(3, ddb.getItems.size());
    }

    /** The read is a GetItem on the registry by vehicleId, projecting only fuelType. */
    @Test
    public void theReadIsAGetItemOnTheRegistryByVehicleId() {
        ddb.fuelType("MRDN0000000000015", "electric");
        evaluator().evaluate(msg("MRDN0000000000015", 0.0, 12.8), ddb);
        assertEquals(1, ddb.getItems.size());
        GetItemRequest r = ddb.getItems.get(0);
        assertEquals(VEHICLES, r.tableName());
        assertEquals(Map.of("vehicleId", s("MRDN0000000000015")), r.key());
        assertEquals("fuelType", r.projectionExpression());
        assertNotEquals(Boolean.TRUE, r.consistentRead());
    }

    /** Without a registry table the scope is off: the old constructors keep the old behaviour. */
    @Test
    public void noRegistryTableMeansNoScope() {
        ddb.fuelType("EV-1", "electric");
        EventCatalogEvaluator ev = new EventCatalogEvaluator(CATALOG);
        assertEquals(List.of("P0299"), codes(ev.evaluate(msg("EV-1", 0.0, 12.8), ddb)));
        assertEquals(0, ddb.getItems.size());
    }

    // ── wiring: MaintenanceHandler names the registry ────────────────────────────

    /**
     * Mutations caught: MaintenanceHandler builds the evaluator without the registry (old
     * one-argument constructor); the registry name derived wrong (the fake fails a GetItem on any
     * other table).
     */
    @Test
    public void maintenanceHandlerScopesEngineRulesThroughItsSiblingRegistry() throws Exception {
        RegistryFake fake = new RegistryFake();
        fake.catalog.add(engineOnly(rule("maintenance.turbo_underboost", "turbo_boost", "<", "5", 3, "P0299")));
        fake.fuelTypes.put("MRDN0000000000015", "electric");
        fake.fuelTypes.put("VEH-ICE-1", "gasoline");
        clearStaticCaches();
        try {
            MaintenanceProcessor.MaintenanceHandler h = handler(fake);
            h.flatMap(handlerMsg("MRDN0000000000015", 1_794_400_000_000L), NO_OP);
            h.flatMap(handlerMsg("VEH-ICE-1", 1_794_400_001_000L), NO_OP);
            assertEquals("the EV gets no P0299 row", 0, fake.activeRowsWithCode("MRDN0000000000015", "P0299").size());
            assertEquals("the combustion car does", 1, fake.activeRowsWithCode("VEH-ICE-1", "P0299").size());
            assertEquals(Set.of(VEHICLES), new HashSet<>(fake.registryReads));
            assertEquals("one read per car", 2, fake.registryReads.size());
            assertEquals(Collections.emptyList(), fake.validationErrors);
        } finally {
            clearStaticCaches();
        }
    }

    // ── helpers ──────────────────────────────────────────────────────────────────

    private EventCatalogEvaluator evaluator() {
        return new EventCatalogEvaluator(CATALOG, "maintenance", VEHICLES) {
            @Override long nowMs() { return now; }
        };
    }

    /** FWTelemetryProcessor's top-level fields for a driving car (ignition on). */
    private static String msg(String vid, double turbo, double volts) {
        return "{\"vehicleId\":\"" + vid + "\",\"timestamp\":1794085555935,\"source\":\"fleetwise\","
                + "\"ignitionOn\":true,\"speed\":62.0,\"turbo_boost\":" + turbo
                + ",\"batteryVoltage\":" + volts + "}";
    }

    private static String handlerMsg(String vid, long ts) {
        return "{\"vehicleId\":\"" + vid + "\",\"timestamp\":" + ts + ",\"ignitionOn\":true"
                + ",\"turbo_boost\":0.0,\"batteryVoltage\":12.8,\"odometer\":860}";
    }

    private static List<String> codes(List<MaintenanceProcessor.MaintenanceAlert> alerts) {
        return alerts.stream().map(a -> a.dtcCode).collect(Collectors.toList());
    }

    private static List<String> sorted(List<String> l) {
        List<String> c = new ArrayList<>(l);
        Collections.sort(c);
        return c;
    }

    private static Map<String, AttributeValue> engineOnly(Map<String, AttributeValue> r) {
        r.put("requires_engine", AttributeValue.builder().bool(true).build());
        return r;
    }

    private static Map<String, AttributeValue> rule(String eventId, String field, String op, String threshold,
                                                    int severity, String dtc) {
        Map<String, AttributeValue> r = new HashMap<>();
        r.put("event_id", s(eventId));
        r.put("category", s("maintenance"));
        r.put("description", s(eventId));
        r.put("condition_type", s("simple"));
        r.put("threshold_operator", s(op));
        r.put("threshold_value", AttributeValue.builder().n(threshold).build());
        r.put("severity", AttributeValue.builder().n(String.valueOf(severity)).build());
        r.put("dtc_code", s(dtc));
        r.put("json_fields", AttributeValue.builder().l(s(field)).build());
        return r;
    }

    private static AttributeValue s(String v) { return AttributeValue.builder().s(v).build(); }

    private MaintenanceProcessor.MaintenanceHandler handler(DynamoDbClient client) throws Exception {
        MaintenanceProcessor.MaintenanceHandler h = new MaintenanceProcessor.MaintenanceHandler(ALERTS_TABLE, null, TRIPS_TABLE);
        Field f = MaintenanceProcessor.MaintenanceHandler.class.getDeclaredField("dynamoDbClient");
        f.setAccessible(true);
        f.set(h, client);
        return h;
    }

    private static void clearStaticCaches() throws Exception {
        for (String name : List.of("DTC_CODE_TO_EVENT_ID_CACHE", "DTC_SEVERITY_CACHE_MP", "TRIP_CACHE")) {
            Field f = MaintenanceProcessor.MaintenanceHandler.class.getDeclaredField(name);
            f.setAccessible(true);
            Object v = f.get(null);
            if (v instanceof Map && !java.lang.reflect.Modifier.isVolatile(f.getModifiers())) ((Map<?, ?>) v).clear();
            else f.set(null, null);
        }
    }

    /** Catalog Scan plus registry GetItem; nothing else is modelled. */
    private static final class StubDdb implements DynamoDbClient {
        final List<Map<String, AttributeValue>> catalog = new ArrayList<>();
        final Map<String, Map<String, AttributeValue>> vehicles = new HashMap<>();
        final List<GetItemRequest> getItems = new ArrayList<>();
        int failGetItems = 0;

        void fuelType(String vid, String ft) {
            vehicles.put(vid, new HashMap<>(Map.of("vehicleId", s(vid), "fuelType", s(ft))));
        }

        @Override
        public ScanResponse scan(ScanRequest req) {
            assertEquals(CATALOG, req.tableName());
            return ScanResponse.builder().items(new ArrayList<>(catalog)).build();
        }

        @Override
        public GetItemResponse getItem(GetItemRequest req) {
            assertEquals("GetItem only on the registry", VEHICLES, req.tableName());
            getItems.add(req);
            if (failGetItems > 0) {
                failGetItems--;
                throw DynamoDbException.builder().message("injected GetItem failure").build();
            }
            Map<String, AttributeValue> row = vehicles.get(req.key().get("vehicleId").s());
            if (row == null) return GetItemResponse.builder().build();
            Map<String, AttributeValue> projected = new HashMap<>();
            if (row.containsKey("fuelType")) projected.put("fuelType", row.get("fuelType"));
            return GetItemResponse.builder().item(projected).build();
        }

        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }

    /** The shared dtc-history fake, plus GetItem on the registry (projection fuelType). */
    private static final class RegistryFake extends FakeDtcDynamoDb {
        final Map<String, String> fuelTypes = new HashMap<>();
        final List<String> registryReads = new ArrayList<>();

        @Override
        public GetItemResponse getItem(GetItemRequest req) {
            if (req.tableName() != null && req.tableName().endsWith("-storage-vehicles")) {
                registryReads.add(req.tableName());
                assertEquals(VEHICLES, req.tableName());
                assertEquals("fuelType", req.projectionExpression());
                String ft = fuelTypes.get(req.key().get("vehicleId").s());
                return ft == null ? GetItemResponse.builder().build()
                        : GetItemResponse.builder().item(Map.of("fuelType", s(ft))).build();
            }
            return super.getItem(req);
        }
    }
}
