// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import org.apache.flink.util.InstantiationUtil;
import org.junit.Test;

import java.lang.reflect.Field;
import java.lang.reflect.Modifier;
import java.util.*;
import java.util.concurrent.atomic.AtomicInteger;

import static org.junit.Assert.*;

/**
 * Tests for {@link KnownPlaceLookup} (spec Q-E, S13). Thresholds (dealer 150 m, 100 m rounding) are
 * literals here. Rounding is half-up to the nearest 100 m: 149 → 100, 150 → 200, 1049 → 1000.
 */
public class KnownPlaceLookupTest {

    private static final double EARTH_RADIUS_M = 6_371_000.0;
    private static final double LAT0 = 38.5;
    private static final double LON0 = -121.5;

    /** Latitude {@code meters} north of LAT0 (along a meridian). */
    private static double north(double meters) {
        return LAT0 + Math.toDegrees(meters / EARTH_RADIUS_M);
    }

    private static final AtomicInteger FLEET_PLACE_READS = new AtomicInteger();

    private static KnownPlaceLookup lookup(Map<String, String> fleetByVehicle,
                                           Map<String, List<KnownPlaceLookup.Place>> placesByFleet,
                                           Map<String, List<KnownPlaceLookup.Place>> placesByVehicle) {
        FLEET_PLACE_READS.set(0);
        return new KnownPlaceLookup("cms-test-storage-vehicles", "cms-test-storage-geofences",
                "cms-test-storage-fleet-locations", "us-west-2",
                fleetByVehicle::get,
                fid -> { FLEET_PLACE_READS.incrementAndGet(); return placesByFleet.getOrDefault(fid, List.of()); },
                vid -> placesByVehicle.getOrDefault(vid, List.of()));
    }

    private static KnownPlaceLookup withFleetPlaces(KnownPlaceLookup.Place... places) {
        return lookup(Map.of("V1", "F1"), Map.of("F1", List.of(places)), Map.of());
    }

    // ── circles ──────────────────────────────────────────────────────────────

    @Test
    public void insideCircle_atExactRadius() {
        double carLat = north(250);
        double d = KnownPlaceLookup.distanceM(carLat, LON0, LAT0, LON0);
        KnownPlaceLookup.Verdict v = withFleetPlaces(KnownPlaceLookup.Place.circle("depot", LAT0, LON0, d))
                .check("V1", carLat, LON0);
        assertTrue("distance == radius is inside", v.inside);
        assertEquals("depot", v.nearestKind);
    }

    @Test
    public void outsideCircle_atRadiusPlusOneMeter() {
        double carLat = north(251);
        double radius = KnownPlaceLookup.distanceM(carLat, LON0, LAT0, LON0) - 1.0;
        KnownPlaceLookup.Verdict v = withFleetPlaces(KnownPlaceLookup.Place.circle("home", LAT0, LON0, radius))
                .check("V1", carLat, LON0);
        assertFalse(v.inside);
        assertEquals("home", v.nearestKind);
        assertEquals(Integer.valueOf(300), v.nearestDistanceM); // 251 m → 300
    }

    @Test
    public void distanceM_isHaversineMeters() {
        assertEquals(1000.0, KnownPlaceLookup.distanceM(north(1000), LON0, LAT0, LON0), 0.01);
    }

    // ── dealer points (150 m) ────────────────────────────────────────────────

    @Test
    public void dealerPoint_insideAt150m() {
        KnownPlaceLookup.Verdict v = withFleetPlaces(KnownPlaceLookup.Place.point("dealer", LAT0, LON0))
                .check("V1", north(150 - 1e-6), LON0);
        assertTrue(v.inside);
        assertEquals("dealer", v.nearestKind);
        assertEquals(Integer.valueOf(100), v.nearestDistanceM); // 149.999999 m → 100 (half-up)
    }

    @Test
    public void dealerPoint_outsideAt151m() {
        KnownPlaceLookup.Verdict v = withFleetPlaces(KnownPlaceLookup.Place.point("dealer", LAT0, LON0))
                .check("V1", north(151), LON0);
        assertFalse(v.inside);
        assertEquals("dealer", v.nearestKind);
    }

    @Test
    public void pointRadiusConstantIs150() {
        assertEquals(150.0, KnownPlaceLookup.POINT_RADIUS_M, 0.0);
    }

    // ── rounding (half-up to 100 m) ──────────────────────────────────────────

    @Test
    public void rounding_halfUpTo100() {
        assertEquals(100, KnownPlaceLookup.roundTo100(149));
        assertEquals(200, KnownPlaceLookup.roundTo100(150));
        assertEquals(1000, KnownPlaceLookup.roundTo100(1049));
        assertEquals(0, KnownPlaceLookup.roundTo100(49));
    }

    @Test
    public void nearestDistance_isRounded() {
        KnownPlaceLookup.Verdict v = withFleetPlaces(KnownPlaceLookup.Place.point("depot", LAT0, LON0))
                .check("V1", north(1049), LON0);
        assertFalse(v.inside);
        assertEquals(Integer.valueOf(1000), v.nearestDistanceM);
    }

    @Test
    public void nearest_isClosestOfFleetAndVehiclePlaces() {
        KnownPlaceLookup l = lookup(Map.of("V1", "F1"),
                Map.of("F1", List.of(KnownPlaceLookup.Place.point("depot", north(5000), LON0))),
                Map.of("V1", List.of(KnownPlaceLookup.Place.circle("home", north(2000), LON0, 100))));
        KnownPlaceLookup.Verdict v = l.check("V1", LAT0, LON0);
        assertFalse(v.inside);
        assertEquals("home", v.nearestKind);
        assertEquals(Integer.valueOf(2000), v.nearestDistanceM);
    }

    // ── no places ────────────────────────────────────────────────────────────

    @Test
    public void noPlaces_insideFalse_nearestNull() {
        KnownPlaceLookup.Verdict v = lookup(Map.of(), Map.of(), Map.of()).check("V1", LAT0, LON0);
        assertFalse(v.inside);
        assertNull(v.nearestKind);
        assertNull(v.nearestDistanceM);
    }

    @Test
    public void readFailure_treatedAsNoPlaces() {
        KnownPlaceLookup l = new KnownPlaceLookup("v", "g", "f", "us-west-2",
                vid -> "F1", fid -> { throw new RuntimeException("boom"); }, vid -> List.of());
        KnownPlaceLookup.Verdict v = l.check("V1", LAT0, LON0);
        assertFalse(v.inside);
        assertNull(v.nearestKind);
    }

    // ── cache ────────────────────────────────────────────────────────────────

    @Test
    public void fleetPlaces_cachedPerFleet() {
        KnownPlaceLookup l = lookup(Map.of("V1", "F1", "V2", "F1"),
                Map.of("F1", List.of(KnownPlaceLookup.Place.point("depot", LAT0, LON0))), Map.of());
        l.check("V1", LAT0, LON0);
        l.check("V2", LAT0, LON0);
        l.check("V1", LAT0, LON0);
        assertEquals(1, FLEET_PLACE_READS.get());
    }

    // ── S13: no coordinates in the verdict ───────────────────────────────────

    @Test
    public void verdict_hasNoCoordinateFields() {
        Set<String> names = new TreeSet<>();
        for (Field f : KnownPlaceLookup.Verdict.class.getDeclaredFields()) {
            if (Modifier.isStatic(f.getModifiers())) continue;
            names.add(f.getName());
            String n = f.getName().toLowerCase(Locale.ROOT);
            assertFalse("coordinate field " + f.getName(),
                    n.contains("lat") || n.contains("lon") || n.contains("lng") || n.contains("coord"));
        }
        assertEquals(new TreeSet<>(List.of("inside", "nearestKind", "nearestDistanceM")), names);
    }

    // ── Flink serialization ──────────────────────────────────────────────────

    @Test
    public void flinkSerializationRoundTrip() throws Exception {
        KnownPlaceLookup prod = new KnownPlaceLookup("cms-test-storage-vehicles", "cms-test-storage-geofences",
                "cms-test-storage-fleet-locations", "us-west-2");
        assertNotNull(InstantiationUtil.deserializeObject(
                InstantiationUtil.serializeObject(prod), getClass().getClassLoader()));

        KnownPlaceLookup injected = withFleetPlaces(KnownPlaceLookup.Place.point("dealer", LAT0, LON0));
        injected.check("V1", LAT0, LON0);
        KnownPlaceLookup back = InstantiationUtil.deserializeObject(
                InstantiationUtil.serializeObject(injected), getClass().getClassLoader());
        assertTrue(back.check("V1", LAT0, LON0).inside);
    }
}
