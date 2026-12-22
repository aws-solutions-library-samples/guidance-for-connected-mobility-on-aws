// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import java.awt.geom.Line2D;
import java.io.Serializable;
import java.util.ArrayList;
import java.util.List;

/**
 * Fence geometry (spec D2): a haversine circle or a ray-cast polygon on planar lat/lng.
 *
 * <p>Polygon validation order: distinct-vertex count 3..100, antimeridian, bounding box 0.05..200 km across,
 * self-intersection (non-adjacent edge pairs, {@link Line2D#linesIntersect}). See docs/tech.md § "Geofencing".
 */
public final class FenceGeometry implements Serializable {
    private static final long serialVersionUID = 1L;

    public enum Shape { CIRCLE, POLYGON }

    public static final double EARTH_RADIUS_KM = 6371.0;

    static final double MIN_RADIUS_KM = 0.05;
    static final double MAX_RADIUS_KM = 100.0;
    static final int MIN_VERTICES = 3;
    static final int MAX_VERTICES = 100;
    static final double MIN_BOX_KM = 0.05;
    static final double MAX_BOX_KM = 200.0;

    private final Shape shape;
    private final double centerLat;
    private final double centerLng;
    private final double radiusKm;
    private final double[] lats;
    private final double[] lngs;
    private final double minLat;
    private final double maxLat;
    private final double minLng;
    private final double maxLng;

    private FenceGeometry(Shape shape, double centerLat, double centerLng, double radiusKm,
                          double[] lats, double[] lngs) {
        this.shape = shape;
        this.centerLat = centerLat;
        this.centerLng = centerLng;
        this.radiusKm = radiusKm;
        this.lats = lats;
        this.lngs = lngs;
        double loLat = Double.POSITIVE_INFINITY, hiLat = Double.NEGATIVE_INFINITY;
        double loLng = Double.POSITIVE_INFINITY, hiLng = Double.NEGATIVE_INFINITY;
        for (int i = 0; i < lats.length; i++) {
            loLat = Math.min(loLat, lats[i]);
            hiLat = Math.max(hiLat, lats[i]);
            loLng = Math.min(loLng, lngs[i]);
            hiLng = Math.max(hiLng, lngs[i]);
        }
        this.minLat = loLat;
        this.maxLat = hiLat;
        this.minLng = loLng;
        this.maxLng = hiLng;
    }

    public static double haversineKm(double lat1, double lng1, double lat2, double lng2) {
        double dLat = Math.toRadians(lat2 - lat1);
        double dLng = Math.toRadians(lng2 - lng1);
        double a = Math.sin(dLat / 2) * Math.sin(dLat / 2)
                + Math.cos(Math.toRadians(lat1)) * Math.cos(Math.toRadians(lat2))
                * Math.sin(dLng / 2) * Math.sin(dLng / 2);
        return 2 * EARTH_RADIUS_KM * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
    }

    /** Throws IllegalArgumentException (message contains "radius") unless 0.05 <= radiusKm <= 100. */
    public static FenceGeometry circle(double centerLat, double centerLng, double radiusKm) {
        if (!(radiusKm >= MIN_RADIUS_KM && radiusKm <= MAX_RADIUS_KM)) {
            throw new IllegalArgumentException("radius must be 0.05-100 km, got " + radiusKm);
        }
        if (!validPoint(centerLat, centerLng)) {
            throw new IllegalArgumentException("circle centre out of range");
        }
        return new FenceGeometry(Shape.CIRCLE, centerLat, centerLng, radiusKm, new double[0], new double[0]);
    }

    /** vertices: [lat, lng] pairs, closed implicitly. See the class comment for the check order. */
    public static FenceGeometry polygon(List<double[]> vertices) {
        if (vertices == null) throw new IllegalArgumentException("polygon needs 3-100 distinct vertices");
        List<double[]> pts = new ArrayList<>();
        for (double[] v : vertices) {
            if (v == null || v.length != 2 || !validPoint(v[0], v[1])) {
                throw new IllegalArgumentException("polygon vertices must be [lat, lng] in range");
            }
            if (!pts.isEmpty() && same(pts.get(pts.size() - 1), v)) continue;  // consecutive repeat
            pts.add(v);
        }
        while (pts.size() > 1 && same(pts.get(0), pts.get(pts.size() - 1))) pts.remove(pts.size() - 1);
        int n = pts.size();
        if (n < MIN_VERTICES || n > MAX_VERTICES) {
            throw new IllegalArgumentException("polygon needs 3-100 distinct vertices, got " + n);
        }
        double[] lats = new double[n];
        double[] lngs = new double[n];
        for (int i = 0; i < n; i++) {
            lats[i] = pts.get(i)[0];
            lngs[i] = pts.get(i)[1];
        }
        for (int i = 0; i < n; i++) {
            int j = (i + 1) % n;
            if (Math.abs(lngs[j] - lngs[i]) > 180.0) {
                throw new IllegalArgumentException("polygon edge crosses the antimeridian");
            }
        }
        FenceGeometry g = new FenceGeometry(Shape.POLYGON, 0, 0, 0, lats, lngs);
        double across = g.boundingBoxAcrossKm();
        if (!(across >= MIN_BOX_KM && across <= MAX_BOX_KM)) {
            throw new IllegalArgumentException("polygon bounding box must be 0.05-200 km across, got " + across);
        }
        for (int i = 0; i < n; i++) {
            int i2 = (i + 1) % n;
            for (int k = i + 1; k < n; k++) {
                int k2 = (k + 1) % n;
                if (k == i2 || k2 == i) continue;  // adjacent edges share a vertex
                if (Line2D.linesIntersect(lngs[i], lats[i], lngs[i2], lats[i2],
                        lngs[k], lats[k], lngs[k2], lats[k2])) {
                    throw new IllegalArgumentException("polygon edges self-intersect");
                }
            }
        }
        return g;
    }

    private static boolean same(double[] a, double[] b) {
        return a[0] == b[0] && a[1] == b[1];
    }

    private static boolean validPoint(double lat, double lng) {
        return Double.isFinite(lat) && Double.isFinite(lng) && Math.abs(lat) <= 90 && Math.abs(lng) <= 180;
    }

    public Shape shape() { return shape; }

    /** polygon: distinct vertices; circle: 0. */
    public int vertexCount() { return lats.length; }

    /** max(N-S extent, E-W extent at the box's middle latitude), km, on EARTH_RADIUS_KM. */
    public double boundingBoxAcrossKm() {
        if (shape == Shape.CIRCLE) return 2 * radiusKm;
        double midLat = (minLat + maxLat) / 2;
        double ns = haversineKm(minLat, minLng, maxLat, minLng);
        double ew = haversineKm(midLat, minLng, midLat, maxLng);
        return Math.max(ns, ew);
    }

    public boolean boundingBoxContains(double lat, double lng) {
        if (shape == Shape.CIRCLE) return haversineKm(centerLat, centerLng, lat, lng) <= radiusKm;
        return lat >= minLat && lat <= maxLat && lng >= minLng && lng <= maxLng;
    }

    /**
     * Distance from (lat, lng) to the fence's edge in km, 0 when inside (missed-arrival evidence, D6). Circle:
     * haversine to the centre minus the radius. Polygon: the nearest edge on a local equirectangular projection
     * around the point (good to well under the 100 m the evidence is rounded to for fences up to 200 km across).
     */
    public double distanceKm(double lat, double lng) {
        if (contains(lat, lng)) return 0.0;
        if (shape == Shape.CIRCLE) return Math.max(0.0, haversineKm(centerLat, centerLng, lat, lng) - radiusKm);
        double kx = Math.cos(Math.toRadians(lat)) * Math.toRadians(1.0) * EARTH_RADIUS_KM;
        double ky = Math.toRadians(1.0) * EARTH_RADIUS_KM;
        double best = Double.POSITIVE_INFINITY;
        int n = lats.length;
        for (int i = 0, j = n - 1; i < n; j = i++) {
            double ax = (lngs[j] - lng) * kx, ay = (lats[j] - lat) * ky;
            double bx = (lngs[i] - lng) * kx, by = (lats[i] - lat) * ky;
            best = Math.min(best, Line2D.ptSegDist(ax, ay, bx, by, 0.0, 0.0));
        }
        return best;
    }

    /** circle: haversine <= radius; polygon: bounding-box pre-check, then ray cast on lat/lng (PNPOLY). */
    public boolean contains(double lat, double lng) {
        if (shape == Shape.CIRCLE) return haversineKm(centerLat, centerLng, lat, lng) <= radiusKm;
        if (!boundingBoxContains(lat, lng)) return false;
        boolean inside = false;
        int n = lats.length;
        for (int i = 0, j = n - 1; i < n; j = i++) {
            if ((lats[i] > lat) != (lats[j] > lat)
                    && lng < (lngs[j] - lngs[i]) * (lat - lats[i]) / (lats[j] - lats[i]) + lngs[i]) {
                inside = !inside;
            }
        }
        return inside;
    }
}
