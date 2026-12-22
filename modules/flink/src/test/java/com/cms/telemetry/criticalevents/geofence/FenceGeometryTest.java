// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import org.junit.Test;

import java.util.ArrayList;
import java.util.List;

import static org.junit.Assert.*;

/**
 * Tests for {@link FenceGeometry} (spec D2, T2.2 → T3.1): haversine circles, ray-cast polygons, the bounding-box
 * pre-check, and the polygon refusals (self-intersection, antimeridian, vertex count, box size).
 *
 * <p>Expected distances are literals computed with R = 6371.0 km.
 */
public class FenceGeometryTest {

    private static final double KM_EPS = 1e-6;

    private static List<double[]> pts(double[]... v) {
        List<double[]> out = new ArrayList<>();
        for (double[] p : v) out.add(p);
        return out;
    }

    /** n vertices on a 0.01 deg circle around (10, 10). */
    private static List<double[]> ring(int n) {
        List<double[]> out = new ArrayList<>();
        for (int i = 0; i < n; i++) {
            double a = 2 * Math.PI * i / n;
            out.add(new double[]{10 + 0.01 * Math.sin(a), 10 + 0.01 * Math.cos(a)});
        }
        return out;
    }

    private static String refusal(List<double[]> vertices) {
        try {
            FenceGeometry.polygon(vertices);
        } catch (IllegalArgumentException e) {
            return e.getMessage();
        }
        fail("polygon should have been refused");
        return null;
    }

    // ── haversine ─────────────────────────────────────────────────────────────

    @Test
    public void earthRadiusIs6371Km() {
        assertEquals(6371.0, FenceGeometry.EARTH_RADIUS_KM, 0.0);
    }

    @Test
    public void haversineOneDegreeOfLongitudeAtEquator() {
        assertEquals(111.19492664455873, FenceGeometry.haversineKm(0, 0, 0, 1), KM_EPS);
    }

    @Test
    public void haversineLondonToParis() {
        assertEquals(343.55606034104153, FenceGeometry.haversineKm(51.5074, -0.1278, 48.8566, 2.3522), KM_EPS);
    }

    @Test
    public void haversineSamePointIsZero() {
        assertEquals(0.0, FenceGeometry.haversineKm(47.6062, -122.3321, 47.6062, -122.3321), 0.0);
    }

    // ── circle ────────────────────────────────────────────────────────────────

    @Test
    public void circleContainsPointJustInsideRadius() {
        FenceGeometry c = FenceGeometry.circle(47.6062, -122.3321, 1.0);
        assertEquals(FenceGeometry.Shape.CIRCLE, c.shape());
        // 0.0089 deg north = 0.98963 km
        assertTrue(c.contains(47.6151, -122.3321));
    }

    @Test
    public void circleExcludesPointJustOutsideRadius() {
        FenceGeometry c = FenceGeometry.circle(47.6062, -122.3321, 1.0);
        // 0.0090 deg north = 1.00075 km
        assertFalse(c.contains(47.6152, -122.3321));
    }

    @Test
    public void circleRadiusBoundsAccepted() {
        assertNotNull(FenceGeometry.circle(0, 0, 0.05));
        assertNotNull(FenceGeometry.circle(0, 0, 100.0));
    }

    @Test
    public void circleRadiusBelow50mRefused() {
        try {
            FenceGeometry.circle(0, 0, 0.049);
            fail("0.049 km radius must be refused");
        } catch (IllegalArgumentException e) {
            assertTrue(e.getMessage(), e.getMessage().contains("radius"));
        }
    }

    @Test
    public void circleRadiusAbove100KmRefused() {
        try {
            FenceGeometry.circle(0, 0, 100.001);
            fail("100.001 km radius must be refused");
        } catch (IllegalArgumentException e) {
            assertTrue(e.getMessage(), e.getMessage().contains("radius"));
        }
    }

    // ── polygon: ray cast and bounding box ────────────────────────────────────

    @Test
    public void squareRayCastInsideAndOutside() {
        FenceGeometry sq = FenceGeometry.polygon(pts(
                new double[]{0, 0}, new double[]{0, 1}, new double[]{1, 1}, new double[]{1, 0}));
        assertEquals(FenceGeometry.Shape.POLYGON, sq.shape());
        assertEquals(4, sq.vertexCount());
        assertTrue(sq.contains(0.5, 0.5));
        assertFalse(sq.contains(1.5, 0.5));
        assertFalse(sq.contains(0.5, -0.5));
    }

    /**
     * L-shape: the notch (0.5..1, 0.5..1) is inside the bounding box but outside the polygon. A geometry that
     * stops at the bounding-box pre-check says "inside" there; the ray cast must say "outside".
     */
    @Test
    public void concavePolygonNotchIsInsideBoxButOutsidePolygon() {
        FenceGeometry ell = FenceGeometry.polygon(pts(
                new double[]{0, 0}, new double[]{0, 1}, new double[]{0.5, 1},
                new double[]{0.5, 0.5}, new double[]{1, 0.5}, new double[]{1, 0}));
        assertTrue("notch is inside the bounding box", ell.boundingBoxContains(0.75, 0.75));
        assertFalse("notch is outside the polygon", ell.contains(0.75, 0.75));
        assertTrue(ell.contains(0.25, 0.75));
        assertTrue(ell.contains(0.75, 0.25));
    }

    @Test
    public void boundingBoxPreCheckRejectsFarPoint() {
        FenceGeometry ell = FenceGeometry.polygon(pts(
                new double[]{0, 0}, new double[]{0, 1}, new double[]{0.5, 1},
                new double[]{0.5, 0.5}, new double[]{1, 0.5}, new double[]{1, 0}));
        assertFalse(ell.boundingBoxContains(2.0, 2.0));
        assertFalse(ell.contains(2.0, 2.0));
        assertTrue(ell.boundingBoxContains(0.5, 0.5));
    }

    @Test
    public void boundingBoxAcrossOfSmallEquatorSquare() {
        // 0.001 deg square at the equator: 0.001 * 111.19492664 km
        FenceGeometry sq = FenceGeometry.polygon(pts(
                new double[]{0, 0}, new double[]{0, 0.001}, new double[]{0.001, 0.001}, new double[]{0.001, 0}));
        assertEquals(0.11119492664455873, sq.boundingBoxAcrossKm(), 1e-6);
    }

    // ── polygon refusals ──────────────────────────────────────────────────────

    @Test
    public void bowtieRefusedAsSelfIntersecting() {
        String msg = refusal(pts(
                new double[]{0, 0}, new double[]{1, 1}, new double[]{1, 0}, new double[]{0, 1}));
        assertTrue(msg, msg.contains("self-intersect"));
    }

    @Test
    public void antimeridianCrossingRefused() {
        String msg = refusal(pts(
                new double[]{0, 179.9}, new double[]{0, -179.9}, new double[]{0.1, -179.9}, new double[]{0.1, 179.9}));
        assertTrue(msg, msg.contains("antimeridian"));
    }

    @Test
    public void twoVerticesRefused() {
        String msg = refusal(pts(new double[]{0, 0}, new double[]{0, 0.1}));
        assertTrue(msg, msg.contains("vertices"));
    }

    @Test
    public void triangleWithRepeatedVertexHasTwoDistinctAndIsRefused() {
        String msg = refusal(pts(new double[]{0, 0}, new double[]{0, 0.1}, new double[]{0, 0.1}));
        assertTrue(msg, msg.contains("vertices"));
    }

    @Test
    public void threeVerticesAccepted() {
        FenceGeometry tri = FenceGeometry.polygon(pts(new double[]{0, 0}, new double[]{0, 0.1}, new double[]{0.1, 0}));
        assertEquals(3, tri.vertexCount());
    }

    @Test
    public void hundredVerticesAccepted() {
        assertEquals(100, FenceGeometry.polygon(ring(100)).vertexCount());
    }

    @Test
    public void hundredAndOneVerticesRefused() {
        String msg = refusal(ring(101));
        assertTrue(msg, msg.contains("vertices"));
    }

    @Test
    public void boxUnder50mRefused() {
        // 0.0003 deg = 33 m across
        String msg = refusal(pts(
                new double[]{0, 0}, new double[]{0, 0.0003}, new double[]{0.0003, 0.0003}, new double[]{0.0003, 0}));
        assertTrue(msg, msg.contains("bounding box"));
    }

    @Test
    public void boxOver200KmRefused() {
        // 2 deg = 222 km across
        String msg = refusal(pts(
                new double[]{0, 0}, new double[]{0, 2}, new double[]{2, 2}, new double[]{2, 0}));
        assertTrue(msg, msg.contains("bounding box"));
    }

    @Test
    public void boxOf111KmAccepted() {
        assertNotNull(FenceGeometry.polygon(pts(
                new double[]{0, 0}, new double[]{0, 1}, new double[]{1, 1}, new double[]{1, 0})));
    }
}
