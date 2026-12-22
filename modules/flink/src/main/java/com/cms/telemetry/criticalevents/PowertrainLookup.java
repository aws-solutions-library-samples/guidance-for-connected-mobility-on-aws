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
import java.util.HashMap;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;

/**
 * A car's powertrain for the stage 2 powertrain gate (spec D5): {@code ICE}, {@code HYBRID}, {@code EV}, or
 * null (unknown; the rule runs as in stage 1).
 *
 * <p>Source order:
 * <ol>
 *   <li>The model manifest row for the car's model: vehicle row {@code modelManifestName} +
 *       {@code modelManifestVersion} → {@code cms-{stage}-model-manifest} key
 *       {@code pk = MODEL#{name}#{version}, sk = MODEL#{name}}, attribute {@code powertrain}
 *       ({@code ICE_GASOLINE}/{@code ICE_DIESEL} → ICE, {@code HYBRID}, {@code EV}).</li>
 *   <li>Only when the car has no model, no manifest row, or a manifest row without a recognised
 *       {@code powertrain}: the vehicle row's {@code fuelType} ({@code electric}/{@code ev}/{@code bev} → EV,
 *       {@code hybrid} → HYBRID, any other non-empty value → ICE).</li>
 * </ol>
 * Cached per car with the same TTLs as {@link RegistryFuelTypeLookup}. A failed read returns the last
 * known value (or null) and never throws.
 */
public final class PowertrainLookup implements Serializable {
    private static final long serialVersionUID = 1L;
    private static final Logger LOG = LoggerFactory.getLogger(PowertrainLookup.class);

    public static final String ICE = "ICE";
    public static final String HYBRID = "HYBRID";
    public static final String EV = "EV";

    static final long POWERTRAIN_TTL_MS         = RegistryFuelTypeLookup.FUEL_TYPE_TTL_MS;
    static final long POWERTRAIN_UNKNOWN_TTL_MS = RegistryFuelTypeLookup.FUEL_TYPE_UNKNOWN_TTL_MS;
    private static final int CACHE_MAX          = 50_000;

    /**
     * Engine-facing interface (independent of {@link CriticalEventEngine}). A class cannot implement its own
     * nested interface, so callers adapt with {@link #asSource()} (or {@code lookup::powertrainOf}).
     */
    public interface Source extends Serializable {
        /** {@code ICE} | {@code HYBRID} | {@code EV} | null when unknown. */
        String powertrainOf(String vehicleId);
    }

    /** Test seam: vehicleId → vehicle row attributes as strings, or null when the row is absent. */
    interface VehicleRowGetter extends Serializable {
        Map<String, String> get(String vehicleId);
    }

    /** Test seam: (modelManifestName, modelManifestVersion) → raw {@code powertrain}, or null. */
    interface ManifestGetter extends Serializable {
        String get(String name, String version);
    }

    private final String vehiclesTable;
    private final String manifestTable;
    private final String region;
    private final VehicleRowGetter vehicleGetter;
    private final ManifestGetter manifestGetter;

    private transient volatile DynamoDbClient ddb;
    private transient Map<String, Entry> cache;

    /** Production constructor. */
    public PowertrainLookup(String vehiclesTable, String manifestTable, String region) {
        this(vehiclesTable, manifestTable, region, null, null);
    }

    /** Test constructor: inject fake getters instead of DynamoDB. */
    PowertrainLookup(String vehiclesTable, String manifestTable, String region,
                     VehicleRowGetter vehicleGetter, ManifestGetter manifestGetter) {
        this.vehiclesTable = vehiclesTable;
        this.manifestTable = manifestTable;
        this.region = region;
        this.vehicleGetter = vehicleGetter;
        this.manifestGetter = manifestGetter;
    }

    /** This lookup as a {@link Source}; serializable with the lookup. */
    public Source asSource() {
        return this::powertrainOf;
    }

    /** {@code ICE} | {@code HYBRID} | {@code EV} | null when unknown. */
    public String powertrainOf(String vehicleId) {
        if (vehicleId == null || vehicleId.isEmpty()) return null;
        if (cache == null) cache = new ConcurrentHashMap<>();
        long now = System.currentTimeMillis();
        Entry entry = cache.get(vehicleId);
        if (entry != null && now < entry.expiresAtMs) return entry.powertrain;

        String powertrain = null;
        long ttl = POWERTRAIN_TTL_MS;
        try {
            powertrain = resolve(vehicleId);
            if (powertrain == null) ttl = POWERTRAIN_UNKNOWN_TTL_MS;
        } catch (Exception e) {
            ttl = POWERTRAIN_UNKNOWN_TTL_MS;
            if (entry != null) powertrain = entry.powertrain; // keep last known value on transient failure
            LOG.warn("PowertrainLookup: read failed for {}: {}; using powertrain={} for {} s",
                    vehicleId, e.getMessage(), powertrain, ttl / 1000);
        }
        if (cache.size() >= CACHE_MAX) cache.clear();
        cache.put(vehicleId, new Entry(powertrain, now + ttl));
        return powertrain;
    }

    private String resolve(String vehicleId) {
        Map<String, String> row = readVehicleRow(vehicleId);
        if (row == null) return null;
        String model = trimToNull(row.get("modelManifestName"));
        String version = trimToNull(row.get("modelManifestVersion"));
        if (model != null && version != null) {
            String fromManifest = fromManifest(readManifestPowertrain(model, version));
            if (fromManifest != null) return fromManifest;
        }
        return fromFuelType(row.get("fuelType"));
    }

    /** Manifest {@code powertrain} → gate value; null for absent or unrecognised values. */
    static String fromManifest(String raw) {
        String v = trimToNull(raw);
        if (v == null) return null;
        switch (v.toUpperCase(Locale.ROOT)) {
            case "ICE_GASOLINE":
            case "ICE_DIESEL":
            case "ICE":
                return ICE;
            case "HYBRID":
                return HYBRID;
            case "EV":
                return EV;
            default:
                LOG.warn("PowertrainLookup: unrecognised manifest powertrain '{}'; falling back to fuelType", v);
                return null;
        }
    }

    /** Registry {@code fuelType} → gate value; null when empty. */
    static String fromFuelType(String raw) {
        String v = trimToNull(raw);
        if (v == null) return null;
        switch (v.toLowerCase(Locale.ROOT)) {
            case "electric":
            case "ev":
            case "bev":
                return EV;
            case "hybrid":
                return HYBRID;
            default:
                return ICE;
        }
    }

    private Map<String, String> readVehicleRow(String vehicleId) {
        if (vehicleGetter != null) return vehicleGetter.get(vehicleId);
        GetItemResponse resp = ddb().getItem(GetItemRequest.builder()
                .tableName(vehiclesTable)
                .key(Map.of("vehicleId", AttributeValue.builder().s(vehicleId).build()))
                .projectionExpression("modelManifestName, modelManifestVersion, fuelType")
                .build());
        if (!resp.hasItem() || resp.item().isEmpty()) return null;
        Map<String, String> m = new HashMap<>();
        resp.item().forEach((k, av) -> {
            if (av.s() != null) m.put(k, av.s());
            else if (av.n() != null) m.put(k, av.n());
        });
        return m;
    }

    private String readManifestPowertrain(String name, String version) {
        if (manifestGetter != null) return manifestGetter.get(name, version);
        GetItemResponse resp = ddb().getItem(GetItemRequest.builder()
                .tableName(manifestTable)
                .key(Map.of(
                        "pk", AttributeValue.builder().s("MODEL#" + name + "#" + version).build(),
                        "sk", AttributeValue.builder().s("MODEL#" + name).build()))
                .projectionExpression("powertrain")
                .build());
        if (!resp.hasItem() || !resp.item().containsKey("powertrain")) return null;
        return resp.item().get("powertrain").s();
    }

    private static String trimToNull(String s) {
        if (s == null) return null;
        String t = s.trim();
        return t.isEmpty() ? null : t;
    }

    private DynamoDbClient ddb() {
        if (ddb == null) {
            synchronized (this) {
                if (ddb == null) ddb = DynamoDbClient.builder().region(Region.of(region)).build();
            }
        }
        return ddb;
    }

    static final class Entry {
        final String powertrain;
        final long expiresAtMs;
        Entry(String powertrain, long expiresAtMs) {
            this.powertrain = powertrain;
            this.expiresAtMs = expiresAtMs;
        }
    }
}
