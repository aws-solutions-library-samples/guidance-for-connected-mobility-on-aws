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
 * A safety event names its trip's driver when the telemetry carries none.
 *
 * issues/2026-10-19-safety-alerts-unknown-top-driver: FleetWise telemetry has no
 * driverId, so every FWE safety event was written driverless and the Safety alerts
 * screen ranked it under "Unknown". TripProcessor stamps the trip with the vehicle's
 * assigned driver; SafetyProcessor now copies it from the trip row.
 */
public class SafetyProcessorDriverStampTest {

    private static final String TRIPS = "cms-test-storage-trips";
    private static final Collector<String> NO_OP = new Collector<String>() {
        @Override public void collect(String record) {}
        @Override public void close() {}
    };

    private static class FakeDdb implements DynamoDbClient {
        final List<Map<String, AttributeValue>> putItems = new ArrayList<>();
        final List<GetItemRequest> tripGets = new ArrayList<>();
        final Map<String, String> tripDriver = new HashMap<>(); // tripId -> driverId
        RuntimeException tripGetError;

        @Override public PutItemResponse putItem(PutItemRequest req) {
            putItems.add(new HashMap<>(req.item()));
            return PutItemResponse.builder().build();
        }

        @Override public GetItemResponse getItem(GetItemRequest req) {
            if (!TRIPS.equals(req.tableName())) {
                return GetItemResponse.builder().build(); // vehicles table: no row
            }
            tripGets.add(req);
            if (tripGetError != null) throw tripGetError;
            String tripId = req.key().get("tripId").s();
            if (!tripDriver.containsKey(tripId)) return GetItemResponse.builder().build();
            Map<String, AttributeValue> row = new HashMap<>();
            String d = tripDriver.get(tripId);
            if (d != null) row.put("driverId", AttributeValue.builder().s(d).build());
            return GetItemResponse.builder().item(row).build();
        }

        @Override public ScanResponse scan(ScanRequest req) {
            return ScanResponse.builder().items(Collections.emptyList()).build();
        }

        @Override public QueryResponse query(QueryRequest req) {
            return QueryResponse.builder().items(Collections.emptyList()).build();
        }

        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }

    private SafetyProcessor.CatalogDrivenSafetyHandler handler;
    private FakeDdb ddb;

    @Before
    public void setUp() throws Exception {
        ddb = new FakeDdb();
        handler = new SafetyProcessor.CatalogDrivenSafetyHandler(
                "cms-test-storage-safety-events", "t-catalog", "t-signal", "us-west-2", TRIPS);
        inject("ddb", ddb);
        inject("cooldowns", new HashMap<String, Long>());
        inject("schemeToRule", new HashMap<>());
        inject("rules", Collections.singletonList(rule()));
        inject("lastCatalogLoad", System.currentTimeMillis() + 600_000L);
        inject("processedCount", 0L);
        inject("eventsGenerated", 0L);
        for (String f : new String[]{"TRIP_CACHE", "LAST_FIX_CACHE"}) {
            Field fld = SafetyProcessor.CatalogDrivenSafetyHandler.class.getDeclaredField(f);
            fld.setAccessible(true);
            ((Map<?, ?>) fld.get(null)).clear();
        }
        SafetyProcessor.CatalogDrivenSafetyHandler._resetVehicleFleetCacheForTests();
        SafetyProcessor.CatalogDrivenSafetyHandler._resetTripDriverCacheForTests();
    }

    private void inject(String name, Object value) throws Exception {
        Field f = SafetyProcessor.CatalogDrivenSafetyHandler.class.getDeclaredField(name);
        f.setAccessible(true);
        f.set(handler, value);
    }

    private static SafetyProcessor.EventRule rule() {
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

    private static String json(String vehicleId, String tripId, String driverId, long ts) {
        return "{\"vehicleId\":\"" + vehicleId + "\",\"timestamp\":" + ts
                + (tripId != null ? ",\"tripId\":\"" + tripId + "\"" : "")
                + (driverId != null ? ",\"driverId\":\"" + driverId + "\"" : "")
                + ",\"cms_event_type\":\"cms.harsh_acceleration\",\"lat\":37.0,\"lng\":-122.0}";
    }

    private String driverOf(int i) {
        AttributeValue v = ddb.putItems.get(i).get("driverId");
        return v == null ? null : v.s();
    }

    @Test
    public void fweEventTakesTheTripsDriver() throws Exception {
        ddb.tripDriver.put("TRIP-1", "DRV-MRDN-0015");
        handler.flatMap(json("MRDN0000000000015", "TRIP-1", null, 1749067957000L), NO_OP);
        assertEquals(1, ddb.putItems.size());
        assertEquals("DRV-MRDN-0015", driverOf(0));
    }

    @Test
    public void telemetryDriverWinsAndNoTripReadIsMade() throws Exception {
        ddb.tripDriver.put("TRIP-1", "DRV-OTHER");
        handler.flatMap(json("VEH-1", "TRIP-1", "DRV-FROM-TELEMETRY", 1749067957000L), NO_OP);
        assertEquals("DRV-FROM-TELEMETRY", driverOf(0));
        assertTrue(ddb.tripGets.isEmpty());
    }

    @Test
    public void noTripMeansNoDriverAndNoRead() throws Exception {
        handler.flatMap(json("VEH-1", null, null, 1749067957000L), NO_OP);
        assertEquals(1, ddb.putItems.size());
        assertNull(driverOf(0));
        assertTrue(ddb.tripGets.isEmpty());
    }

    @Test
    public void tripWithoutDriverWritesTheEventDriverless() throws Exception {
        ddb.tripDriver.put("TRIP-1", null);
        handler.flatMap(json("VEH-1", "TRIP-1", null, 1749067957000L), NO_OP);
        assertEquals(1, ddb.putItems.size());
        assertNull(driverOf(0));
    }

    @Test
    public void failedTripReadStillWritesTheEvent() throws Exception {
        ddb.tripGetError = new RuntimeException("throttled");
        handler.flatMap(json("VEH-1", "TRIP-1", null, 1749067957000L), NO_OP);
        assertEquals(1, ddb.putItems.size());
        assertNull(driverOf(0));
    }

    @Test
    public void lookupReadsTheTripsTableByTripIdAndCachesHits() throws Exception {
        ddb.tripDriver.put("TRIP-1", "DRV-1");
        assertEquals("DRV-1", handler.lookupTripDriverId("TRIP-1"));
        assertEquals("DRV-1", handler.lookupTripDriverId("TRIP-1"));
        assertEquals(1, ddb.tripGets.size());
        GetItemRequest g = ddb.tripGets.get(0);
        assertEquals(TRIPS, g.tableName());
        assertEquals("driverId", g.projectionExpression());
    }

    @Test
    public void aMissIsRetriedNotCached() throws Exception {
        assertNull(handler.lookupTripDriverId("TRIP-2"));
        ddb.tripDriver.put("TRIP-2", "DRV-2");
        assertEquals("DRV-2", handler.lookupTripDriverId("TRIP-2"));
    }
}
