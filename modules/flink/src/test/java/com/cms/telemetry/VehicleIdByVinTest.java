package com.cms.telemetry;

import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.QueryRequest;
import software.amazon.awssdk.services.dynamodb.model.QueryResponse;

import java.lang.reflect.Proxy;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;

import static org.junit.Assert.*;

/**
 * issues/2026-10-19-flink-vin-resolve-one-scan-page/: the VIN lookup must use the vin-index
 * (any other call, e.g. a one-page Scan, fails the fake) and must not invent an id on a miss.
 */
public class VehicleIdByVinTest {

    private static final String TABLE = "cms-staging-storage-vehicles";

    /** Fake whose vin-index maps VIN -> pages of items. Any non-Query call throws. */
    private static DynamoDbClient fake(Map<String, List<List<Map<String, AttributeValue>>>> index,
                                       List<QueryRequest> seen) {
        return (DynamoDbClient) Proxy.newProxyInstance(
                DynamoDbClient.class.getClassLoader(), new Class<?>[]{DynamoDbClient.class},
                (p, m, args) -> {
                    if (m.getName().equals("close") || m.getName().equals("serviceName")) return null;
                    if (!m.getName().equals("query") || !(args[0] instanceof QueryRequest)) {
                        throw new UnsupportedOperationException(m.getName());
                    }
                    QueryRequest q = (QueryRequest) args[0];
                    seen.add(q);
                    assertEquals(TABLE, q.tableName());
                    assertEquals("vin-index", q.indexName());
                    assertEquals("vin = :v", q.keyConditionExpression());
                    String vin = q.expressionAttributeValues().get(":v").s();
                    List<List<Map<String, AttributeValue>>> pages = index.getOrDefault(vin, List.of(List.of()));
                    int page = q.hasExclusiveStartKey() ? Integer.parseInt(q.exclusiveStartKey().get("p").n()) : 0;
                    QueryResponse.Builder r = QueryResponse.builder().items(pages.get(page));
                    if (page + 1 < pages.size()) {
                        r.lastEvaluatedKey(Map.of("p", AttributeValue.builder().n(String.valueOf(page + 1)).build()));
                    }
                    return r.build();
                });
    }

    private static Map<String, AttributeValue> row(String vid, String vin) {
        return Map.of("vehicleId", AttributeValue.builder().s(vid).build(),
                      "vin", AttributeValue.builder().s(vin).build());
    }

    @Test
    public void resolvesVinThroughTheIndex() {
        List<QueryRequest> seen = new ArrayList<>();
        DynamoDbClient c = fake(Map.of("MRDN0000000000015",
                List.of(List.of(row("VEH-MRDN-0015", "MRDN0000000000015")))), seen);
        assertEquals("VEH-MRDN-0015", VehicleIdByVin.lookup(c, TABLE, "MRDN0000000000015"));
        assertEquals(1, seen.size());
    }

    @Test
    public void followsLastEvaluatedKey() {
        List<QueryRequest> seen = new ArrayList<>();
        DynamoDbClient c = fake(Map.of("V1",
                List.of(List.of(), List.of(row("VEH-1", "V1")))), seen);
        assertEquals("VEH-1", VehicleIdByVin.lookup(c, TABLE, "V1"));
        assertEquals(2, seen.size());
    }

    @Test
    public void missIsNullNotTheVin() {
        DynamoDbClient c = fake(Map.of(), new ArrayList<>());
        assertNull(VehicleIdByVin.lookup(c, TABLE, "UNKNOWNVIN0000001"));
    }

    @Test
    public void failureIsNull() {
        DynamoDbClient c = (DynamoDbClient) Proxy.newProxyInstance(
                DynamoDbClient.class.getClassLoader(), new Class<?>[]{DynamoDbClient.class},
                (p, m, a) -> { throw new RuntimeException("throttled"); });
        assertNull(VehicleIdByVin.lookup(c, TABLE, "MRDN0000000000015"));
    }

    @Test
    public void processorDoesNotCacheTheVinFallback() throws Exception {
        // A miss (vehicle row not visible yet, or a throttled lookup) must not pin the VIN as
        // the vehicleId: the next frame retries. This behaviour is now in DdbVehicleIdResolver
        // (spec F7.1b W3: FWTelemetryProcessor.resolveVehicleId removed, delegate used).
        // Test via the resolver injected into FWTelemetryProcessor.
        Map<String, List<List<Map<String, AttributeValue>>>> index = new java.util.HashMap<>();
        DynamoDbClient c = fake(index, new ArrayList<>());

        com.cms.fwedecode.DdbVehicleIdResolver resolver =
                new com.cms.fwedecode.DdbVehicleIdResolver(c, TABLE);
        String vin = "CACHETESTVIN00001";

        // First call: VIN not in index → falls back to the VIN itself.
        assertEquals(vin, resolver.resolve(vin));

        // Add the vehicle row — resolver must retry (not use a cached fallback).
        index.put(vin, List.of(List.of(row("VEH-CACHE-1", vin))));
        assertEquals("VEH-CACHE-1", resolver.resolve(vin));
    }

    @Test
    public void blankVinDoesNoCall() {
        List<QueryRequest> seen = new ArrayList<>();
        assertNull(VehicleIdByVin.lookup(fake(Map.of(), seen), TABLE, ""));
        assertTrue(seen.isEmpty());
    }
}
