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
import software.amazon.awssdk.services.dynamodb.model.QueryRequest;

import java.io.Serializable;
import java.util.*;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicLong;

/**
 * Is a car inside a known place (home, depot, dealer)? Used by {@code stranded}'s
 * {@code outside_known_places} gate (spec Q-E). The {@link Verdict} never carries coordinates (S13).
 *
 * <p>Places:
 * <ul>
 *   <li>Fleet places, cached per fleet: {@code cms-{stage}-storage-fleet-locations} (PK {@code fleetId},
 *       SK {@code locationId}) rows whose {@code locationType} is {@code home}, {@code depot} or
 *       {@code dealer}, as points at {@code latitude}/{@code longitude}. The car's fleet is the vehicle
 *       row's {@code fleetId}.</li>
 *   <li>Vehicle geofences, cached per car: {@code cms-{stage}-storage-geofences} GSI {@code vehicleId-index}
 *       for the car and the {@code ALL} sentinel, {@code active = true}, circles at
 *       {@code centerLat}/{@code centerLng} with {@code radiusKm}. Only geofences carrying a {@code kind}
 *       of {@code home}/{@code depot}/{@code dealer} count: an unlabelled geofence may be an operating-area
 *       fence, and counting it would suppress every stranded alert inside it.</li>
 * </ul>
 * A point is "inside" within {@link #POINT_RADIUS_M} (150 m, a dealer lot or depot yard); a circle is
 * inside at distance ≤ radius. Distances are haversine metres from the car to the place's centre;
 * {@code nearestDistanceM} is rounded half-up to 100 m (149 → 100, 150 → 200).
 * A failed read counts as no places (the alert still fires) and never throws. {@link #fleetOf} is the exception:
 * a failed fleet read with no last-known value throws {@link FleetUnknownException}, so a caller can tell "fleet
 * unknown" from "car has no fleet" (review g4 W1).
 */
public final class KnownPlaceLookup implements Serializable {
    private static final long serialVersionUID = 1L;
    private static final Logger LOG = LoggerFactory.getLogger(KnownPlaceLookup.class);

    /** Radius around a point place (dealer location, depot point) counted as inside. */
    public static final double POINT_RADIUS_M = 150.0;
    static final double EARTH_RADIUS_M = 6_371_000.0;
    static final long PLACES_TTL_MS = 10 * 60 * 1000L;
    static final long PLACES_FAILED_TTL_MS = 60 * 1000L;
    private static final int CACHE_MAX = 50_000;
    private static final Set<String> KINDS = Set.of("home", "depot", "dealer");

    /** Check result. No coordinates, by design (S13). */
    public static final class Verdict implements Serializable {
        private static final long serialVersionUID = 1L;
        public final boolean inside;
        /** {@code home} | {@code depot} | {@code dealer} | null when the car has no known places. */
        public final String nearestKind;
        /** Distance to the nearest place's centre, rounded half-up to 100 m; null when no places. */
        public final Integer nearestDistanceM;

        Verdict(boolean inside, String nearestKind, Integer nearestDistanceM) {
            this.inside = inside;
            this.nearestKind = nearestKind;
            this.nearestDistanceM = nearestDistanceM;
        }
    }

    /** A known place: a circle (radiusM set) or a point (radiusM null → {@link #POINT_RADIUS_M}). */
    public static final class Place implements Serializable {
        private static final long serialVersionUID = 1L;
        final String kind;
        final double lat;
        final double lon;
        final Double radiusM;

        private Place(String kind, double lat, double lon, Double radiusM) {
            this.kind = kind;
            this.lat = lat;
            this.lon = lon;
            this.radiusM = radiusM;
        }

        public static Place circle(String kind, double lat, double lon, double radiusM) {
            return new Place(kind, lat, lon, radiusM);
        }

        public static Place point(String kind, double lat, double lon) {
            return new Place(kind, lat, lon, null);
        }

        double effectiveRadiusM() {
            return radiusM != null ? radiusM : POINT_RADIUS_M;
        }
    }

    /**
     * The car's fleet could not be read (failed GetItem, no last-known value). Distinct from "no fleet" (null): a
     * caller must not treat the car as fleet-less, or fleet-scoped fences would drop out (review g4 W1).
     */
    public static final class FleetUnknownException extends Exception {
        private static final long serialVersionUID = 1L;
        FleetUnknownException() { super("fleet read failed, no last-known value"); }
    }

    /** Cached value of a failed fleet read with no last-known value; compared by identity, never a fleet id. */
    @SuppressWarnings("StringOperationCanBeSimplified")
    private static final String FLEET_UNKNOWN = new String("\u0000fleet-unknown");

    /** Milliseconds clock (injectable for TTL tests). */
    interface Clock extends Serializable { long nowMs(); }

    interface FleetGetter extends Serializable { String fleetOf(String vehicleId); }
    interface FleetPlacesGetter extends Serializable { List<Place> places(String fleetId); }
    interface VehiclePlacesGetter extends Serializable { List<Place> places(String vehicleId); }

    private final String vehiclesTable;
    private final String geofencesTable;
    private final String fleetLocationsTable;
    private final String region;
    private final FleetGetter fleetGetter;
    private final FleetPlacesGetter fleetPlacesGetter;
    private final VehiclePlacesGetter vehiclePlacesGetter;
    private final Clock clock;

    private transient volatile DynamoDbClient ddb;
    private transient Map<String, Cached<String>> fleetCache;
    private transient Map<String, Cached<List<Place>>> fleetPlacesCache;
    private transient Map<String, Cached<List<Place>>> vehiclePlacesCache;
    /** Failed reads on this instance; the WARN logs the 1st and then every 1000th (review g4 S3). */
    private transient AtomicLong failedReads;

    /** Production constructor. */
    public KnownPlaceLookup(String vehiclesTable, String geofencesTable, String fleetLocationsTable, String region) {
        this(vehiclesTable, geofencesTable, fleetLocationsTable, region, null, null, null);
    }

    /** Test constructor: inject fake getters instead of DynamoDB. */
    KnownPlaceLookup(String vehiclesTable, String geofencesTable, String fleetLocationsTable, String region,
                     FleetGetter fleetGetter, FleetPlacesGetter fleetPlacesGetter,
                     VehiclePlacesGetter vehiclePlacesGetter) {
        this(vehiclesTable, geofencesTable, fleetLocationsTable, region, fleetGetter, fleetPlacesGetter,
                vehiclePlacesGetter, null);
    }

    /** Test constructor with an injected clock (null → system clock). */
    KnownPlaceLookup(String vehiclesTable, String geofencesTable, String fleetLocationsTable, String region,
                     FleetGetter fleetGetter, FleetPlacesGetter fleetPlacesGetter,
                     VehiclePlacesGetter vehiclePlacesGetter, Clock clock) {
        this.clock = clock;
        this.vehiclesTable = vehiclesTable;
        this.geofencesTable = geofencesTable;
        this.fleetLocationsTable = fleetLocationsTable;
        this.region = region;
        this.fleetGetter = fleetGetter;
        this.fleetPlacesGetter = fleetPlacesGetter;
        this.vehiclePlacesGetter = vehiclePlacesGetter;
    }

    /**
     * The car's fleet (vehicle row {@code fleetId}, cached as {@link #check} caches it); null when the row has no
     * fleet. A failed read returns the last-known fleet; with none it throws (the failure is cached for
     * {@link #PLACES_FAILED_TTL_MS}, so it throws until a read succeeds).
     */
    public String fleetOf(String vehicleId) throws FleetUnknownException {
        if (vehicleId == null || vehicleId.isEmpty()) return null;
        initCaches();
        String f = cached(fleetCache, vehiclesTable, vehicleId, nowMs(), FLEET_UNKNOWN, () -> readFleet(vehicleId));
        if (f == FLEET_UNKNOWN) throw new FleetUnknownException();
        return f;
    }

    private long nowMs() {
        return clock != null ? clock.nowMs() : System.currentTimeMillis();
    }

    /** Is ({@code lat}, {@code lon}) inside one of the car's known places, and which is nearest. */
    public Verdict check(String vehicleId, double lat, double lon) {
        if (vehicleId == null || vehicleId.isEmpty()) return new Verdict(false, null, null);
        initCaches();
        long now = nowMs();
        List<Place> places = new ArrayList<>();
        String fleetId = cached(fleetCache, vehiclesTable, vehicleId, now, FLEET_UNKNOWN, () -> readFleet(vehicleId));
        if (fleetId != null && fleetId != FLEET_UNKNOWN) {
            places.addAll(cached(fleetPlacesCache, fleetLocationsTable, fleetId, now, List.of(),
                    () -> readFleetPlaces(fleetId)));
        }
        places.addAll(cached(vehiclePlacesCache, geofencesTable, vehicleId, now, List.of(),
                () -> readVehiclePlaces(vehicleId)));

        boolean inside = false;
        Place nearest = null;
        double nearestD = Double.MAX_VALUE;
        for (Place p : places) {
            double d = distanceM(lat, lon, p.lat, p.lon);
            if (contains(d, p.effectiveRadiusM())) inside = true;
            if (d < nearestD) {
                nearestD = d;
                nearest = p;
            }
        }
        if (nearest == null) return new Verdict(false, null, null);
        return new Verdict(inside, nearest.kind, roundTo100(nearestD));
    }

    static boolean contains(double distanceM, double radiusM) {
        return distanceM <= radiusM;
    }

    /** Haversine great-circle distance in metres. */
    static double distanceM(double lat1, double lon1, double lat2, double lon2) {
        double dLat = Math.toRadians(lat2 - lat1);
        double dLon = Math.toRadians(lon2 - lon1);
        double a = Math.sin(dLat / 2) * Math.sin(dLat / 2)
                + Math.cos(Math.toRadians(lat1)) * Math.cos(Math.toRadians(lat2))
                * Math.sin(dLon / 2) * Math.sin(dLon / 2);
        return 2 * EARTH_RADIUS_M * Math.asin(Math.min(1.0, Math.sqrt(a)));
    }

    /** Round half-up to the nearest 100 m: 149 → 100, 150 → 200, 1049 → 1000. */
    static int roundTo100(double meters) {
        return (int) Math.floor((meters + 50.0) / 100.0) * 100;
    }

    // ── cache ────────────────────────────────────────────────────────────────

    private interface Reader<T> { T read(); }

    private <T> T cached(Map<String, Cached<T>> cache, String table, String key, long now, T onFailure,
                         Reader<T> reader) {
        Cached<T> c = cache.get(key);
        if (c != null && now < c.expiresAtMs) return c.value;
        T value;
        long ttl = PLACES_TTL_MS;
        try {
            value = reader.read();
        } catch (Exception e) {
            ttl = PLACES_FAILED_TTL_MS;
            value = c != null ? c.value : onFailure; // keep last known value on transient failure
            long failures = failedReads.incrementAndGet();
            if (FleetTypeLookup.shouldWarn(failures)) {
                LOG.warn("KnownPlaceLookup: read failed in {} ({}); {} failed reads so far; using last known for {} s",
                        table, e.getClass().getSimpleName(), failures, ttl / 1000);
            }
        }
        if (cache.size() >= CACHE_MAX) cache.clear();
        cache.put(key, new Cached<>(value, now + ttl));
        return value;
    }

    private void initCaches() {
        if (fleetCache == null) fleetCache = new ConcurrentHashMap<>();
        if (fleetPlacesCache == null) fleetPlacesCache = new ConcurrentHashMap<>();
        if (vehiclePlacesCache == null) vehiclePlacesCache = new ConcurrentHashMap<>();
        if (failedReads == null) failedReads = new AtomicLong();
    }

    private static final class Cached<T> {
        final T value;
        final long expiresAtMs;
        Cached(T value, long expiresAtMs) {
            this.value = value;
            this.expiresAtMs = expiresAtMs;
        }
    }

    // ── readers ──────────────────────────────────────────────────────────────

    private String readFleet(String vehicleId) {
        if (fleetGetter != null) return fleetGetter.fleetOf(vehicleId);
        GetItemResponse resp = ddb().getItem(GetItemRequest.builder()
                .tableName(vehiclesTable)
                .key(Map.of("vehicleId", AttributeValue.builder().s(vehicleId).build()))
                .projectionExpression("fleetId")
                .build());
        if (!resp.hasItem() || !resp.item().containsKey("fleetId")) return null;
        String f = resp.item().get("fleetId").s();
        return f == null || f.trim().isEmpty() ? null : f.trim();
    }

    private List<Place> readFleetPlaces(String fleetId) {
        if (fleetPlacesGetter != null) return nonNull(fleetPlacesGetter.places(fleetId));
        List<Place> out = new ArrayList<>();
        QueryRequest req = QueryRequest.builder()
                .tableName(fleetLocationsTable)
                .keyConditionExpression("fleetId = :f")
                .expressionAttributeValues(Map.of(":f", AttributeValue.builder().s(fleetId).build()))
                .build();
        // Paginator follows LastEvaluatedKey.
        for (Map<String, AttributeValue> item : ddb().queryPaginator(req).items()) {
            String kind = lower(str(item.get("locationType")));
            Double lat = num(item.get("latitude"));
            Double lon = num(item.get("longitude"));
            if (kind != null && KINDS.contains(kind) && lat != null && lon != null) {
                out.add(Place.point(kind, lat, lon));
            }
        }
        return out;
    }

    private List<Place> readVehiclePlaces(String vehicleId) {
        if (vehiclePlacesGetter != null) return nonNull(vehiclePlacesGetter.places(vehicleId));
        List<Place> out = new ArrayList<>();
        for (String vid : new String[]{vehicleId, "ALL"}) {
            QueryRequest req = QueryRequest.builder()
                    .tableName(geofencesTable)
                    .indexName("vehicleId-index")
                    .keyConditionExpression("vehicleId = :v")
                    .filterExpression("active = :t")
                    .expressionAttributeValues(Map.of(
                            ":v", AttributeValue.builder().s(vid).build(),
                            ":t", AttributeValue.builder().bool(true).build()))
                    .build();
            for (Map<String, AttributeValue> item : ddb().queryPaginator(req).items()) {
                String kind = lower(str(item.get("kind")));
                Double lat = num(item.get("centerLat"));
                Double lon = num(item.get("centerLng"));
                Double radiusKm = num(item.get("radiusKm"));
                if (kind != null && KINDS.contains(kind) && lat != null && lon != null
                        && radiusKm != null && radiusKm > 0) {
                    out.add(Place.circle(kind, lat, lon, radiusKm * 1000.0));
                }
            }
        }
        return out;
    }

    private static List<Place> nonNull(List<Place> l) {
        return l == null ? List.of() : l;
    }

    private static String str(AttributeValue av) {
        return av == null ? null : av.s();
    }

    private static String lower(String s) {
        return s == null ? null : s.trim().toLowerCase(Locale.ROOT);
    }

    /** Numbers are stored as N or as S (the UI posts JSON numbers; older rows hold strings). */
    private static Double num(AttributeValue av) {
        if (av == null) return null;
        String raw = av.n() != null ? av.n() : av.s();
        if (raw == null) return null;
        try {
            return Double.parseDouble(raw.trim());
        } catch (NumberFormatException e) {
            return null;
        }
    }

    private DynamoDbClient ddb() {
        if (ddb == null) {
            synchronized (this) {
                if (ddb == null) ddb = DynamoDbClient.builder().region(Region.of(region)).build();
            }
        }
        return ddb;
    }
}
