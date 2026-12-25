// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.time.Instant;
import java.time.ZoneId;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * Shared test fixtures for the geofence tests (T2.2). Builds schema-2 DynamoDB items (spec D2) and rows built with the
 * {@link FenceRow} constructor (README-interfaces.md). All values are literals.
 */
final class FenceFixtures {
    private FenceFixtures() {}

    // Seattle depot, 1 km circle. IN is the centre; OUT is 0.018 deg north (about 2.0 km).
    static final double C_LAT = 47.6062;
    static final double C_LNG = -122.3321;
    static final double IN_LAT = 47.6062;
    static final double IN_LNG = -122.3321;
    static final double OUT_LAT = 47.6242;
    static final double OUT_LNG = -122.3321;

    static final ZoneId LONDON = ZoneId.of("Europe/London");

    // ── DynamoDB attribute helpers ───────────────────────────────────────────

    static AttributeValue s(String v) { return AttributeValue.builder().s(v).build(); }
    static AttributeValue n(String v) { return AttributeValue.builder().n(v).build(); }
    static AttributeValue n(double v) { return AttributeValue.builder().n(String.valueOf(v)).build(); }
    static AttributeValue b(boolean v) { return AttributeValue.builder().bool(v).build(); }
    static AttributeValue l(List<AttributeValue> v) { return AttributeValue.builder().l(v).build(); }
    static AttributeValue m(Map<String, AttributeValue> v) { return AttributeValue.builder().m(v).build(); }

    static AttributeValue rule(String type) {
        Map<String, AttributeValue> r = new LinkedHashMap<>();
        r.put("type", s(type));
        return m(r);
    }

    static AttributeValue ruleWith(String type, String param, String value) {
        Map<String, AttributeValue> r = new LinkedHashMap<>();
        r.put("type", s(type));
        r.put(param, n(value));
        return m(r);
    }

    static AttributeValue ruleWithHours(String type, List<String> days, String start, String end) {
        Map<String, AttributeValue> hours = new LinkedHashMap<>();
        List<AttributeValue> d = new ArrayList<>();
        for (String day : days) d.add(s(day));
        hours.put("days", l(d));
        hours.put("start", s(start));
        hours.put("end", s(end));
        Map<String, AttributeValue> r = new LinkedHashMap<>();
        r.put("type", s(type));
        r.put("active_hours", m(hours));
        return m(r);
    }

    /** A valid schema-2, active, vehicle-scoped 1 km circle with one {@code enter} rule. */
    static Map<String, AttributeValue> circleItem(String geofenceId, String vehicleId, String createdAt) {
        Map<String, AttributeValue> item = new LinkedHashMap<>();
        item.put("geofenceId", s(geofenceId));
        item.put("schemaVersion", n("2"));
        item.put("scope", s("vehicle"));
        item.put("vehicleId", s(vehicleId));
        item.put("name", s("Depot " + geofenceId));
        item.put("shape", s("circle"));
        item.put("centerLat", n("47.6062"));
        item.put("centerLng", n("-122.3321"));
        item.put("radiusKm", n("1.0"));
        item.put("rules", l(List.of(rule("enter"))));
        item.put("active", b(true));
        item.put("createdAt", s(createdAt));
        item.put("version", n("1"));
        return item;
    }

    static Map<String, AttributeValue> fleetItem(String geofenceId, String fleetId, String createdAt) {
        Map<String, AttributeValue> item = circleItem(geofenceId, "unused", createdAt);
        item.remove("vehicleId");
        item.put("scope", s("fleet"));
        item.put("fleetId", s(fleetId));
        return item;
    }

    static Map<String, AttributeValue> allItem(String geofenceId, String createdAt) {
        Map<String, AttributeValue> item = circleItem(geofenceId, "ALL", createdAt);
        item.put("scope", s("all"));
        return item;
    }

    static Map<String, AttributeValue> polygonItem(String geofenceId, String vehicleId, double[][] vertices) {
        Map<String, AttributeValue> item = circleItem(geofenceId, vehicleId, "2026-12-01T00:00:00+00:00");
        item.remove("centerLat");
        item.remove("centerLng");
        item.remove("radiusKm");
        item.put("shape", s("polygon"));
        List<AttributeValue> poly = new ArrayList<>();
        for (double[] v : vertices) poly.add(l(List.of(n(v[0]), n(v[1]))));
        item.put("polygon", l(poly));
        return item;
    }

    /** Bounds as the six catalog rows would give them (spec D3). */
    static FenceRuleBounds bounds() {
        Map<String, Map<String, double[]>> m = new LinkedHashMap<>();
        m.put("enter", Map.of());
        m.put("exit", Map.of());
        m.put("dwell", Map.of("minutes", new double[]{5, 1440}));
        m.put("speed", Map.of("limit_kph", new double[]{5, 130}));
        return new FenceRuleBounds(m);
    }

    // ── rows built with the constructor (for FenceState / FenceEvaluator tests) ──

    static FenceRow circleRow(String geofenceId, String name, long version, List<FenceRule> rules, ZoneId zone) {
        return new FenceRow(geofenceId, FenceRow.Scope.VEHICLE, "V1", null, name, "depot", zone,
                FenceGeometry.circle(C_LAT, C_LNG, 1.0), rules, version,
                Instant.parse("2026-12-01T00:00:00Z").toEpochMilli());
    }

    static FenceRule enterRule() { return new FenceRule("enter", Map.of(), null); }
    static FenceRule exitRule() { return new FenceRule("exit", Map.of(), null); }

    static FenceReading in(long carTimeMs) { return new FenceReading("V1", carTimeMs, IN_LAT, IN_LNG); }
    static FenceReading out(long carTimeMs) { return new FenceReading("V1", carTimeMs, OUT_LAT, OUT_LNG); }
}
