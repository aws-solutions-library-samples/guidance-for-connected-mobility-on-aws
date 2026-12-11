package com.cms.telemetry;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.QueryRequest;
import software.amazon.awssdk.services.dynamodb.model.QueryResponse;

import java.util.Map;

/**
 * Resolves a VIN to the CMS vehicleId through the vehicles table's {@code vin-index}.
 *
 * <p>Replaces a one-page {@code Scan(filter vin = :v)}: on a 4,250-row table one Scan page
 * covers ~1,500 rows, so VINs on later pages were never found and their trips were keyed by
 * VIN (issues/2026-10-19-flink-vin-resolve-one-scan-page/). A Query on the index reads only
 * that VIN's partition.
 */
public final class VehicleIdByVin {
    private static final Logger LOG = LoggerFactory.getLogger(VehicleIdByVin.class);
    static final String VIN_INDEX = "vin-index";

    private VehicleIdByVin() {}

    /**
     * @return the vehicleId, or {@code null} when the VIN has no vehicle row or the lookup
     *     failed. Callers must not cache {@code null}: a later frame should retry.
     */
    public static String lookup(DynamoDbClient client, String vehiclesTable, String vin) {
        if (client == null || vin == null || vin.isEmpty()) return null;
        try {
            Map<String, AttributeValue> startKey = null;
            do {
                QueryRequest.Builder req = QueryRequest.builder()
                        .tableName(vehiclesTable)
                        .indexName(VIN_INDEX)
                        .keyConditionExpression("vin = :v")
                        .expressionAttributeValues(Map.of(":v", AttributeValue.builder().s(vin).build()));
                if (startKey != null) req.exclusiveStartKey(startKey);
                QueryResponse resp = client.query(req.build());
                for (Map<String, AttributeValue> item : resp.items()) {
                    AttributeValue vid = item.get("vehicleId");
                    if (vid != null && vid.s() != null && !vid.s().isEmpty()) return vid.s();
                }
                startKey = resp.hasLastEvaluatedKey() && !resp.lastEvaluatedKey().isEmpty()
                        ? resp.lastEvaluatedKey() : null;
            } while (startKey != null);
        } catch (Exception e) {
            LOG.warn("VIN resolve failed for {}: {}", vin, e.toString());
        }
        return null;
    }
}
