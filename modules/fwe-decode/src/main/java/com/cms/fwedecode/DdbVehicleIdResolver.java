package com.cms.fwedecode;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.QueryRequest;
import software.amazon.awssdk.services.dynamodb.model.QueryResponse;

import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;

/**
 * DDB-backed {@link VehicleIdResolver}.
 *
 * <p>Queries the vehicles table's {@code vin-index} to convert a raw VIN to
 * the CMS internal vehicleId.  On lookup failure returns the VIN unchanged so
 * the caller is never blocked.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T4.1
 */
public final class DdbVehicleIdResolver implements VehicleIdResolver {

    private static final Logger LOG = LoggerFactory.getLogger(DdbVehicleIdResolver.class);
    private static final String VIN_INDEX = "vin-index";

    private final DynamoDbClient ddb;
    private final String vehiclesTable;

    // VINs whose vehicleId was successfully resolved are cached forever (a VIN
    // never maps to two different vehicleIds within a deployment).
    // Not cached on failure so a later frame retries.
    private final ConcurrentHashMap<String, String> cache = new ConcurrentHashMap<>();

    public DdbVehicleIdResolver(DynamoDbClient ddb, String vehiclesTable) {
        this.ddb = ddb;
        this.vehiclesTable = vehiclesTable;
    }

    @Override
    public String resolve(String vin) {
        if (vin == null || vin.isEmpty()) return vin;
        String cached = cache.get(vin);
        if (cached != null) return cached;

        try {
            Map<String, AttributeValue> startKey = null;
            do {
                QueryRequest.Builder req = QueryRequest.builder()
                        .tableName(vehiclesTable)
                        .indexName(VIN_INDEX)
                        .keyConditionExpression("vin = :v")
                        .expressionAttributeValues(
                                Map.of(":v", AttributeValue.builder().s(vin).build()));
                if (startKey != null) req.exclusiveStartKey(startKey);
                QueryResponse resp = ddb.query(req.build());
                for (Map<String, AttributeValue> item : resp.items()) {
                    AttributeValue vid = item.get("vehicleId");
                    if (vid != null && vid.s() != null && !vid.s().isEmpty()) {
                        cache.put(vin, vid.s());
                        return vid.s();
                    }
                }
                startKey = resp.hasLastEvaluatedKey() && !resp.lastEvaluatedKey().isEmpty()
                        ? resp.lastEvaluatedKey() : null;
            } while (startKey != null);
        } catch (Exception e) {
            LOG.warn("VIN resolve failed for {}: {}", LogSanitizer.sanitize(vin), LogSanitizer.sanitize(e.toString()));
        }
        // Fall back to VIN so the caller is never blocked.
        return vin;
    }
}
