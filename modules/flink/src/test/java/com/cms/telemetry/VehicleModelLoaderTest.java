package com.cms.telemetry;

import org.junit.Test;
import software.amazon.awssdk.awscore.exception.AwsErrorDetails;
import software.amazon.awssdk.core.ResponseBytes;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;
import software.amazon.awssdk.services.s3.S3Client;
import software.amazon.awssdk.services.s3.model.GetObjectRequest;
import software.amazon.awssdk.services.s3.model.GetObjectResponse;
import software.amazon.awssdk.services.s3.model.NoSuchKeyException;
import software.amazon.awssdk.services.s3.model.S3Exception;

import java.lang.reflect.InvocationHandler;
import java.lang.reflect.Method;
import java.lang.reflect.Proxy;
import java.util.*;

import static org.junit.Assert.*;

/**
 * Red-phase tests for {@link VehicleModelLoader}.
 *
 * <p>Tests that assert on return values or DDB call details FAIL against the stub
 * (which returns null/empty without calling DDB or S3).  The two null-return tests
 * for NoSuchKey and 403 pass against the stub (stub also returns null) and are
 * retained to pin the boundary once implemented.
 */
public class VehicleModelLoaderTest {

    private static final String VEHICLES_TABLE        = "cms-staging-storage-vehicles";
    private static final String MODEL_MANIFEST_TABLE  = "cms-staging-storage-model-manifests";
    private static final String DECODER_MANIFEST_TABLE = "cms-staging-storage-decoder-manifests";
    private static final String BUCKET                = "cms-staging-fwe-manifests";

    // ─────────────────────────────────────────────────────────────────────────
    // Fake DynamoDB – records getItem and scan calls; returns pre-configured results.
    // ─────────────────────────────────────────────────────────────────────────

    static class FakeDdb implements DynamoDbClient {
        final List<GetItemRequest> getItemCalls = new ArrayList<>();
        final List<ScanRequest>    scanCalls    = new ArrayList<>();

        /** Key = "table:pkAttr=pkVal[/skAttr=skVal]", value = item (non-null = found). */
        final Map<String, Map<String, AttributeValue>> getItemResults = new HashMap<>();

        /** Pages returned in order; each call advances one page. */
        List<List<Map<String, AttributeValue>>> scanPages = new ArrayList<>();
        private int scanPageIdx = 0;

        @Override
        public GetItemResponse getItem(GetItemRequest req) {
            getItemCalls.add(req);
            String tableKey = tableKeyForGetItem(req);
            Map<String, AttributeValue> item = getItemResults.get(tableKey);
            GetItemResponse.Builder b = GetItemResponse.builder();
            if (item != null) b.item(item);
            return b.build();
        }

        @Override
        public ScanResponse scan(ScanRequest req) {
            scanCalls.add(req);
            List<Map<String, AttributeValue>> page =
                    (scanPageIdx < scanPages.size()) ? scanPages.get(scanPageIdx++) : Collections.emptyList();
            boolean hasMore = scanPageIdx < scanPages.size();
            ScanResponse.Builder b = ScanResponse.builder().items(page);
            if (hasMore && !page.isEmpty()) {
                // use the last item of this page as the LastEvaluatedKey sentinel
                b.lastEvaluatedKey(page.get(page.size() - 1));
            }
            return b.build();
        }

        /** Build a lookup key from table name and GetItem key map. */
        static String tableKeyForGetItem(GetItemRequest req) {
            StringBuilder sb = new StringBuilder(req.tableName()).append(":");
            req.key().entrySet().stream()
               .sorted(Map.Entry.comparingByKey())
               .forEach(e -> {
                   sb.append(e.getKey()).append("=");
                   AttributeValue av = e.getValue();
                   sb.append(av.s() != null ? av.s() : av.n()).append("/");
               });
            return sb.toString();
        }

        /** Register a getItem result for a table + key map. */
        void putItem(String table, Map<String, AttributeValue> key,
                     Map<String, AttributeValue> item) {
            GetItemRequest stub = GetItemRequest.builder().tableName(table).key(key).build();
            getItemResults.put(tableKeyForGetItem(stub), item);
        }

        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Fake S3 – Proxy over the S3Client interface.
    // Intercepted methods: getObjectAsBytes (string key → bytes or exception),
    // serviceName, close.  All other calls throw UnsupportedOperationException.
    // ─────────────────────────────────────────────────────────────────────────

    /**
     * Builds an S3Client proxy.
     * <ul>
     *   <li>If {@code responses} maps a key to {@code byte[]}, returns those bytes.</li>
     *   <li>If mapped to a {@link RuntimeException}, throws it.</li>
     *   <li>If a key is absent, throws {@link NoSuchKeyException}.</li>
     * </ul>
     */
    static S3Client fakeS3(Map<String, Object> responses) {
        InvocationHandler handler = (proxy, method, args) -> {
            String name = method.getName();
            if ("serviceName".equals(name)) return "s3";
            if ("close".equals(name)) return null;

            // getObjectAsBytes(GetObjectRequest) — the method VehicleModelLoader calls
            if ("getObjectAsBytes".equals(name) && args != null && args.length == 1) {
                GetObjectRequest req = (GetObjectRequest) args[0];
                String key = req.key();
                Object resp = responses.get(key);
                if (resp instanceof RuntimeException) throw (RuntimeException) resp;
                if (resp instanceof byte[]) {
                    return ResponseBytes.fromByteArray(
                            GetObjectResponse.builder().build(), (byte[]) resp);
                }
                // key absent → NoSuchKey
                throw NoSuchKeyException.builder().build();
            }
            throw new UnsupportedOperationException("FakeS3 does not implement " + name);
        };
        return (S3Client) Proxy.newProxyInstance(
                S3Client.class.getClassLoader(),
                new Class[]{S3Client.class},
                handler);
    }

    private static S3Exception s3Ex(int status) {
        return (S3Exception) S3Exception.builder()
                .statusCode(status)
                .awsErrorDetails(AwsErrorDetails.builder()
                        .errorCode(status == 403 ? "AccessDenied" : "InternalError")
                        .build())
                .build();
    }

    // ─────────────────────────────────────────────────────────────────────────
    // object() — S3 get
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void object_returnsNull_forNoSuchKey() {
        // absent key → NoSuchKeyException → null (passes against stub too)
        S3Client s3 = fakeS3(Collections.emptyMap()); // every key absent
        VehicleModelLoader loader = new VehicleModelLoader(
                new FakeDdb(), s3,
                VEHICLES_TABLE, MODEL_MANIFEST_TABLE, DECODER_MANIFEST_TABLE, BUCKET);

        assertNull("NoSuchKeyException must map to null", loader.object("absent/key"));
    }

    @Test
    public void object_returnsNull_for403() {
        // 403 Access Denied → null (passes against stub too; pins the 403-to-null rule)
        Map<String, Object> resp = Collections.singletonMap("forbidden/key", s3Ex(403));
        VehicleModelLoader loader = new VehicleModelLoader(
                new FakeDdb(), fakeS3(resp),
                VEHICLES_TABLE, MODEL_MANIFEST_TABLE, DECODER_MANIFEST_TABLE, BUCKET);

        assertNull("S3Exception 403 must map to null", loader.object("forbidden/key"));
    }

    @Test
    public void object_rethrows_for500() {
        // 500 internal error → rethrow (or wrap); FAILS against stub (stub returns null)
        Map<String, Object> resp = Collections.singletonMap("broken/key", s3Ex(500));
        VehicleModelLoader loader = new VehicleModelLoader(
                new FakeDdb(), fakeS3(resp),
                VEHICLES_TABLE, MODEL_MANIFEST_TABLE, DECODER_MANIFEST_TABLE, BUCKET);

        try {
            byte[] result = loader.object("broken/key");
            fail("Expected RuntimeException for status 500, but object() returned: "
                    + Arrays.toString(result));
        } catch (RuntimeException e) {
            // expected — 500 must not be swallowed; stub returns null so fail() fires above
        }
    }

    @Test
    public void object_returnsBytes_forPresentKey() {
        // present key → bytes; FAILS against stub (stub returns null)
        byte[] data = new byte[]{1, 2, 3, 4};
        Map<String, Object> resp = Collections.singletonMap("fwe-manifests/azimuth/abc.bin", data);
        VehicleModelLoader loader = new VehicleModelLoader(
                new FakeDdb(), fakeS3(resp),
                VEHICLES_TABLE, MODEL_MANIFEST_TABLE, DECODER_MANIFEST_TABLE, BUCKET);

        byte[] result = loader.object("fwe-manifests/azimuth/abc.bin");
        assertNotNull("bytes must be returned for a present S3 key", result);
        assertArrayEquals("returned bytes must match the object content", data, result);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // pointer() — GetItem on decoder-manifest table
    //   pk = DECODER#{baseName}#1, sk = CURRENT_BUILD
    //   FAILS against stub (stub returns null without calling DDB)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void pointer_issuesGetItemWithCorrectKey() {
        FakeDdb ddb = new FakeDdb();
        Map<String, AttributeValue> key = new LinkedHashMap<>();
        key.put("pk", AttributeValue.fromS("DECODER#base1#1"));
        key.put("sk", AttributeValue.fromS("CURRENT_BUILD"));
        Map<String, AttributeValue> pointerItem = new LinkedHashMap<>(key);
        pointerItem.put("syncId", AttributeValue.fromS("v1"));
        ddb.putItem(DECODER_MANIFEST_TABLE, key, pointerItem);

        VehicleModelLoader loader = new VehicleModelLoader(
                ddb, fakeS3(Collections.emptyMap()),
                VEHICLES_TABLE, MODEL_MANIFEST_TABLE, DECODER_MANIFEST_TABLE, BUCKET);

        Map<String, AttributeValue> result = loader.pointer("base1");

        assertEquals("exactly one GetItem call", 1, ddb.getItemCalls.size());
        GetItemRequest call = ddb.getItemCalls.get(0);
        assertEquals("GetItem must target the decoder-manifest table",
                DECODER_MANIFEST_TABLE, call.tableName());
        assertEquals("pk must be DECODER#base1#1",
                "DECODER#base1#1", call.key().get("pk").s());
        assertEquals("sk must be CURRENT_BUILD",
                "CURRENT_BUILD", call.key().get("sk").s());
        assertNotNull("pointer result must be non-null for a present item", result);
        assertEquals("returned item must carry syncId", "v1", result.get("syncId").s());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // modelRows() — paginated Scan; must follow LastEvaluatedKey across two pages
    //   FAILS against stub (stub returns empty list without scanning)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void modelRows_followsTwoPageScanAndReturnsBothPages() {
        FakeDdb ddb = new FakeDdb();

        Map<String, AttributeValue> row1 = Collections.singletonMap(
                "pk", AttributeValue.fromS("MODEL#AZIMUTH#1"));
        Map<String, AttributeValue> row2 = Collections.singletonMap(
                "pk", AttributeValue.fromS("MODEL#AZIMUTH#2"));
        Map<String, AttributeValue> row3 = Collections.singletonMap(
                "pk", AttributeValue.fromS("MODEL#WINDROSE#1"));

        // page 1 has row1, row2; page 2 has row3
        ddb.scanPages = new ArrayList<>(Arrays.asList(
                Arrays.asList(row1, row2),
                Collections.singletonList(row3)
        ));

        VehicleModelLoader loader = new VehicleModelLoader(
                ddb, fakeS3(Collections.emptyMap()),
                VEHICLES_TABLE, MODEL_MANIFEST_TABLE, DECODER_MANIFEST_TABLE, BUCKET);

        List<Map<String, AttributeValue>> result = loader.modelRows();

        assertEquals("both scan pages must be combined", 3, result.size());
        assertEquals("second Scan must use the page-1 LastEvaluatedKey",
                2, ddb.scanCalls.size());
        assertNotNull("second Scan must have an ExclusiveStartKey",
                ddb.scanCalls.get(1).exclusiveStartKey());
        assertFalse("second Scan ExclusiveStartKey must be non-empty",
                ddb.scanCalls.get(1).exclusiveStartKey().isEmpty());
        assertEquals("first result item must be row1", row1, result.get(0));
        assertEquals("last result item must be row3", row3, result.get(2));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // vehicle() — GetItem on vehicles table by vehicleId
    //   FAILS against stub (stub returns null without calling DDB)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void vehicle_issuesGetItemOnVehiclesTable() {
        FakeDdb ddb = new FakeDdb();
        Map<String, AttributeValue> key = Collections.singletonMap(
                "vehicleId", AttributeValue.fromS("VIN-TEST-001"));
        Map<String, AttributeValue> vehicleItem = new LinkedHashMap<>(key);
        vehicleItem.put("modelManifestName", AttributeValue.fromS("MERIDIAN-AZIMUTH"));
        ddb.putItem(VEHICLES_TABLE, key, vehicleItem);

        VehicleModelLoader loader = new VehicleModelLoader(
                ddb, fakeS3(Collections.emptyMap()),
                VEHICLES_TABLE, MODEL_MANIFEST_TABLE, DECODER_MANIFEST_TABLE, BUCKET);

        Map<String, AttributeValue> result = loader.vehicle("VIN-TEST-001");

        assertEquals("exactly one GetItem call", 1, ddb.getItemCalls.size());
        GetItemRequest call = ddb.getItemCalls.get(0);
        assertEquals("GetItem must target the vehicles table",
                VEHICLES_TABLE, call.tableName());
        assertEquals("key must use vehicleId",
                "VIN-TEST-001", call.key().get("vehicleId").s());
        assertNotNull("vehicle result must be non-null for a present item", result);
        assertEquals("returned item carries modelManifestName",
                "MERIDIAN-AZIMUTH", result.get("modelManifestName").s());
    }
}
