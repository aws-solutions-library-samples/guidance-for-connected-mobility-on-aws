// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import software.amazon.awssdk.regions.Region;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.GetItemRequest;
import software.amazon.awssdk.services.dynamodb.model.GetItemResponse;

import java.util.Locale;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.function.BiFunction;

/**
 * {@link CriticalEventEngine.FuelTypeLookup} backed by the vehicle registry DynamoDB table.
 * Reads {@code fuelType} the same way {@code EventCatalogEvaluator} does: lazy client on
 * the task manager, cache with TTL, throwing read returns null (unknown), trimmed + lower-cased.
 */
public final class RegistryFuelTypeLookup implements CriticalEventEngine.FuelTypeLookup {
    private static final long serialVersionUID = 1L;
    private static final Logger LOG = LoggerFactory.getLogger(RegistryFuelTypeLookup.class);

    static final long FUEL_TYPE_TTL_MS         = 10 * 60 * 1000L;
    static final long FUEL_TYPE_UNKNOWN_TTL_MS = 60 * 1000L;
    private static final int CACHE_MAX         = 50_000;

    private final String tableName;
    private final String region;
    /** Injectable getter for tests: (vehicleId, tableName) → fuelType string or null. */
    private final BiFunction<String, String, String> getter;

    private transient volatile DynamoDbClient ddb;
    private transient Map<String, FuelTypeEntry> cache;

    /** Production constructor. */
    public RegistryFuelTypeLookup(String tableName, String region) {
        this(tableName, region, null);
    }

    /** Test constructor: inject a fake getter instead of DynamoDB. */
    RegistryFuelTypeLookup(String tableName, String region, BiFunction<String, String, String> getter) {
        this.tableName = tableName;
        this.region    = region;
        this.getter    = getter;
    }

    @Override
    public String fuelTypeOf(String vehicleId) {
        if (vehicleId == null || vehicleId.isEmpty()) return null;
        if (cache == null) cache = new ConcurrentHashMap<>();
        long now = System.currentTimeMillis();
        FuelTypeEntry entry = cache.get(vehicleId);
        if (entry != null && now < entry.expiresAtMs) return entry.fuelType;

        String fuelType = null;
        long ttl = FUEL_TYPE_TTL_MS;
        try {
            fuelType = readFuelType(vehicleId);
            if (fuelType == null) ttl = FUEL_TYPE_UNKNOWN_TTL_MS;
        } catch (Exception e) {
            ttl = FUEL_TYPE_UNKNOWN_TTL_MS;
            if (entry != null) fuelType = entry.fuelType; // keep last known value on transient failure
            LOG.warn("RegistryFuelTypeLookup: fuelType read failed for {} in {}: {}; using fuelType={} for {} s",
                    vehicleId, tableName, e.getMessage(), fuelType, ttl / 1000);
        }
        if (cache.size() >= CACHE_MAX) cache.clear();
        cache.put(vehicleId, new FuelTypeEntry(fuelType, now + ttl));
        return fuelType;
    }

    private String readFuelType(String vehicleId) {
        String raw;
        if (getter != null) {
            raw = getter.apply(vehicleId, tableName);
        } else {
            GetItemResponse resp = ddb().getItem(GetItemRequest.builder()
                    .tableName(tableName)
                    .key(Map.of("vehicleId", AttributeValue.builder().s(vehicleId).build()))
                    .projectionExpression("fuelType")
                    .build());
            if (!resp.hasItem() || !resp.item().containsKey("fuelType")) return null;
            AttributeValue av = resp.item().get("fuelType");
            raw = av.s();
        }
        if (raw == null) return null;
        String v = raw.trim().toLowerCase(Locale.ROOT);
        return v.isEmpty() ? null : v;
    }

    private DynamoDbClient ddb() {
        if (ddb == null) {
            synchronized (this) {
                if (ddb == null) ddb = DynamoDbClient.builder().region(Region.of(region)).build();
            }
        }
        return ddb;
    }

    // ── cache entry ───────────────────────────────────────────────────────────

    static final class FuelTypeEntry {
        final String fuelType;
        final long expiresAtMs;
        FuelTypeEntry(String fuelType, long expiresAtMs) {
            this.fuelType = fuelType;
            this.expiresAtMs = expiresAtMs;
        }
    }
}
