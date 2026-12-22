package com.cms.telemetry;

import org.junit.Before;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.ConditionalCheckFailedException;
import software.amazon.awssdk.services.dynamodb.model.GetItemRequest;
import software.amazon.awssdk.services.dynamodb.model.GetItemResponse;
import software.amazon.awssdk.services.dynamodb.model.PutItemRequest;
import software.amazon.awssdk.services.dynamodb.model.PutItemResponse;
import software.amazon.awssdk.services.dynamodb.model.ScanResponse;

import java.lang.reflect.Field;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.lang.reflect.Proxy;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;

import static org.junit.Assert.*;

/**
 * S6.1 (ADP spec 2026-10-04-cms-adp-convergence-stage2): a trip TripProcessor
 * creates carries fleetId equal to its vehicle row's fleetId at write time, and
 * no fleetId attribute at all when the row has none, an empty one, or is missing,
 * or the read fails (a GSI key cannot be an empty string). One GetItem by
 * vehicleId per trip created; the trip is never dropped.
 *
 * Run: cd modules/flink && mvn -o -q test -Dtest=TripProcessorFleetStampTest
 */
public class TripProcessorFleetStampTest {

    private static final String TRIPS = "cms-test-storage-trips";
    private TripProcessor.TripDynamoDBSink sink;
    private final List<GetItemRequest> gets = new ArrayList<>();
    private final List<Map<String, AttributeValue>> puts = new ArrayList<>();
    private final List<PutItemRequest> putRequests = new ArrayList<>();
    /** The trips table as stored, by tripId; a put is checked against it as DynamoDB would. */
    private final Map<String, Map<String, AttributeValue>> stored = new HashMap<>();
    /** Stamps a concurrent restamp writes just after each strongly consistent re-read of the trip. */
    private final List<String> restampAfterRead = new ArrayList<>();
    /** What GetItem on the vehicles table answers: an item, null for no item, or a thrown exception. */
    private Object vehicleAnswer;

    @Before
    public void setUp() throws Exception {
        sink = new TripProcessor.TripDynamoDBSink(TRIPS);
        setField("dynamoDbClient", proxy());
        setField("activeTrips", new ConcurrentHashMap<>());
        setField("tripConfig", TripProcessor.loadConfig());
        setField("canonicalTripDedup",
                java.util.Collections.synchronizedMap(new java.util.LinkedHashMap<String, Boolean>()));
    }

    private void setField(String name, Object value) throws Exception {
        Field f = TripProcessor.TripDynamoDBSink.class.getDeclaredField(name);
        f.setAccessible(true);
        f.set(sink, value);
    }

    private DynamoDbClient proxy() {
        return (DynamoDbClient) Proxy.newProxyInstance(
                DynamoDbClient.class.getClassLoader(), new Class[]{DynamoDbClient.class},
                (p, method, args) -> {
                    switch (method.getName()) {
                        case "getItem":
                            gets.add((GetItemRequest) args[0]);
                            if (((GetItemRequest) args[0]).tableName().equals(TRIPS)) {
                                Map<String, AttributeValue> row = stored.get(((GetItemRequest) args[0]).key().get("tripId").s());
                                GetItemResponse r = row == null ? GetItemResponse.builder().build()
                                        : GetItemResponse.builder().item(new HashMap<>(row)).build();
                                if (row != null && !restampAfterRead.isEmpty()) {
                                    row.put("fleetId", AttributeValue.builder().s(restampAfterRead.remove(0)).build());
                                }
                                return r;
                            }
                            if (vehicleAnswer instanceof RuntimeException) throw (RuntimeException) vehicleAnswer;
                            GetItemResponse.Builder b = GetItemResponse.builder();
                            if (vehicleAnswer != null) {
                                @SuppressWarnings("unchecked")
                                Map<String, AttributeValue> item = (Map<String, AttributeValue>) vehicleAnswer;
                                b.item(item);
                            }
                            return b.build();
                        case "putItem":
                            PutItemRequest req = (PutItemRequest) args[0];
                            putRequests.add(req);
                            String id = req.item().get("tripId").s();
                            Map<String, AttributeValue> row = stored.get(id);
                            if (!conditionHolds(req, row)) {
                                throw ConditionalCheckFailedException.builder().message("conditional request failed").build();
                            }
                            puts.add(new HashMap<>(req.item()));
                            stored.put(id, new HashMap<>(req.item()));
                            return PutItemResponse.builder().build();
                        case "scan":
                            return ScanResponse.builder().build();
                        case "serviceName":
                            return "dynamodb";
                        case "close":
                            return null;
                        default:
                            throw new UnsupportedOperationException(method.getName());
                    }
                });
    }

    private static boolean conditionHolds(PutItemRequest req, Map<String, AttributeValue> row) {
        String cond = req.conditionExpression();
        if (cond == null) return true;
        if (cond.equals("attribute_not_exists(tripId)")) return row == null;
        if (cond.equals("attribute_not_exists(fleetId)")) return row != null && !row.containsKey("fleetId");
        if (cond.equals("fleetId = :_read_fleet")) {
            return row != null && req.expressionAttributeValues().get(":_read_fleet").equals(row.get("fleetId"));
        }
        throw new AssertionError("unexpected condition " + cond);
    }

    private Map<String, AttributeValue> createTrip() throws Exception {
        TripProcessor.TelemetryData d = new TripProcessor.TelemetryData();
        d.vehicleId = "VEH-T-001";
        d.tripId = "TRIP-T-001";
        d.driverId = "DRV-T-001";  // skips the drivers-table lookup
        d.timestamp = 1_700_000_000_000L;
        Method m = TripProcessor.TripDynamoDBSink.class.getDeclaredMethod(
                "createOrUpdateTrip", TripProcessor.TelemetryData.class, Map.class);
        m.setAccessible(true);
        try {
            m.invoke(sink, d, null);
        } catch (InvocationTargetException e) {
            throw new AssertionError("createOrUpdateTrip threw", e.getCause());
        }
        assertEquals("the trip is created exactly once", 1, puts.size());
        assertEquals("TRIP-T-001", puts.get(0).get("tripId").s());
        return puts.get(0);
    }

    private static Map<String, AttributeValue> row(String fleetId) {
        Map<String, AttributeValue> item = new HashMap<>();
        if (fleetId != null) item.put("fleetId", AttributeValue.builder().s(fleetId).build());
        return item;
    }

    @Test
    public void stampsTheVehicleRowsFleet() throws Exception {
        vehicleAnswer = row("FLEET-A");
        Map<String, AttributeValue> trip = createTrip();
        assertTrue("the created trip carries fleetId", trip.containsKey("fleetId"));
        assertEquals("FLEET-A", trip.get("fleetId").s());
        assertEquals("one GetItem per trip created", 1, gets.size());
        assertEquals("cms-test-storage-vehicles", gets.get(0).tableName());
        assertEquals(Map.of("vehicleId", AttributeValue.builder().s("VEH-T-001").build()), gets.get(0).key());
        assertEquals("the vehicle row is read strongly consistent", Boolean.TRUE, gets.get(0).consistentRead());
    }

    @Test
    public void rowWithoutFleetIdLeavesTheTripUnstamped() throws Exception {
        vehicleAnswer = row(null);
        assertFalse(createTrip().containsKey("fleetId"));
    }

    @Test
    public void rowWithEmptyFleetIdLeavesTheTripUnstamped() throws Exception {
        vehicleAnswer = row("");
        assertFalse(createTrip().containsKey("fleetId"));
    }

    @Test
    public void missingVehicleRowLeavesTheTripUnstamped() throws Exception {
        vehicleAnswer = null;
        assertFalse(createTrip().containsKey("fleetId"));
        assertEquals(1, gets.size());
    }

    @Test
    public void failedLookupStillCreatesTheTripUnstamped() throws Exception {
        vehicleAnswer = new RuntimeException("simulated vehicles read failure");
        assertFalse(createTrip().containsKey("fleetId"));
    }

    // ── Later writes keep a restamp that landed after their read (review cycle 1 W1) ──

    private static Map<String, AttributeValue> activeTrip(String fleetId) {
        Map<String, AttributeValue> row = new HashMap<>();
        row.put("tripId", AttributeValue.builder().s("TRIP-T-001").build());
        row.put("vehicleId", AttributeValue.builder().s("VEH-T-001").build());
        row.put("status", AttributeValue.builder().s("ACTIVE").build());
        row.put("startTime", AttributeValue.builder().n("1700000000000").build());
        row.put("route", AttributeValue.builder().l(new ArrayList<>()).build());
        row.put("totalDistance", AttributeValue.builder().n("0.0").build());
        row.put("telemetryCount", AttributeValue.builder().n("0").build());
        row.put("maxSpeed", AttributeValue.builder().n("0.0").build());
        if (fleetId != null) row.put("fleetId", AttributeValue.builder().s(fleetId).build());
        return row;
    }

    private static TripProcessor.TelemetryData frame() {
        TripProcessor.TelemetryData d = new TripProcessor.TelemetryData();
        d.vehicleId = "VEH-T-001";
        d.tripId = "TRIP-T-001";
        d.timestamp = 1_700_000_060_000L;
        d.lat = 47.6;
        d.lng = -122.3;
        d.speed = 40.0;
        d.rawJson = "{}";
        return d;
    }

    /** Every re-read of the trip after a conflict must be strongly consistent (review cycle 2 W3). */
    private void assertTripRereadsConsistent(int expected) {
        List<GetItemRequest> rereads = new ArrayList<>();
        for (GetItemRequest g : gets) if (g.tableName().equals(TRIPS)) rereads.add(g);
        assertEquals(expected, rereads.size());
        for (GetItemRequest g : rereads) {
            assertEquals("a conflict re-read is strongly consistent", Boolean.TRUE, g.consistentRead());
            assertEquals("fleetId", g.projectionExpression());
        }
    }

    private void invoke(String method, Map<String, AttributeValue> readCopy) throws Exception {
        Method m = TripProcessor.TripDynamoDBSink.class.getDeclaredMethod(
                method, TripProcessor.TelemetryData.class, Map.class);
        m.setAccessible(true);
        try {
            m.invoke(sink, frame(), readCopy);
        } catch (InvocationTargetException e) {
            throw new AssertionError(method + " threw", e.getCause());
        }
    }

    @Test
    public void aRouteUpdateKeepsARestampThatLandedAfterItsRead() throws Exception {
        stored.put("TRIP-T-001", activeTrip("FLEET-B"));      // the move restamped it
        invoke("updateTripRoute", activeTrip("FLEET-A"));     // the frame read it before
        assertEquals("FLEET-B", stored.get("TRIP-T-001").get("fleetId").s());
        assertEquals("the frame's write still landed", 1, puts.size());
        assertEquals(2, putRequests.size());
        assertTripRereadsConsistent(1);
    }

    @Test
    public void aCompletionKeepsARestampThatLandedAfterItsRead() throws Exception {
        stored.put("TRIP-T-001", activeTrip("FLEET-B"));
        invoke("completeTrip", activeTrip("FLEET-A"));
        assertEquals("FLEET-B", stored.get("TRIP-T-001").get("fleetId").s());
        assertEquals("COMPLETED", stored.get("TRIP-T-001").get("status").s());
        assertTripRereadsConsistent(1);
    }

    @Test
    public void aRestampRemovingTheStampIsKeptToo() throws Exception {
        stored.put("TRIP-T-001", activeTrip(null));
        invoke("updateTripRoute", activeTrip("FLEET-A"));
        assertFalse(stored.get("TRIP-T-001").containsKey("fleetId"));
        assertEquals(1, puts.size());
    }

    @Test
    public void anUnstampedCopyIsWrittenOnlyIfTheTripIsStillUnstamped() throws Exception {
        stored.put("TRIP-T-001", activeTrip(null));
        invoke("updateTripRoute", activeTrip(null));
        assertEquals("attribute_not_exists(fleetId)", putRequests.get(0).conditionExpression());
        assertEquals(1, putRequests.size());
    }

    @Test
    public void afterTwoConflictsTheFrameIsWrittenWithTheStampReadLast() throws Exception {
        stored.put("TRIP-T-001", activeTrip("FLEET-B"));
        restampAfterRead.add("FLEET-C");                     // moves again after each re-read
        restampAfterRead.add("FLEET-D");
        invoke("updateTripRoute", activeTrip("FLEET-A"));
        assertEquals(3, putRequests.size());
        assertNull("the last write is unconditional", putRequests.get(2).conditionExpression());
        assertEquals("FLEET-C", stored.get("TRIP-T-001").get("fleetId").s());
        assertTripRereadsConsistent(2);
    }
}
