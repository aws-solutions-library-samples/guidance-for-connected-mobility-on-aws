package com.cms.telemetry;

import org.junit.Before;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.util.*;

import static org.junit.Assert.*;

/**
 * Fix Group 7 task 7F.1 (ADP spec 2026-10-04-cms-adp-convergence-stage2): a
 * safety event GeofenceProcessor stores on a boundary crossing carries
 * ``fleetId`` from its vehicle row, or no attribute at all when the row is
 * missing, has no (or an empty) fleetId, or the read fails. Mirrors
 * {@link SafetyProcessorFleetStampTest}.
 *
 * Scoped to {@code lookupVehicleFleetId} and the stamp-into-item wiring —
 * exercising the full {@code flatMap} would require constructing a geofence
 * cache and faking a crossing, which is already covered by production use
 * (and would duplicate {@link SafetyProcessorLocationFallbackTest}'s harness).
 *
 * Run: cd modules/flink && rm -rf target/surefire-reports && \
 *      mvn -o -q test -Dtest=GeofenceProcessorFleetStampTest
 */
public class GeofenceProcessorFleetStampTest {

    private static class CapturingDdb implements DynamoDbClient {
        final List<GetItemRequest> gets = new ArrayList<>();
        String vehicleFleetId;
        boolean vehicleRowAbsent;
        RuntimeException getItemError;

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

        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }

    private GeofenceProcessor.GeofenceEvaluator evaluator;
    private CapturingDdb ddb;

    @Before
    public void setUp() throws Exception {
        evaluator = new GeofenceProcessor.GeofenceEvaluator(
                "cms-test-storage-geofences",
                "cms-test-storage-safety-events",
                "us-west-2");
        ddb = new CapturingDdb();
        Field f = GeofenceProcessor.GeofenceEvaluator.class.getDeclaredField("ddb");
        f.setAccessible(true);
        f.set(evaluator, ddb);
        GeofenceProcessor.GeofenceEvaluator._resetVehicleFleetCacheForTests();
    }

    private String lookup(String vehicleId) throws Exception {
        Method m = GeofenceProcessor.GeofenceEvaluator.class.getDeclaredMethod(
                "lookupVehicleFleetId", String.class);
        m.setAccessible(true);
        return (String) m.invoke(evaluator, vehicleId);
    }

    @Test
    public void stampsTheVehicleRowsFleet() throws Exception {
        ddb.vehicleFleetId = "FLEET-G";
        ddb.vehicleRowAbsent = false;
        assertEquals("FLEET-G", lookup("VEH-G-001"));
        // One strongly-consistent GetItem on the vehicles table.
        assertEquals(1, ddb.gets.size());
        assertEquals("cms-test-storage-vehicles", ddb.gets.get(0).tableName());
        assertEquals(Boolean.TRUE, ddb.gets.get(0).consistentRead());
        assertEquals("fleetId", ddb.gets.get(0).projectionExpression());
    }

    @Test
    public void rowWithoutFleetIdReturnsNull() throws Exception {
        ddb.vehicleFleetId = null;
        ddb.vehicleRowAbsent = false;
        assertNull(lookup("VEH-G-001"));
    }

    @Test
    public void rowWithEmptyFleetIdReturnsNull() throws Exception {
        ddb.vehicleFleetId = "";
        ddb.vehicleRowAbsent = false;
        assertNull(lookup("VEH-G-001"));
    }

    @Test
    public void missingRowReturnsNull() throws Exception {
        ddb.vehicleRowAbsent = true;
        assertNull(lookup("VEH-GONE"));
    }

    @Test
    public void failedLookupReturnsNullAndCachesIt() throws Exception {
        ddb.getItemError = new RuntimeException("DDB temporarily unavailable");
        assertNull(lookup("VEH-G-001"));
        // Within the TTL, a repeat lookup is cached — no second GetItem.
        ddb.getItemError = null;
        ddb.vehicleFleetId = "FLEET-G";
        ddb.vehicleRowAbsent = false;
        assertNull("the error result is cached (TTL 60 s)", lookup("VEH-G-001"));
        assertEquals("one GetItem for repeated lookups within TTL", 1, ddb.gets.size());
    }

    @Test
    public void nullOrEmptyVehicleIdDoesNotHitDdb() throws Exception {
        assertNull(lookup(null));
        assertNull(lookup(""));
        assertEquals("no GetItem for a bad vehicleId", 0, ddb.gets.size());
    }

    // ── Handler-level: generateViolationEvent writes an item carrying fleetId ──
    //
    // Review FG7 cycle 1 W1: isolate-lookup tests pass against a mutant that
    // removes ``item.put("fleetId", ...)`` from generateViolationEvent. Exercise
    // the private writer directly through reflection so the stamp-into-item
    // wiring is pinned.

    private static class WritingCapturingDdb implements DynamoDbClient {
        final List<Map<String, AttributeValue>> putItems = new ArrayList<>();
        String vehicleFleetId;
        boolean vehicleRowAbsent;

        @Override public PutItemResponse putItem(PutItemRequest req) {
            putItems.add(new HashMap<>(req.item()));
            return PutItemResponse.builder().build();
        }

        @Override public GetItemResponse getItem(GetItemRequest req) {
            if (vehicleRowAbsent) return GetItemResponse.builder().build();
            Map<String, AttributeValue> row = new HashMap<>();
            if (vehicleFleetId != null) {
                row.put("fleetId", AttributeValue.builder().s(vehicleFleetId).build());
            }
            return GetItemResponse.builder().item(row).build();
        }

        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }

    @Test
    public void generateViolationEventWritesFleetStampOnTheSafetyItem() throws Exception {
        WritingCapturingDdb writing = new WritingCapturingDdb();
        writing.vehicleFleetId = "FLEET-G";
        writing.vehicleRowAbsent = false;
        Field f = GeofenceProcessor.GeofenceEvaluator.class.getDeclaredField("ddb");
        f.setAccessible(true);
        f.set(evaluator, writing);

        // Invoke private generateViolationEvent(vehicleId, geofenceId, name,
        //                                       lat, lng, distance, radius, direction, json).
        Method m = GeofenceProcessor.GeofenceEvaluator.class.getDeclaredMethod(
                "generateViolationEvent",
                String.class, String.class, String.class,
                double.class, double.class, double.class, double.class,
                String.class, String.class);
        m.setAccessible(true);
        m.invoke(evaluator, "VEH-G-001", "GF-1", "Boundary 1",
                37.0, -122.0, 5.0, 2.5, "EXIT",
                "{\"vehicleId\":\"VEH-G-001\",\"timestamp\":1749067957000}");

        assertEquals("one safety event written", 1, writing.putItems.size());
        Map<String, AttributeValue> item = writing.putItems.get(0);
        // Assert containsKey BEFORE reading .s() so the drop-the-stamp mutant
        // fails on the assertion, not an NPE.
        assertTrue("the geofence event carries fleetId", item.containsKey("fleetId"));
        assertEquals("FLEET-G", item.get("fleetId").s());
    }

    @Test
    public void generateViolationEventOmitsFleetIdWhenRowHasNone() throws Exception {
        WritingCapturingDdb writing = new WritingCapturingDdb();
        writing.vehicleFleetId = null;
        writing.vehicleRowAbsent = false;
        Field f = GeofenceProcessor.GeofenceEvaluator.class.getDeclaredField("ddb");
        f.setAccessible(true);
        f.set(evaluator, writing);
        GeofenceProcessor.GeofenceEvaluator._resetVehicleFleetCacheForTests();

        Method m = GeofenceProcessor.GeofenceEvaluator.class.getDeclaredMethod(
                "generateViolationEvent",
                String.class, String.class, String.class,
                double.class, double.class, double.class, double.class,
                String.class, String.class);
        m.setAccessible(true);
        m.invoke(evaluator, "VEH-G-002", "GF-1", "Boundary 1",
                37.0, -122.0, 5.0, 2.5, "ENTER",
                "{\"vehicleId\":\"VEH-G-002\",\"timestamp\":1749067957000}");

        assertEquals(1, writing.putItems.size());
        assertFalse("no fleetId on the item when the row has none",
                writing.putItems.get(0).containsKey("fleetId"));
    }
}
