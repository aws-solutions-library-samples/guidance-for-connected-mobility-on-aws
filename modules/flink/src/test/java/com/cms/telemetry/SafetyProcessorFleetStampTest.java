package com.cms.telemetry;

import org.apache.flink.util.Collector;
import org.junit.Before;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.lang.reflect.Field;
import java.util.*;

import static org.junit.Assert.*;

/**
 * Fix Group 7 task 7F.1 (ADP spec 2026-10-04-cms-adp-convergence-stage2): a
 * safety event SafetyProcessor stores carries ``fleetId`` equal to its vehicle
 * row's ``fleetId`` at write time, and no ``fleetId`` attribute at all when
 * the row is missing, carries no (or an empty) fleetId, or the read fails
 * (a GSI key cannot be an empty string). One GetItem by vehicleId per event
 * stored, cached for 60 s; the event is never dropped.
 *
 * Run: cd modules/flink && rm -rf target/surefire-reports && \
 *      mvn -o -q test -Dtest=SafetyProcessorFleetStampTest
 */
public class SafetyProcessorFleetStampTest {

    private static final Collector<String> NO_OP = new Collector<String>() {
        @Override public void collect(String record) {}
        @Override public void close() {}
    };

    private static class CapturingDdb implements DynamoDbClient {
        final List<Map<String, AttributeValue>> putItems = new ArrayList<>();
        final List<GetItemRequest> gets = new ArrayList<>();
        private String vehicleFleetId; // null = no fleetId; "" = empty; set with seedVehicleFleet
        private boolean vehicleRowAbsent = true;
        private RuntimeException getItemError;

        void seedVehicleFleet(String fleetId) {
            this.vehicleFleetId = fleetId;
            this.vehicleRowAbsent = false;
        }

        void seedNoVehicleRow() { this.vehicleRowAbsent = true; }
        void seedGetItemError(RuntimeException ex) { this.getItemError = ex; this.vehicleRowAbsent = false; }

        @Override public PutItemResponse putItem(PutItemRequest req) {
            putItems.add(new HashMap<>(req.item()));
            return PutItemResponse.builder().build();
        }

        @Override public GetItemResponse getItem(GetItemRequest req) {
            gets.add(req);
            if (getItemError != null) throw getItemError;
            if (vehicleRowAbsent) return GetItemResponse.builder().build();
            Map<String, AttributeValue> row = new HashMap<>();
            if (vehicleFleetId != null) {
                row.put("fleetId", AttributeValue.builder().s(vehicleFleetId).build());
            }
            return GetItemResponse.builder().item(row).build();
        }

        /** scan() used by resolveActiveTrip: no active trip (we test the stamp, not trip resolution). */
        @Override public ScanResponse scan(ScanRequest req) {
            return ScanResponse.builder().items(Collections.emptyList()).build();
        }

        /** query() used by getActiveTripLastFix: no last fix (we test the stamp, not location fallback). */
        @Override public QueryResponse query(QueryRequest req) {
            return QueryResponse.builder().items(Collections.emptyList()).build();
        }

        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }

    private SafetyProcessor.CatalogDrivenSafetyHandler handler;
    private CapturingDdb ddb;

    @Before
    public void setUp() throws Exception {
        ddb = new CapturingDdb();
        handler = new SafetyProcessor.CatalogDrivenSafetyHandler(
                "cms-test-storage-safety-events", "t-catalog", "t-signal", "us-west-2",
                "cms-test-storage-trips");

        injectField(handler, "ddb", ddb);
        injectField(handler, "cooldowns", new HashMap<String, Long>());
        injectField(handler, "schemeToRule", new HashMap<>());
        injectField(handler, "rules", Collections.singletonList(makeRule()));
        injectField(handler, "lastCatalogLoad", System.currentTimeMillis() + 600_000L);
        injectField(handler, "processedCount", 0L);
        injectField(handler, "eventsGenerated", 0L);

        clearStaticCache("TRIP_CACHE");
        clearStaticCache("LAST_FIX_CACHE");
        SafetyProcessor.CatalogDrivenSafetyHandler._resetVehicleFleetCacheForTests();
    }

    private void clearStaticCache(String fieldName) throws Exception {
        try {
            Field f = SafetyProcessor.CatalogDrivenSafetyHandler.class.getDeclaredField(fieldName);
            f.setAccessible(true);
            ((Map<?, ?>) f.get(null)).clear();
        } catch (NoSuchFieldException e) {
            // not present yet
        }
    }

    private void injectField(Object target, String name, Object value) throws Exception {
        Field f = SafetyProcessor.CatalogDrivenSafetyHandler.class.getDeclaredField(name);
        f.setAccessible(true);
        f.set(target, value);
    }

    private SafetyProcessor.EventRule makeRule() {
        SafetyProcessor.EventRule r = new SafetyProcessor.EventRule();
        r.eventId = "safety.harsh_acceleration";
        r.category = "safety";
        r.severity = "1";
        r.description = "test";
        r.operator = ">";
        r.threshold = 0;
        r.jsonFields = new ArrayList<>();
        r.conditionType = "canonical";
        return r;
    }

    private static String canonicalJson(String vehicleId) {
        return "{\"vehicleId\":\"" + vehicleId + "\",\"timestamp\":1749067957000"
                + ",\"cms_event_type\":\"cms.harsh_acceleration\",\"lat\":37.0,\"lng\":-122.0}";
    }

    // ── Control: a safety event is written at all ─────────────────────────────

    @Test
    public void controlWritesASafetyEvent() throws Exception {
        ddb.seedVehicleFleet("FLEET-T");
        handler.flatMap(canonicalJson("VEH-T-001"), NO_OP);
        assertEquals("one safety event written", 1, ddb.putItems.size());
    }

    // ── Property: present fleet is stamped ────────────────────────────────────

    @Test
    public void stampsTheVehicleRowsFleet() throws Exception {
        ddb.seedVehicleFleet("FLEET-A");
        handler.flatMap(canonicalJson("VEH-T-001"), NO_OP);

        assertEquals(1, ddb.putItems.size());
        Map<String, AttributeValue> item = ddb.putItems.get(0);
        // Assert presence FIRST so the drop-the-stamp mutant fails on the
        // containsKey assertion, not an NPE from .get(..).s() (memory
        // cms-trip-writers' mutant-NPE rule).
        assertTrue("the written event carries fleetId", item.containsKey("fleetId"));
        assertEquals("FLEET-A", item.get("fleetId").s());

        // One GetItem on the vehicles table, strongly consistent, projection fleetId.
        assertEquals(1, ddb.gets.size());
        GetItemRequest get = ddb.gets.get(0);
        assertEquals("cms-test-storage-vehicles", get.tableName());
        assertEquals(Map.of("vehicleId", AttributeValue.builder().s("VEH-T-001").build()), get.key());
        assertEquals("the vehicle row is read strongly consistent",
                Boolean.TRUE, get.consistentRead());
        assertEquals("fleetId", get.projectionExpression());
    }

    // ── Property: absent fleetId → no attribute ───────────────────────────────

    @Test
    public void rowWithoutFleetIdLeavesTheEventUnstamped() throws Exception {
        ddb.seedVehicleFleet(null);
        handler.flatMap(canonicalJson("VEH-T-001"), NO_OP);

        assertEquals(1, ddb.putItems.size());
        assertFalse("no fleetId attribute when the row has none",
                ddb.putItems.get(0).containsKey("fleetId"));
    }

    @Test
    public void rowWithEmptyFleetIdLeavesTheEventUnstamped() throws Exception {
        ddb.seedVehicleFleet(""); // empty string: a GSI key cannot be empty
        handler.flatMap(canonicalJson("VEH-T-001"), NO_OP);

        assertEquals(1, ddb.putItems.size());
        assertFalse("no fleetId attribute when the row's fleetId is empty",
                ddb.putItems.get(0).containsKey("fleetId"));
    }

    // ── Property: no row → no attribute, event still written ──────────────────

    @Test
    public void missingVehicleRowLeavesTheEventUnstamped() throws Exception {
        ddb.seedNoVehicleRow();
        handler.flatMap(canonicalJson("VEH-GONE"), NO_OP);

        assertEquals("event still written", 1, ddb.putItems.size());
        assertFalse(ddb.putItems.get(0).containsKey("fleetId"));
        assertEquals(1, ddb.gets.size());
    }

    // ── Property: GetItem fails → no attribute, event still written ───────────

    @Test
    public void failedLookupStillWritesTheEventUnstamped() throws Exception {
        ddb.seedGetItemError(new RuntimeException("DynamoDB temporarily unavailable"));
        handler.flatMap(canonicalJson("VEH-T-001"), NO_OP);

        assertEquals("event still written on GetItem failure", 1, ddb.putItems.size());
        assertFalse(ddb.putItems.get(0).containsKey("fleetId"));
    }

    // ── Property: cache spares a second GetItem for the same vehicle ──────────

    @Test
    public void secondEventForSameVehicleIsCached() throws Exception {
        ddb.seedVehicleFleet("FLEET-A");
        handler.flatMap(canonicalJson("VEH-T-001"), NO_OP);
        // Cooldown is 5 min for same (vehicle, event) in the handler; so change
        // the vehicleId OR disable the cooldown. Easier: a second vehicle that
        // also happens to be in FLEET-A would require a second GetItem — but
        // *same* vehicleId stays cached. Verify by invoking lookup directly.
        String fid = handler.lookupVehicleFleetId("VEH-T-001");
        assertEquals("FLEET-A", fid);
        // Only the first store called GetItem for this vehicle; the direct
        // lookup read from cache (no second GetItem).
        assertEquals("one GetItem for the same vehicle within TTL", 1, ddb.gets.size());
    }
}
