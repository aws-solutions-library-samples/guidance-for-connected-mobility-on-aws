package com.cms.telemetry;

import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.lang.reflect.Field;
import java.util.*;
import java.util.concurrent.atomic.AtomicLong;
import java.util.function.Supplier;

/**
 * Test support (retire CMS-FLEET-MODEL D3): the campaign-sync sink requires a {@link PerCarManifestResolver}, so tests
 * that used to inject the single fleet binary give the sink a resolver that resolves every car to {@code current}.
 *
 * <p>The resolver's clock advances past every cache TTL on each read, so a test that swaps {@code current} between
 * check-ins sees the new manifest on the next one. {@code current} returning {@code null} means the car's model names
 * an unpublished base, which the resolver returns as a SKIP.
 */
final class TestManifestResolvers {

    private TestManifestResolvers() {}

    static final String MODEL = "TEST-MODEL";

    static PerCarManifestResolver fixed(CampaignSyncProcessor.ManifestInfo manifest) {
        return of(() -> manifest);
    }

    static PerCarManifestResolver of(Supplier<CampaignSyncProcessor.ManifestInfo> current) {
        AtomicLong clock = new AtomicLong();
        PerCarManifestResolver[] self = new PerCarManifestResolver[1];
        PerCarManifestResolver.Store store = new PerCarManifestResolver.Store() {
            @Override public Map<String, AttributeValue> vehicle(String vin) {
                return Collections.singletonMap("modelManifestName", AttributeValue.builder().s(MODEL).build());
            }
            @Override public List<Map<String, AttributeValue>> modelRows() {
                CampaignSyncProcessor.ManifestInfo m = current.get();
                Map<String, AttributeValue> row = new HashMap<>();
                row.put("modelManifestName", AttributeValue.builder().s(MODEL).build());
                row.put("status", AttributeValue.builder().s("ACTIVE").build());
                row.put("decoderManifestRef",
                        AttributeValue.builder().s(m != null ? m.baseName : "unpublished-base").build());
                return Collections.singletonList(row);
            }
            @Override public Map<String, AttributeValue> pointer(String baseName) {
                CampaignSyncProcessor.ManifestInfo m = current.get();
                if (m == null) return null;
                seed(self[0], m);
                Map<String, AttributeValue> p = new HashMap<>();
                p.put("syncId", AttributeValue.builder().s(m.syncId).build());
                p.put("s3Key", AttributeValue.builder().s("test/" + m.syncId).build());
                return p;
            }
            @Override public byte[] object(String s3Key) {
                return null;  // never reached: pointer() seeds the resolver's parsed-build cache
            }
        };
        self[0] = new PerCarManifestResolver(store, () -> clock.addAndGet(60L * 60 * 1000));
        return self[0];
    }

    /** Puts {@code m} in the resolver's syncId-keyed build cache, so test manifests need no parseable bytes. */
    @SuppressWarnings("unchecked")
    private static void seed(PerCarManifestResolver r, CampaignSyncProcessor.ManifestInfo m) {
        try {
            Field f = PerCarManifestResolver.class.getDeclaredField("manifestCache");
            f.setAccessible(true);
            ((Map<String, CampaignSyncProcessor.ManifestInfo>) f.get(r)).put(m.syncId, m);
        } catch (ReflectiveOperationException e) {
            throw new AssertionError("PerCarManifestResolver.manifestCache not found", e);
        }
    }
}
