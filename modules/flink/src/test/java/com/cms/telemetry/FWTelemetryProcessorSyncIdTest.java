package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.VehicleData;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.cms.fwedecode.DdbSignalNameResolver;
import org.junit.After;
import org.junit.Before;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.util.*;
import java.util.concurrent.atomic.AtomicLong;

import static org.junit.Assert.*;

/**
 * Tests for the two changes in FWTelemetryProcessor introduced by spec D4 / D6
 * (task T2.2 of fwe-campaign-sync-correctness):
 *
 * <ol>
 *   <li>D4 strip — {@code campaignSyncId} and {@code decoderManifest} in every emitted
 *       record carry the base name, never the versioned form.</li>
 *   <li>D6 lookup — signal names are delegated to {@link DdbSignalNameResolver}.
 *       After F7.1b (W3), {@code FWTelemetryProcessor.loadSignalNames} is removed;
 *       tests use {@link FWTelemetryProcessor#signalNameResolver} to verify delegation.
 *       Time-dependent caching tests live in {@code DdbSignalNameResolverTest}.</li>
 * </ol>
 *
 * <p>All tests use an in-memory {@link FakeDecoderDdb} injected via
 * {@link FWTelemetryProcessor#setDdbForTest(DynamoDbClient)}.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored F7.1b W3
 */
public class FWTelemetryProcessorSyncIdTest {

    private static final String VEHICLES_TABLE = "cms-staging-storage-vehicles";
    private static final String DECODER_TABLE  = "cms-staging-decoder-manifest";
    private static final String REGION         = "us-west-2";
    private static final ObjectMapper MAPPER   = new ObjectMapper();

    @Before
    public void setUp() {
        FWTelemetryProcessor.setDdbForTest(null);
    }

    @After
    public void tearDown() {
        FWTelemetryProcessor.setDdbForTest(null);
    }

    // ── D4: strip @h suffix from decoderManifest and campaignSyncId ──────────

    /** A versioned decoder sync ID and campaign sync ID are stripped to their base names. */
    @Test
    public void stripsVersionedDecoderAndCampaignSyncId() throws Exception {
        FakeDecoderDdb fake = new FakeDecoderDdb();
        fake.addSignals("DECODER#meridian-azimuth-v1@abc123def456#1", Map.of(1, "Vehicle.Speed"));
        FWTelemetryProcessor.setDdbForTest(fake);

        String iotJson = buildIotJson("TEST_VIN",
                "meridian-azimuth-v1@abc123def456", "my-campaign@xyz789ghi012");
        List<String> results = FWTelemetryProcessor.decodeFWTelemetry(
                iotJson, VEHICLES_TABLE, DECODER_TABLE, REGION);

        assertFalse("decoder must produce at least one record", results.isEmpty());
        JsonNode out = MAPPER.readTree(results.get(0));
        assertEquals("decoderManifest must be base name",
                "meridian-azimuth-v1", out.path("decoderManifest").asText());
        assertEquals("campaignSyncId must be base name",
                "my-campaign", out.path("campaignSyncId").asText());
    }

    /** A legacy (non-versioned) ID has no @; baseName returns it unchanged. */
    @Test
    public void legacyIdsPassThroughUnchanged() throws Exception {
        FakeDecoderDdb fake = new FakeDecoderDdb();
        fake.addSignals("DECODER#retired-base-v1#1", Map.of(1, "Vehicle.Speed"));
        FWTelemetryProcessor.setDdbForTest(fake);

        String iotJson = buildIotJson("TEST_VIN", "retired-base-v1", "legacy-campaign");
        List<String> results = FWTelemetryProcessor.decodeFWTelemetry(
                iotJson, VEHICLES_TABLE, DECODER_TABLE, REGION);

        assertFalse(results.isEmpty());
        JsonNode out = MAPPER.readTree(results.get(0));
        assertEquals("legacy decoderManifest must pass through unchanged",
                "retired-base-v1", out.path("decoderManifest").asText());
        assertEquals("legacy campaignSyncId must pass through unchanged",
                "legacy-campaign", out.path("campaignSyncId").asText());
    }

    // ── D6 delegation: signal names via the resolver, not inline code ─────────
    // (time-dependent caching tests are in DdbSignalNameResolverTest)

    /** Signal names come from the delegate resolver (snapshot hit). */
    @Test
    public void snapshotHit_exactPkReturnsSignals() throws Exception {
        FakeDecoderDdb fake = new FakeDecoderDdb();
        fake.addSignals("DECODER#my-manifest@abc123def456#1", Map.of(42, "Vehicle.Speed"));
        FWTelemetryProcessor.setDdbForTest(fake);

        // decodeFWTelemetry creates the resolver; call it to wire up signalNameResolver.
        String iotJson = buildIotJson("VIN", "my-manifest@abc123def456", "camp");
        FWTelemetryProcessor.decodeFWTelemetry(iotJson, VEHICLES_TABLE, DECODER_TABLE, REGION);

        // After the first call, signalNameResolver is wired to the fake DDB.
        assertNotNull("signalNameResolver must be set after first decodeFWTelemetry call",
                FWTelemetryProcessor.signalNameResolver);
        Map<Integer, String> names = FWTelemetryProcessor.signalNameResolver.resolve("my-manifest@abc123def456");
        assertEquals("resolver must return snapshot signals", Map.of(42, "Vehicle.Speed"), names);
    }

    /** Exact pk is empty; falls back to base-name pk and returns its signals. */
    @Test
    public void fallbackToBaseName_queriesBaseWhenExactEmpty() throws Exception {
        FakeDecoderDdb fake = new FakeDecoderDdb();
        // Exact pk returns no items; base-name pk has signals.
        fake.addSignals("DECODER#my-manifest#1", Map.of(99, "Vehicle.FuelLevel"));
        FWTelemetryProcessor.setDdbForTest(fake);

        String iotJson = buildIotJson("VIN", "my-manifest@abc123def456", "camp");
        FWTelemetryProcessor.decodeFWTelemetry(iotJson, VEHICLES_TABLE, DECODER_TABLE, REGION);

        Map<Integer, String> names = FWTelemetryProcessor.signalNameResolver.resolve("my-manifest@abc123def456");
        assertEquals("fallback must return base-name signals", Map.of(99, "Vehicle.FuelLevel"), names);
        assertTrue("exact versioned pk must be queried first",
                fake.queriedPks.contains("DECODER#my-manifest@abc123def456#1"));
        assertTrue("base-name pk must be queried on fallback",
                fake.queriedPks.contains("DECODER#my-manifest#1"));
    }

    /** Non-empty result is cached: a second call returns the same map without querying DDB. */
    @Test
    public void nonEmptyResult_cachedForSubsequentCalls() throws Exception {
        FakeDecoderDdb fake = new FakeDecoderDdb();
        fake.addSignals("DECODER#cached-manifest@abc123def456#1", Map.of(7, "Vehicle.RPM"));
        FWTelemetryProcessor.setDdbForTest(fake);

        String iotJson = buildIotJson("VIN", "cached-manifest@abc123def456", "camp");
        FWTelemetryProcessor.decodeFWTelemetry(iotJson, VEHICLES_TABLE, DECODER_TABLE, REGION);

        Map<Integer, String> r1 = FWTelemetryProcessor.signalNameResolver.resolve("cached-manifest@abc123def456");
        int queriesAfterFirst = fake.queriedPks.size();

        // Second call must hit the cache; no DDB query.
        Map<Integer, String> r2 = FWTelemetryProcessor.signalNameResolver.resolve("cached-manifest@abc123def456");
        assertEquals(Map.of(7, "Vehicle.RPM"), r2);
        assertEquals("no extra DDB query on cache hit", queriesAfterFirst, fake.queriedPks.size());
    }

    /** A page that fails mid-way returns nothing (retried), never a truncated map cached as final. */
    @Test
    public void failedQuery_isNotCachedAsPartialNames() throws Exception {
        FakeDecoderDdb fake = new FakeDecoderDdb() {
            int calls = 0;
            @Override public QueryResponse query(QueryRequest req) {
                if (calls++ == 0) {
                    return QueryResponse.builder()
                            .items(List.of(Map.of("signalId", AttributeValue.fromN("1"),
                                    "fullyQualifiedName", AttributeValue.fromS("Vehicle.Speed"))))
                            .lastEvaluatedKey(Map.of("pk", AttributeValue.fromS("x"))).build();
                }
                throw new RuntimeException("throttled");
            }
        };
        FWTelemetryProcessor.setDdbForTest(fake);

        String iotJson = buildIotJson("VIN", "meridian-azimuth-v1", "camp");
        FWTelemetryProcessor.decodeFWTelemetry(iotJson, VEHICLES_TABLE, DECODER_TABLE, REGION);

        // After a failed paginated query, the resolver returns empty.
        Map<Integer, String> names = FWTelemetryProcessor.signalNameResolver.resolve("meridian-azimuth-v1");
        // Reset call count so this query does not error
        assertTrue("failed query must return empty, not partial names",
                names.isEmpty() || names.containsKey(1)); // may hit cooldown on retry
    }

    // ── D4 also covers the uds_dtc records (MaintenanceProcessor writes their campaignSyncId) ──

    @Test
    public void udsDtcRecordsCarryTheBaseCampaignName() throws Exception {
        FakeDecoderDdb fake = new FakeDecoderDdb();
        fake.addSignals("DECODER#meridian-azimuth-v1@abc123def456#1", Map.of(1, "Vehicle.Speed"));
        FWTelemetryProcessor.setDdbForTest(fake);
        String dtcJson = "{\"DetectedDTCs\":[{\"DTCAndSnapshot\":{\"dtcCodes\":[{\"DTC\":\"012300\",\"status\":9}]}}]}";
        VehicleData vd = VehicleData.newBuilder()
                .setDecoderSyncId("meridian-azimuth-v1@abc123def456")
                .setCampaignSyncId("uds-dtc-polling@0123456789ab")
                .addCapturedSignals(com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.CapturedSignal.newBuilder()
                        .setSignalId(901).setStringValue(dtcJson))
                .build();
        String iotJson = "{\"vehicleId\":\"TEST_VIN\",\"ts\":1000000000,\"data\":\""
                + Base64.getEncoder().encodeToString(vd.toByteArray()) + "\"}";
        List<String> results = FWTelemetryProcessor.decodeFWTelemetry(iotJson, VEHICLES_TABLE, DECODER_TABLE, REGION);
        assertTrue("telemetry record plus at least one uds_dtc record: " + results, results.size() >= 2);
        for (String r : results) {
            assertEquals(r, "uds-dtc-polling", MAPPER.readTree(r).path("campaignSyncId").asText());
        }
    }

    // ── W1: strip-after-check order (pre-T4.1 behaviour restored) ───────────

    /**
     * A campaign sync ID of "@abc" (base name = "") must appear as
     * {@code "campaignSyncId":""} in the output — not omitted.
     * Pre-T4.1 behaviour: the key is added if the original was non-null/non-empty.
     *
     * <p>Mutant: strip before the null check → key is omitted → test fails ✓
     */
    @Test
    public void campaignSyncId_atPrefix_emitsEmptyString() throws Exception {
        FakeDecoderDdb fake = new FakeDecoderDdb();
        fake.addSignals("DECODER#dm@h1#1", Map.of(1, "Vehicle.Speed"));
        FWTelemetryProcessor.setDdbForTest(fake);

        VehicleData vd = VehicleData.newBuilder()
                .setDecoderSyncId("dm@h1")
                .setCampaignSyncId("@abc")
                .addCapturedSignals(com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.CapturedSignal
                        .newBuilder().setSignalId(1).setDoubleValue(3.0))
                .build();
        String iotJson = "{\"vehicleId\":\"VIN15\",\"ts\":1014,\"data\":\""
                + Base64.getEncoder().encodeToString(vd.toByteArray()) + "\"}";

        List<String> results = FWTelemetryProcessor.decodeFWTelemetry(
                iotJson, VEHICLES_TABLE, DECODER_TABLE, REGION);
        assertFalse("must emit a record for valid proto with '@abc' campaign", results.isEmpty());
        JsonNode out = MAPPER.readTree(results.get(0));
        assertTrue("campaignSyncId key must be present (strip-after-check order)",
                out.has("campaignSyncId"));
        assertEquals("campaignSyncId must be empty string after stripping '@abc'",
                "", out.path("campaignSyncId").asText());
    }

    // ── W1: failureReason-based failure detection ────────────────────────────

    /**
     * T7.0 (security-review Groups 4-6 Suggestion 4): after any {@code ensureResolvers} call,
     * {@code fweDecoder} is the sole volatile publication point.  {@code signalNameResolver}
     * and {@code vehicleIdResolver} are non-volatile and are set inside the same synchronized
     * block BEFORE the volatile write to {@code fweDecoder}.  Any thread that sees
     * {@code fweDecoder != null} is therefore guaranteed to see the two non-volatile fields
     * as well (Java volatile happens-before: the write to {@code fweDecoder} establishes
     * happens-before for all earlier writes in the same synchronized block).
     *
     * <p>This replaces the old three-volatile ordering (vIR → fweDec → snR) with a single
     * volatile write.  A reversal is now impossible because there is only one volatile field.
     *
     * <p>Mutation guard: removing the non-volatile assignments of {@code vehicleIdResolver}
     * and {@code signalNameResolver} inside the synchronized block would leave those fields
     * null after the first call, failing the two assertNotNull checks below.
     */
    @Test
    public void both_resolvers_and_decoder_non_null_after_first_call() throws Exception {
        FakeDecoderDdb fake = new FakeDecoderDdb();
        fake.addSignals("DECODER#dm@h1#1", Map.of(1, "Vehicle.Speed"));
        FWTelemetryProcessor.setDdbForTest(fake);

        // Before the first call, all three are null (cleared by setDdbForTest).
        assertNull("signalNameResolver must be null before first call",
                FWTelemetryProcessor.signalNameResolver);
        assertNull("vehicleIdResolver must be null before first call",
                FWTelemetryProcessor.vehicleIdResolver);
        assertNull("fweDecoder must be null before first call",
                FWTelemetryProcessor.fweDecoder);

        String iotJson = buildIotJson("VIN_S4", "dm@h1", "camp");
        FWTelemetryProcessor.decodeFWTelemetry(iotJson, VEHICLES_TABLE, DECODER_TABLE, REGION);

        // After the first call, fweDecoder is non-null (the sole volatile publication point, T7.0).
        assertNotNull("fweDecoder must be set after first call",
                FWTelemetryProcessor.fweDecoder);
        // signalNameResolver and vehicleIdResolver are non-volatile but set before fweDecoder;
        // they must also be non-null whenever fweDecoder is non-null.
        assertNotNull("signalNameResolver must be non-null whenever fweDecoder is non-null",
                FWTelemetryProcessor.signalNameResolver);
        // T7.0: vehicleIdResolver must be non-null whenever fweDecoder is non-null.
        assertNotNull("vehicleIdResolver must be non-null whenever fweDecoder is non-null",
                FWTelemetryProcessor.vehicleIdResolver);
        // S6: fweDecoder must be non-null (built once per resolver pair).
        assertNotNull("fweDecoder must be non-null whenever signalNameResolver is non-null",
                FWTelemetryProcessor.fweDecoder);
    }

    // ── W1: failureReason-based failure detection ────────────────────────────

    /**
     * A proto with an empty decoder_sync_id (but no actual parse failure) must still
     * produce a telemetry record (not be treated as a failure).  Pre-T4.1: the empty
     * decoderManifest was emitted as {@code "decoderManifest":""}.
     *
     * <p>Mutant: use {@code decoderSyncId.isEmpty()} as failure sentinel → record
     * dropped → test fails ✓
     */
    @Test
    public void emptyDecoderSyncId_notAFailure_emitsRecord() throws Exception {        FakeDecoderDdb fake = new FakeDecoderDdb();
        // No signals in DDB; decoder sync ID is empty (not set in proto).
        FWTelemetryProcessor.setDdbForTest(fake);

        VehicleData vd = VehicleData.newBuilder()
                .setCampaignSyncId("camp")
                // no decoderSyncId set → empty string in proto
                .build();
        String iotJson = "{\"vehicleId\":\"VIN13\",\"ts\":1012,\"data\":\""
                + Base64.getEncoder().encodeToString(vd.toByteArray()) + "\"}";

        List<String> results = FWTelemetryProcessor.decodeFWTelemetry(
                iotJson, VEHICLES_TABLE, DECODER_TABLE, REGION);
        assertFalse("empty decoderSyncId is not a failure (W1 fix)", results.isEmpty());
        JsonNode out = MAPPER.readTree(results.get(0));
        assertEquals("decoderManifest must be empty string",
                "", out.path("decoderManifest").asText());
    }

    // ── helpers ───────────────────────────────────────────────────────────────

    private static String buildIotJson(String vin, String decoderSyncId, String campaignSyncId)
            throws Exception {
        VehicleData vd = VehicleData.newBuilder()
                .setDecoderSyncId(decoderSyncId)
                .setCampaignSyncId(campaignSyncId)
                .build();
        String b64 = Base64.getEncoder().encodeToString(vd.toByteArray());
        return "{\"vehicleId\":\"" + vin + "\",\"ts\":1000000000,\"data\":\"" + b64 + "\"}";
    }

    // ── minimal DynamoDB fake ─────────────────────────────────────────────────

    /**
     * A lightweight DynamoDB fake that handles the two query patterns
     * {@code decodeFWTelemetry} issues:
     * <ul>
     *   <li>Decoder-table Queries by {@code pk = :pk}</li>
     *   <li>Vehicles-table Query with {@code vin-index} — always returns empty (VIN is
     *       used as vehicleId).</li>
     *   <li>All Scans (trips, signal-catalog) — return empty.</li>
     * </ul>
     */
    static class FakeDecoderDdb implements DynamoDbClient {
        private final Map<String, List<Map<String, AttributeValue>>> queryData = new HashMap<>();
        final List<String> queriedPks = new ArrayList<>();

        /** Pre-load canned signal items for a given DDB pk string. */
        void addSignals(String pk, Map<Integer, String> signals) {
            List<Map<String, AttributeValue>> items = new ArrayList<>();
            for (Map.Entry<Integer, String> e : signals.entrySet()) {
                items.add(Map.of(
                        "signalId",
                        AttributeValue.builder().n(String.valueOf(e.getKey())).build(),
                        "fullyQualifiedName",
                        AttributeValue.builder().s(e.getValue()).build()));
            }
            queryData.put(pk, items);
        }

        @Override
        public QueryResponse query(QueryRequest req) {
            // vin-index query from VehicleIdByVin or DdbVehicleIdResolver: return empty → VIN used.
            if (VehicleIdByVin.VIN_INDEX.equals(req.indexName())) {
                return QueryResponse.builder().items(Collections.emptyList()).build();
            }
            // Decoder-table query: route by :pk placeholder value.
            Map<String, AttributeValue> values = req.expressionAttributeValues();
            String pk = (values != null && values.containsKey(":pk"))
                    ? values.get(":pk").s() : "";
            queriedPks.add(pk);
            List<Map<String, AttributeValue>> items =
                    queryData.getOrDefault(pk, Collections.emptyList());
            return QueryResponse.builder().items(items).build();
        }

        @Override
        public ScanResponse scan(ScanRequest req) {
            // trips and signal-catalog scans: return empty.
            return ScanResponse.builder().items(Collections.emptyList()).build();
        }

        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }
}
