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

import java.io.Serializable;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicLong;

/**
 * Resolves a catalog row's {@code addressee: owner_or_fleet} for one car (geofencing D8, F15): the vehicles table
 * row's {@code attributes.fleetType} ({@code cms-<stage>-storage-vehicles}, key {@code vehicleId}, the field AVX
 * reads). exactly {@code oem-owner} → {@code owner}; any other value → {@code fleet}; a missing value or a failed read →
 * {@code fleet} with {@link Resolution#unresolved} set (fail to the operator; the engine counts it in
 * {@code GeofenceAddresseeUnresolved}). Never returns {@code owner_or_fleet}.
 *
 * <p>One GetItem per car, projecting {@code attributes.fleetType} only; cached per car for {@link #TTL_MS}
 * (a failed read for {@link #FAILED_TTL_MS}), at most {@link #CACHE_MAX} cars (then the cache is cleared, as
 * {@link KnownPlaceLookup} does). The client is created lazily on the task manager.
 */
public final class FleetTypeLookup implements Serializable {
    private static final long serialVersionUID = 1L;
    private static final Logger LOG = LoggerFactory.getLogger(FleetTypeLookup.class);

    public static final String OWNER = "owner";
    public static final String FLEET = "fleet";
    static final String OEM_OWNER = "oem-owner";
    static final long TTL_MS = 10 * 60 * 1000L;
    static final long FAILED_TTL_MS = 60 * 1000L;
    static final int CACHE_MAX = 50_000;

    /** A resolved addressee: {@code owner} or {@code fleet}; {@code unresolved} when fleetType was unknown. */
    public static final class Resolution implements Serializable {
        private static final long serialVersionUID = 1L;
        public final String addressee;
        public final boolean unresolved;

        Resolution(String addressee, boolean unresolved) {
            this.addressee = addressee;
            this.unresolved = unresolved;
        }
    }

    static final Resolution UNRESOLVED = new Resolution(FLEET, true);

    /** Raw {@code attributes.fleetType} for a car, or null when absent; may throw. */
    interface Getter extends Serializable { String fleetTypeOf(String vehicleId); }

    /** Milliseconds clock (injectable for TTL tests). */
    interface Clock extends Serializable { long nowMs(); }

    private final String vehiclesTable;
    private final String region;
    private final Getter getter;
    private final Clock clock;

    private transient volatile DynamoDbClient ddb;
    private transient Map<String, Cached> cache;
    /** Failed reads on this instance; the WARN logs the 1st and then every {@link #WARN_EVERY}th (review g4 S3). */
    private transient AtomicLong failedReads;

    /** A failed-read WARN is logged for the first failure and then every this many (counts only, no vehicleId). */
    static final long WARN_EVERY = 1000L;

    /** Production constructor. */
    public FleetTypeLookup(String vehiclesTable, String region) {
        this(vehiclesTable, region, null, null);
    }

    /** Test constructor: inject a fake getter and clock instead of DynamoDB and the system clock. */
    FleetTypeLookup(String vehiclesTable, String region, Getter getter, Clock clock) {
        this.vehiclesTable = vehiclesTable;
        this.region = region;
        this.getter = getter;
        this.clock = clock;
    }

    /** The car's addressee for an {@code owner_or_fleet} row. */
    public Resolution resolve(String vehicleId) {
        if (vehicleId == null || vehicleId.isEmpty()) return UNRESOLVED;
        if (cache == null) cache = new ConcurrentHashMap<>();
        if (failedReads == null) failedReads = new AtomicLong();
        long now = clock != null ? clock.nowMs() : System.currentTimeMillis();
        Cached c = cache.get(vehicleId);
        if (c != null && now < c.expiresAtMs) return c.value;
        Resolution value;
        long ttl = TTL_MS;
        try {
            value = fromFleetType(readFleetType(vehicleId));
        } catch (Exception e) {
            value = UNRESOLVED;
            ttl = FAILED_TTL_MS;
            long failures = failedReads.incrementAndGet();
            if (shouldWarn(failures)) {
                LOG.warn("FleetTypeLookup: fleetType read failed in {} ({}); {} failed reads so far; addressee fleet"
                        + " for {} s", vehiclesTable, e.getClass().getSimpleName(), failures, ttl / 1000);
            }
        }
        if (cache.size() >= CACHE_MAX) cache.clear();
        cache.put(vehicleId, new Cached(value, now + ttl));
        return value;
    }

    /** The first failure and every {@link #WARN_EVERY}th after it. */
    static boolean shouldWarn(long failures) {
        return failures == 1 || failures % WARN_EVERY == 0;
    }

    /**
     * Exactly {@code oem-owner} → owner (no trim, no case folding: AVX compares {@code == "oem-owner"}, review g4 S4);
     * any other non-blank value (including {@code OEM-Owner}, {@code " oem-owner "}) → fleet; null/blank → fleet,
     * unresolved.
     */
    static Resolution fromFleetType(String raw) {
        if (raw == null || raw.trim().isEmpty()) return UNRESOLVED;
        return new Resolution(OEM_OWNER.equals(raw) ? OWNER : FLEET, false);
    }

    private String readFleetType(String vehicleId) {
        if (getter != null) return getter.fleetTypeOf(vehicleId);
        GetItemResponse resp = ddb().getItem(GetItemRequest.builder()
                .tableName(vehiclesTable)
                .key(Map.of("vehicleId", AttributeValue.builder().s(vehicleId).build()))
                .projectionExpression("#a.#f")
                .expressionAttributeNames(Map.of("#a", "attributes", "#f", "fleetType"))
                .build());
        if (!resp.hasItem()) return null;
        AttributeValue attrs = resp.item().get("attributes");
        if (attrs == null || !attrs.hasM()) return null;
        AttributeValue ft = attrs.m().get("fleetType");
        return ft == null ? null : ft.s();
    }

    private DynamoDbClient ddb() {
        if (ddb == null) {
            synchronized (this) {
                if (ddb == null) ddb = DynamoDbClient.builder().region(Region.of(region)).build();
            }
        }
        return ddb;
    }

    private static final class Cached {
        final Resolution value;
        final long expiresAtMs;
        Cached(Resolution value, long expiresAtMs) {
            this.value = value;
            this.expiresAtMs = expiresAtMs;
        }
    }
}
