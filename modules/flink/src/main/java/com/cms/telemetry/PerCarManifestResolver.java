package com.cms.telemetry;

import org.apache.logging.log4j.LogManager;
import org.apache.logging.log4j.Logger;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.util.*;
import java.util.function.LongSupplier;

/**
 * Resolves a vehicle's decoder manifest per-model (spec 2026-12-01-fwe-per-model-manifests D2/D3/D7).
 */
final class PerCarManifestResolver {

    private static final Logger LOG = LogManager.getLogger(PerCarManifestResolver.class);

    private static final long VEHICLE_TTL_MS = 10 * 60 * 1000L;
    private static final long MODEL_TTL_MS   = 10 * 60 * 1000L;
    private static final long POINTER_TTL_MS = 30 * 1000L;

    interface Store {
        Map<String, AttributeValue> vehicle(String vin);
        List<Map<String, AttributeValue>> modelRows();
        Map<String, AttributeValue> pointer(String baseName);
        byte[] object(String s3Key);
    }

    static final class Resolution {
        final boolean skip;
        final String baseName;
        /** Model manifest name from the vehicle row's {@code modelManifestName} attribute (may be null). */
        final String modelManifestName;
        final CampaignSyncProcessor.ManifestInfo manifest;
        final String s3Key;
        final String skipReason;

        Resolution(boolean skip, String baseName, String modelManifestName,
                   CampaignSyncProcessor.ManifestInfo manifest,
                   String s3Key, String skipReason) {
            this.skip              = skip;
            this.baseName          = baseName;
            this.modelManifestName = modelManifestName;
            this.manifest          = manifest;
            this.s3Key             = s3Key;
            this.skipReason        = skipReason;
        }
    }

    private static final class Entry<T> {
        final T value;
        final long fetchedAt;
        Entry(T value, long fetchedAt) { this.value = value; this.fetchedAt = fetchedAt; }
    }

    private final Store store;
    private final LongSupplier clockMs;

    private final Map<String, Entry<Map<String, AttributeValue>>> vehicleCache = new HashMap<>();
    private Entry<Map<String, Map<String, AttributeValue>>> activeModelCache = null;
    private final Map<String, Entry<Map<String, AttributeValue>>> pointerCache = new HashMap<>();
    private final Map<String, CampaignSyncProcessor.ManifestInfo> manifestCache = new HashMap<>();

    PerCarManifestResolver(Store store, LongSupplier clockMs) {
        this.store   = store;
        this.clockMs = clockMs;
    }

    private Map<String, AttributeValue> cachedVehicle(String vin) {
        long now = clockMs.getAsLong();
        Entry<Map<String, AttributeValue>> e = vehicleCache.get(vin);
        if (e == null || now - e.fetchedAt >= VEHICLE_TTL_MS) {
            Map<String, AttributeValue> item = store.vehicle(vin);
            vehicleCache.put(vin, new Entry<>(item, now));
            return item;
        }
        return e.value;
    }

    private Map<String, Map<String, AttributeValue>> cachedActiveModelMap() {
        long now = clockMs.getAsLong();
        if (activeModelCache == null || now - activeModelCache.fetchedAt >= MODEL_TTL_MS) {
            List<Map<String, AttributeValue>> rows = store.modelRows();
            Map<String, Map<String, AttributeValue>> best = new HashMap<>();
            for (Map<String, AttributeValue> row : rows) {
                AttributeValue statusAv = row.get("status");
                if (statusAv == null || !"ACTIVE".equals(statusAv.s())) continue;
                AttributeValue nameAv = row.get("modelManifestName");
                if (nameAv == null) continue;
                String name = nameAv.s();
                Map<String, AttributeValue> current = best.get(name);
                if (current == null || compareVersion(versionOf(row), versionOf(current)) > 0) {
                    best.put(name, row);
                }
            }
            activeModelCache = new Entry<>(best, now);
        }
        return activeModelCache.value;
    }

    private Map<String, AttributeValue> cachedPointer(String baseName) {
        long now = clockMs.getAsLong();
        Entry<Map<String, AttributeValue>> e = pointerCache.get(baseName);
        if (e == null || now - e.fetchedAt >= POINTER_TTL_MS) {
            Map<String, AttributeValue> item = store.pointer(baseName);
            pointerCache.put(baseName, new Entry<>(item, now));
            return item;
        }
        return e.value;
    }

    private static String versionOf(Map<String, AttributeValue> row) {
        AttributeValue av = row.get("modelManifestVersion");
        return (av != null && av.s() != null) ? av.s() : "";
    }

    /** Integers compare numerically; a non-integer is below every integer; both non-integer: lexical. */
    static int compareVersion(String a, String b) {
        Integer ia = tryParseInt(a);
        Integer ib = tryParseInt(b);
        if (ia != null && ib != null) return Integer.compare(ia, ib);
        if (ia != null) return 1;
        if (ib != null) return -1;
        return a.compareTo(b);
    }

    static Integer tryParseInt(String s) {
        try { return Integer.parseInt(s); } catch (NumberFormatException e) { return null; }
    }

    /** Retire spec D3: any lookup that doesn't resolve is a SKIP (no fallback manifest), logged with the alarm token. */
    private static Resolution skip(String vin, String baseName, String modelManifestName, String reason) {
        LOG.error("DecoderManifestFetchFailed vehicle={} reason={}", vin, reason);
        return new Resolution(true, baseName, modelManifestName, null, null, reason);
    }

    Resolution resolve(String vin) {

        // Declared before try so they are accessible in the W1 catch block.
        String modelManifestName = null;
        String targetBase = null;
        try {
            // Phase 1: vehicle → model → decoderManifestRef
            Map<String, AttributeValue> vehicleItem = cachedVehicle(vin);
            AttributeValue modelAv = (vehicleItem != null) ? vehicleItem.get("modelManifestName") : null;
            String model = (modelAv != null) ? modelAv.s() : null;
            // Capture modelManifestName for the returned Resolution (interfaces.md D6)
            modelManifestName = model;

            if (model == null || model.isBlank()) {
                return skip(vin, null, modelManifestName, "no model");
            }
            Map<String, AttributeValue> bestRow = cachedActiveModelMap().get(model);
            if (bestRow == null) {
                return skip(vin, null, modelManifestName, "unknown model " + model);
            }
            AttributeValue refAv = bestRow.get("decoderManifestRef");
            String ref = (refAv != null) ? refAv.s() : null;
            if (ref == null || ref.isBlank()) {
                return skip(vin, null, modelManifestName, "model has no decoderManifestRef");
            }
            targetBase = ref;

            // Phase 2: pointer lookup
            Map<String, AttributeValue> pointerItem = cachedPointer(targetBase);
            if (pointerItem == null) {
                return skip(vin, targetBase, modelManifestName, targetBase + " not published");
            }

            // Phase 3: resolve the object
            AttributeValue syncIdAv = pointerItem.get("syncId");
            String syncId = (syncIdAv != null) ? syncIdAv.s() : null;
            AttributeValue s3KeyAv  = pointerItem.get("s3Key");
            String s3Key = (s3KeyAv != null) ? s3KeyAv.s() : null;
            if (s3Key == null || s3Key.isBlank()) {
                return skip(vin, targetBase, modelManifestName, "pointer has no s3Key");
            }

            // Manifest cache keyed by syncId (forever)
            CampaignSyncProcessor.ManifestInfo cached = (syncId != null) ? manifestCache.get(syncId) : null;
            if (cached != null) {
                return new Resolution(false, targetBase, modelManifestName, cached, s3Key, null);
            }

            byte[] bytes = store.object(s3Key);
            if (bytes == null) {
                return skip(vin, targetBase, modelManifestName, "object missing: " + s3Key);
            }

            CampaignSyncProcessor.ManifestInfo info;
            try {
                info = CampaignSyncProcessor.parseManifest(bytes);
            } catch (Exception ex) {
                return skip(vin, targetBase, modelManifestName, "object missing: " + s3Key);
            }

            String parsedSyncId = (info != null) ? info.syncId : null;
            if (parsedSyncId == null || !parsedSyncId.equals(syncId)) {
                return skip(vin, targetBase, modelManifestName,
                        "object at " + s3Key + " is " + parsedSyncId + ", pointer says " + syncId);
            }

            manifestCache.put(syncId, info);
            return new Resolution(false, targetBase, modelManifestName, info, s3Key, null);

        } catch (RuntimeException ex) {
            // W1: a read exception from store.vehicle/modelRows/pointer/object is caught here, returned
            // as SKIP (not cached — the next call will retry the read), logged at ERROR with the alarm token.
            String reason = "read failed: " + ex.getClass().getSimpleName();
            LOG.error("DecoderManifestFetchFailed vehicle={} reason={}", vin, reason, ex);
            return new Resolution(true, targetBase, modelManifestName, null, null, reason);
        }
    }
}
