package com.cms.telemetry;

import org.junit.Assume;
import org.junit.Before;
import org.junit.Test;
import software.amazon.awssdk.core.interceptor.Context;
import software.amazon.awssdk.core.interceptor.ExecutionAttributes;
import software.amazon.awssdk.core.interceptor.ExecutionInterceptor;
import software.amazon.awssdk.core.interceptor.SdkExecutionAttribute;
import software.amazon.awssdk.core.client.config.ClientOverrideConfiguration;
import software.amazon.awssdk.regions.Region;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.PutItemRequest;
import software.amazon.awssdk.services.s3.S3Client;

import java.util.*;

import static org.junit.Assert.*;

/**
 * Opt-in READ-ONLY live check of {@link PerCarManifestResolver} through the real {@link VehicleModelLoader}
 * (spec 2026-12-01-fwe-per-model-manifests, T4.1 Verify / review g4 W5).
 *
 * <p>Skipped unless {@code LIVE_TESTS=1} and {@code LIVE_FWE_BUCKET} (the Flink job's {@code fwe.config.bucket}) are
 * set. {@code LIVE_STAGE} defaults to {@code staging}, {@code LIVE_REGION} to {@code us-west-2}. Both clients carry
 * an interceptor that refuses every operation except GetItem, Query, Scan and GetObject before the request is sent,
 * so this test cannot write. The first case proves the interceptor refuses a PutItem.
 *
 * <pre>
 * LIVE_TESTS=1 LIVE_FWE_BUCKET=&lt;bucket&gt; \
 *   mvn -o -q test -Dtest=PerCarManifestResolverLiveTest -DfailIfNoTests=false
 * </pre>
 *
 * <p>What it asserts (expected while no Meridian manifest is published): an AZIMUTH and a WINDROSE car resolve to the
 * baseline with {@code fallbackReason = "<ref> not published"}; a car on {@code CMS-FLEET-MODEL} (ref = baseline)
 * resolves with no {@code fallbackReason}. No staging car carries {@code CMS-FLEET-MODEL} today, so that case keeps
 * the real model Scan, pointer and S3 object and substitutes only the vehicle row. Every non-SKIP case also asserts the
 * baseline object's parsed sync ID equals the live baseline pointer's, which is what keeps the fleet from SKIPping.
 */
public class PerCarManifestResolverLiveTest {

    private static final Set<String> READ_OPS =
            Collections.unmodifiableSet(new HashSet<>(Arrays.asList("GetItem", "Query", "Scan", "GetObject")));
    private static final String BASELINE = CampaignSyncProcessor.CampaignSyncSink.BASELINE_MANIFEST_NAME;
    private static final String AZIMUTH_VIN  = System.getenv().getOrDefault("LIVE_AZIMUTH_VIN", "MRDAZ01S0SR033L7G");
    private static final String WINDROSE_VIN = System.getenv().getOrDefault("LIVE_WINDROSE_VIN", "MRDN0000001000001");

    /** Refuses any operation outside {@link #READ_OPS} before it is marshalled, signed or sent. */
    static final class ReadOnlyInterceptor implements ExecutionInterceptor {
        @Override
        public void beforeExecution(Context.BeforeExecution context, ExecutionAttributes attrs) {
            String op = attrs.getAttribute(SdkExecutionAttribute.OPERATION_NAME);
            if (!READ_OPS.contains(op)) {
                throw new IllegalStateException("read-only live test refused " + op);
            }
        }
    }

    private DynamoDbClient ddb;
    private VehicleModelLoader loader;

    @Before
    public void setUp() {
        String bucket = System.getenv("LIVE_FWE_BUCKET");
        Assume.assumeTrue("LIVE_TESTS=1 and LIVE_FWE_BUCKET must both be set",
                "1".equals(System.getenv("LIVE_TESTS")) && bucket != null && !bucket.isEmpty());
        String stage  = System.getenv().getOrDefault("LIVE_STAGE", "staging");
        Region region = Region.of(System.getenv().getOrDefault("LIVE_REGION", "us-west-2"));
        ClientOverrideConfiguration guard = ClientOverrideConfiguration.builder()
                .addExecutionInterceptor(new ReadOnlyInterceptor()).build();
        ddb = DynamoDbClient.builder().region(region).overrideConfiguration(guard).build();
        S3Client s3 = S3Client.builder().region(region).overrideConfiguration(guard).build();
        loader = new VehicleModelLoader(ddb, s3, "cms-" + stage + "-storage-vehicles",
                "cms-" + stage + "-model-manifest", "cms-" + stage + "-decoder-manifest", bucket);
    }

    @Test
    public void guard_refusesWrites() {
        try {
            ddb.putItem(PutItemRequest.builder().tableName("cms-guard-probe-does-not-exist")
                    .item(Map.of("pk", AttributeValue.fromS("x"))).build());
            fail("PutItem must be refused by the read-only interceptor");
        } catch (IllegalStateException e) {
            assertTrue(e.getMessage().contains("refused PutItem"));
        }
    }

    @Test
    public void azimuthCar_fallsBackToBaseline_notPublished() {
        assertNotPublishedFallback(AZIMUTH_VIN, "MERIDIAN-AZIMUTH", "meridian-azimuth-v1");
    }

    @Test
    public void windroseCar_fallsBackToBaseline_notPublished() {
        assertNotPublishedFallback(WINDROSE_VIN, "MERIDIAN-WINDROSE", "meridian-windrose-v1");
    }

    @Test
    public void fleetModelCar_resolvesBaseline_noFallbackReason() {
        String vin = "LIVECHECKFLEETMDL";
        PerCarManifestResolver.Store store = new PerCarManifestResolver.Store() {
            @Override public Map<String, AttributeValue> vehicle(String v) {
                Map<String, AttributeValue> row = new HashMap<>();
                row.put("vehicleId", AttributeValue.fromS(v));
                row.put("modelManifestName", AttributeValue.fromS("CMS-FLEET-MODEL"));
                return row;
            }
            @Override public List<Map<String, AttributeValue>> modelRows() { return loader.modelRows(); }
            @Override public Map<String, AttributeValue> pointer(String b) { return loader.pointer(b); }
            @Override public byte[] object(String k) { return loader.object(k); }
        };
        PerCarManifestResolver.Resolution r =
                new PerCarManifestResolver(store, BASELINE, System::currentTimeMillis).resolve(vin);
        System.out.println("LIVE " + vin + " skip=" + r.skip + " base=" + r.baseName + " model=" + r.modelManifestName
                + " fallback=" + r.fallbackReason + " skipReason=" + r.skipReason + " s3Key=" + r.s3Key
                + " syncId=" + (r.manifest != null ? r.manifest.syncId : null));
        assertFalse("must not SKIP: " + r.skipReason, r.skip);
        assertEquals(BASELINE, r.baseName);
        assertNull("CMS-FLEET-MODEL's ref is the baseline: no fallback", r.fallbackReason);
        assertBaselineObjectMatchesPointer(r);
    }

    private void assertNotPublishedFallback(String vin, String model, String ref) {
        Map<String, AttributeValue> row = loader.vehicle(vin);
        assertNotNull("vehicle row keyed by VIN must exist (D2: vehicleId = VIN): " + vin, row);
        assertEquals(model, row.get("modelManifestName").s());
        assertNull("this check assumes " + ref + " is unpublished", loader.pointer(ref));

        PerCarManifestResolver.Resolution r =
                new PerCarManifestResolver(loader, BASELINE, System::currentTimeMillis).resolve(vin);
        System.out.println("LIVE " + vin + " skip=" + r.skip + " base=" + r.baseName + " model=" + r.modelManifestName
                + " fallback=" + r.fallbackReason + " skipReason=" + r.skipReason + " s3Key=" + r.s3Key
                + " syncId=" + (r.manifest != null ? r.manifest.syncId : null));
        assertFalse("must not SKIP: " + r.skipReason, r.skip);
        assertEquals(BASELINE, r.baseName);
        assertEquals(model, r.modelManifestName);
        assertEquals(ref + " not published", r.fallbackReason);
        assertBaselineObjectMatchesPointer(r);
    }

    private void assertBaselineObjectMatchesPointer(PerCarManifestResolver.Resolution r) {
        Map<String, AttributeValue> ptr = loader.pointer(BASELINE);
        assertNotNull("baseline pointer must exist", ptr);
        assertNotNull(r.manifest);
        assertEquals("parsed baseline object sync ID must equal the live pointer's",
                ptr.get("syncId").s(), r.manifest.syncId);
    }
}
