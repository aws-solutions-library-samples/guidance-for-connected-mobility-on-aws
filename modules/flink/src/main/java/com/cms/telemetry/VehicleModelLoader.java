package com.cms.telemetry;

import org.apache.logging.log4j.LogManager;
import org.apache.logging.log4j.Logger;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;
import software.amazon.awssdk.services.s3.S3Client;
import software.amazon.awssdk.services.s3.model.GetObjectRequest;
import software.amazon.awssdk.services.s3.model.NoSuchKeyException;
import software.amazon.awssdk.services.s3.model.S3Exception;

import java.util.*;

/**
 * AWS implementation of {@link PerCarManifestResolver.Store} (spec
 * 2026-12-01-fwe-per-model-manifests D2/D3).
 *
 * <p>{@code object()}: returns null for {@code NoSuchKeyException} AND for
 * {@code S3Exception} with status 403 (no s3:ListBucket on the role); rethrows
 * (or wraps) for any other error status (e.g. 500).
 */
final class VehicleModelLoader implements PerCarManifestResolver.Store {

    private static final Logger LOG = LogManager.getLogger(VehicleModelLoader.class);

    private final DynamoDbClient ddb;
    private final S3Client s3;
    private final String vehiclesTable;
    private final String modelManifestTable;
    private final String decoderManifestTable;
    private final String bucket;

    VehicleModelLoader(DynamoDbClient ddb, S3Client s3,
                       String vehiclesTable, String modelManifestTable,
                       String decoderManifestTable, String bucket) {
        this.ddb                  = ddb;
        this.s3                   = s3;
        this.vehiclesTable        = vehiclesTable;
        this.modelManifestTable   = modelManifestTable;
        this.decoderManifestTable = decoderManifestTable;
        this.bucket               = bucket;
    }

    @Override
    public Map<String, AttributeValue> vehicle(String vin) {
        GetItemResponse resp = ddb.getItem(GetItemRequest.builder()
                .tableName(vehiclesTable)
                .key(Collections.singletonMap("vehicleId", AttributeValue.fromS(vin)))
                .build());
        Map<String, AttributeValue> item = resp.item();
        return (item != null && !item.isEmpty()) ? item : null;
    }

    @Override
    public List<Map<String, AttributeValue>> modelRows() {
        List<Map<String, AttributeValue>> rows = new ArrayList<>();
        Map<String, AttributeValue> startKey = null;
        do {
            ScanRequest.Builder req = ScanRequest.builder().tableName(modelManifestTable);
            if (startKey != null) req.exclusiveStartKey(startKey);
            ScanResponse resp = ddb.scan(req.build());
            rows.addAll(resp.items());
            startKey = (resp.hasLastEvaluatedKey() && !resp.lastEvaluatedKey().isEmpty())
                    ? resp.lastEvaluatedKey() : null;
        } while (startKey != null);
        return rows;
    }

    @Override
    public Map<String, AttributeValue> pointer(String baseName) {
        Map<String, AttributeValue> key = new LinkedHashMap<>();
        key.put("pk", AttributeValue.fromS("DECODER#" + baseName + "#1"));
        key.put("sk", AttributeValue.fromS("CURRENT_BUILD"));
        GetItemResponse resp = ddb.getItem(GetItemRequest.builder()
                .tableName(decoderManifestTable)
                .key(key)
                .build());
        Map<String, AttributeValue> item = resp.item();
        return (item != null && !item.isEmpty()) ? item : null;
    }

    @Override
    public byte[] object(String s3Key) {
        try {
            return s3.getObjectAsBytes(GetObjectRequest.builder()
                    .bucket(bucket)
                    .key(s3Key)
                    .build()).asByteArray();
        } catch (NoSuchKeyException e) {
            return null;
        } catch (S3Exception e) {
            if (e.statusCode() == 403) {
                LOG.warn("S3 AccessDenied (403) for key={}", s3Key);
                return null;
            }
            throw e;
        }
    }
}
