// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.time.Instant;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;

/**
 * Geofencing T5.1 replay fixtures, built in code (spec 2026-12-12-geofencing D2-D4, D7). They carry coordinates, so
 * they are deliberately NOT files under {@code critical-events/replay/}: that set stays location-free and
 * {@code CriticalEventReplayTest.noLocationKeysInAnyRecord} keeps guarding it.
 *
 * <p>Records are simulator-shaped ({@code vehicleId}, {@code timestamp} = car time, {@code lat}, {@code lng}) and
 * already in VSS units for the {@code ce2aCatalog}: {@code speed} km/h (signal 66), {@code ignitionOn} 1/0 (signal
 * 60). One record every 15 s, the default feed. All coordinates, times and thresholds are literals.
 *
 * <p>Layout (vehicle-scoped fences, each with one rule type so a fixture's event is unambiguous; circles are 3.7 km or
 * more apart, so a drive near one never touches another):
 * <pre>
 *   gf-enter  circle (47.650, -122.300) r 0.5 km   enter
 *   gf-exit   circle (47.650, -122.250) r 0.5 km   exit
 *   gf-dwell  circle (47.650, -122.200) r 0.5 km   dwell minutes 10
 *   gf-speed  circle (47.650, -122.150) r 1.0 km   speed limit_kph 50
 *   gf-hours  circle (47.650, -122.100) r 0.5 km   enter, active_hours MON..SUN 08:00-18:00 America/Los_Angeles
 *   gf-poly   L-shaped polygon, bbox lat 47.700..47.715, lng -122.300..-122.280   enter
 * </pre>
 */
final class FenceReplayFixtures {
    private FenceReplayFixtures() {}

    static final String GF_ENTER = "gf-enter";
    static final String GF_EXIT = "gf-exit";
    static final String GF_DWELL = "gf-dwell";
    static final String GF_SPEED = "gf-speed";
    static final String GF_HOURS = "gf-hours";
    static final String GF_POLY = "gf-poly";
    static final List<String> FENCE_IDS = List.of(GF_ENTER, GF_EXIT, GF_DWELL, GF_SPEED, GF_HOURS, GF_POLY);

    static final String ENTER = "critical_event.geofence_enter";
    static final String EXIT = "critical_event.geofence_exit";
    static final String DWELL = "critical_event.geofence_dwell";
    static final String SPEED = "critical_event.geofence_speed";
    static final String MISSED_ARRIVAL = "critical_event.geofence_missed_arrival";
    static final String MOVED = "critical_event.vehicle_moved";
    static final List<String> FENCE_EVENT_IDS = List.of(ENTER, EXIT, DWELL, SPEED, MISSED_ARRIVAL);

    /** Wednesday 2026-12-16 10:00 PST (inside gf-hours' 08:00-18:00). */
    static final long T_DAY = Instant.parse("2026-12-16T18:00:00Z").toEpochMilli();
    /** Wednesday 2026-12-16 21:00 PST (outside gf-hours' 08:00-18:00). */
    static final long T_NIGHT = Instant.parse("2026-12-17T05:00:00Z").toEpochMilli();
    static final long STEP_MS = 15_000L;

    static final String VEHICLE = "FENCE-REPLAY-00001";

    // Points (lat, lng). "S" points are 0.010 deg (1.1 km) south of a circle's centre: outside its 0.5 km radius.
    static final double[] ENTER_C = {47.650, -122.300};
    static final double[] ENTER_S = {47.640, -122.300};
    static final double[] EXIT_C = {47.650, -122.250};
    static final double[] EXIT_S = {47.640, -122.250};
    static final double[] DWELL_C = {47.650, -122.200};
    static final double[] DWELL_S = {47.640, -122.200};
    static final double[] SPEED_C = {47.650, -122.150};
    /** 0.020 deg (2.2 km) south: outside the 1.0 km speed circle. */
    static final double[] SPEED_S = {47.630, -122.150};
    static final double[] HOURS_C = {47.650, -122.100};
    static final double[] HOURS_S = {47.640, -122.100};
    /** South of the L, outside its bounding box. */
    static final double[] POLY_S = {47.695, -122.290};
    /** In the L's bottom bar. */
    static final double[] POLY_IN = {47.7025, -122.290};
    /** The L's notch: inside the bounding box, outside the polygon. */
    static final double[] POLY_NOTCH = {47.710, -122.285};
    /** Tow-away parking spot, far from every fence. */
    static final double[] PARK = {47.580, -122.350};

    // ── fence rows (schema 2, as the API writes them) ────────────────────────

    private static AttributeValue s(String v) { return AttributeValue.builder().s(v).build(); }
    private static AttributeValue n(String v) { return AttributeValue.builder().n(v).build(); }
    private static AttributeValue l(List<AttributeValue> v) { return AttributeValue.builder().l(v).build(); }
    private static AttributeValue m(Map<String, AttributeValue> v) { return AttributeValue.builder().m(v).build(); }

    private static AttributeValue rule(String type, String param, String value) {
        Map<String, AttributeValue> r = new LinkedHashMap<>();
        r.put("type", s(type));
        if (param != null) r.put(param, n(value));
        return m(r);
    }

    private static Map<String, AttributeValue> base(String gf, String vehicleId, String name, AttributeValue rule) {
        Map<String, AttributeValue> item = new LinkedHashMap<>();
        item.put("geofenceId", s(gf));
        item.put("schemaVersion", n("2"));
        item.put("scope", s("vehicle"));
        item.put("vehicleId", s(vehicleId));
        item.put("name", s(name));
        item.put("rules", l(List.of(rule)));
        item.put("active", AttributeValue.builder().bool(true).build());
        item.put("createdAt", s("2026-12-01T00:00:00+00:00"));
        item.put("version", n("1"));
        return item;
    }

    private static Map<String, AttributeValue> circle(String gf, String vehicleId, String name, String lat, String lng,
                                                      String radiusKm, AttributeValue rule) {
        Map<String, AttributeValue> item = base(gf, vehicleId, name, rule);
        item.put("shape", s("circle"));
        item.put("centerLat", n(lat));
        item.put("centerLng", n(lng));
        item.put("radiusKm", n(radiusKm));
        return item;
    }

    /** The six fences of the layout, scoped to {@code vehicleId}. */
    static List<Map<String, AttributeValue>> fences(String vehicleId) {
        List<Map<String, AttributeValue>> out = new ArrayList<>();
        out.add(circle(GF_ENTER, vehicleId, "Enter Yard", "47.650", "-122.300", "0.5", rule("enter", null, null)));
        out.add(circle(GF_EXIT, vehicleId, "Exit Yard", "47.650", "-122.250", "0.5", rule("exit", null, null)));
        out.add(circle(GF_DWELL, vehicleId, "Dwell Yard", "47.650", "-122.200", "0.5",
                rule("dwell", "minutes", "10")));
        out.add(circle(GF_SPEED, vehicleId, "School Zone", "47.650", "-122.150", "1.0",
                rule("speed", "limit_kph", "50")));

        Map<String, AttributeValue> hours = new LinkedHashMap<>();
        List<AttributeValue> days = new ArrayList<>();
        for (String d : List.of("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")) days.add(s(d));
        hours.put("days", l(days));
        hours.put("start", s("08:00"));
        hours.put("end", s("18:00"));
        Map<String, AttributeValue> hoursRule = new LinkedHashMap<>();
        hoursRule.put("type", s("enter"));
        hoursRule.put("active_hours", m(hours));
        Map<String, AttributeValue> h = circle(GF_HOURS, vehicleId, "Day Depot", "47.650", "-122.100", "0.5",
                m(hoursRule));
        h.put("timezone", s("America/Los_Angeles"));
        out.add(h);

        Map<String, AttributeValue> p = base(GF_POLY, vehicleId, "L Lot", rule("enter", null, null));
        p.put("shape", s("polygon"));
        double[][] v = {
            {47.700, -122.300}, {47.700, -122.280}, {47.705, -122.280},
            {47.705, -122.295}, {47.715, -122.295}, {47.715, -122.300}};
        List<AttributeValue> poly = new ArrayList<>();
        for (double[] xy : v) poly.add(l(List.of(n(String.valueOf(xy[0])), n(String.valueOf(xy[1])))));
        p.put("polygon", l(poly));
        out.add(p);
        return out;
    }

    // ── catalog rows (the six D8 rows; bounds need all five fence rule types) ──

    private static Map<String, AttributeValue> catalogRow(String eventId, String fenceRule, String severity,
                                                          String delivery, String addressee, String param,
                                                          String min, String max) {
        Map<String, AttributeValue> r = new LinkedHashMap<>();
        r.put("event_id", s(eventId));
        r.put("kind", s("event"));
        r.put("family", s("geofence"));
        r.put("severity", s(severity));
        r.put("delivery", s(delivery));
        r.put("addressee", s(addressee));
        if (fenceRule != null) r.put("fence_rule", s(fenceRule));
        Map<String, AttributeValue> pb = new LinkedHashMap<>();
        if (param != null) pb.put(param, m(Map.of("min", n(min), "max", n(max))));
        r.put("param_bounds", m(pb));
        r.put("enabled", AttributeValue.builder().bool(true).build());
        return r;
    }

    static List<Map<String, AttributeValue>> catalogRows() {
        return List.of(
                catalogRow(ENTER, "enter", "info", "record", "fleet", null, null, null),
                catalogRow(EXIT, "exit", "info", "record", "fleet", null, null, null),
                catalogRow(DWELL, "dwell", "info", "record", "fleet", "minutes", "5", "1440"),
                catalogRow(SPEED, "speed", "high", "notice", "driver", "limit_kph", "5", "130"),
                catalogRow(MISSED_ARRIVAL, "arrival", "info", "record", "fleet", "window_minutes", "1", "720"),
                catalogRow(MOVED, null, "high", "notice", "owner_or_fleet", null, null, null));
    }

    /** Scanner over a static registry (the operator may be serialized). Table "rules" → catalog rows. */
    static final class Scanner implements EventRuleSource.TableScanner {
        private static final long serialVersionUID = 1L;
        static final Map<String, List<Map<String, AttributeValue>>> FENCES = new ConcurrentHashMap<>();
        static final Map<String, List<Map<String, AttributeValue>>> RULES = new ConcurrentHashMap<>();
        final String id;
        Scanner(String id) { this.id = id; }
        @Override
        public List<Map<String, AttributeValue>> scanAll(String tableName) {
            if ("rules".equals(tableName)) return RULES.getOrDefault(id, List.of());
            return FENCES.getOrDefault(id, List.of());
        }
    }

    // ── drives ───────────────────────────────────────────────────────────────

    private static final ObjectMapper M = new ObjectMapper();

    /** One code-built drive: 15 s cadence from its start time. */
    static final class Drive {
        final String name;
        final List<JsonNode> records = new ArrayList<>();
        private long t;

        Drive(String name, long startCarMs) {
            this.name = name;
            this.t = startCarMs;
        }

        /** {@code n} readings at one point. */
        Drive at(double[] p, int n, double kph, boolean ignitionOn) {
            for (int i = 0; i < n; i++) add(p[0], p[1], kph, ignitionOn);
            return this;
        }

        /** {@code n} readings from {@code a} (exclusive) to {@code b} (inclusive), evenly spaced. */
        Drive line(double[] a, double[] b, int n, double kph, boolean ignitionOn) {
            for (int i = 1; i <= n; i++) {
                add(a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n, kph, ignitionOn);
            }
            return this;
        }

        /** Car time of the {@code i}-th record (0-based). */
        long carTimeOf(int i) { return records.get(i).get("timestamp").asLong(); }

        private void add(double lat, double lng, double kph, boolean ignitionOn) {
            ObjectNode r = M.createObjectNode();
            r.put("vehicleId", VEHICLE);
            r.put("timestamp", t);
            r.put("lat", lat);
            r.put("lng", lng);
            r.put("speed", kph);
            r.put("ignitionOn", ignitionOn ? 1 : 0);
            records.add(r);
            t += STEP_MS;
        }
    }

    // Positive fixtures: each fires its fence rule exactly once.

    /** 4 readings south of gf-enter, then 8 at its centre. ENTERED on the 2nd inside reading (record 5). */
    static Drive enterPositive() {
        return new Drive("fence_enter_positive", T_DAY).at(ENTER_S, 4, 30, true).at(ENTER_C, 8, 20, true);
    }

    /** Starts inside gf-exit (side learned, no event), then 8 readings south of it: EXITED on record 5. */
    static Drive exitPositive() {
        return new Drive("fence_exit_positive", T_DAY).at(EXIT_C, 4, 20, true).at(EXIT_S, 8, 30, true);
    }

    /**
     * 4 south of gf-dwell, then 48 inside (12 min). Side INSIDE from record 5; dwell (10 min) opens on the reading
     * exactly 600 s later (record 45), then 2 readings outside clear it.
     */
    static Drive dwellPositive() {
        return new Drive("fence_dwell_positive", T_DAY).at(DWELL_S, 4, 30, true).at(DWELL_C, 48, 0, true)
                .at(DWELL_S, 2, 30, true);
    }

    /**
     * 4 south of gf-speed, 4 inside at 40 km/h, 4 at 80 km/h (45 s over the 50 km/h limit, 4 readings), 6 at 40 km/h
     * (the 30 s clear), then out.
     */
    static Drive speedPositive() {
        return new Drive("fence_speed_positive", T_DAY).at(SPEED_S, 4, 40, true).at(SPEED_C, 4, 40, true)
                .at(SPEED_C, 4, 80, true).at(SPEED_C, 6, 40, true).at(SPEED_S, 2, 40, true);
    }

    /** Enters gf-hours at 10:00 local (inside 08:00-18:00). */
    static Drive hoursPositive() {
        return new Drive("fence_active_hours_positive", T_DAY).at(HOURS_S, 4, 30, true).at(HOURS_C, 8, 20, true);
    }

    /** Enters the L polygon's bottom bar. */
    static Drive polygonPositive() {
        return new Drive("fence_polygon_positive", T_DAY).at(POLY_S, 4, 30, true).at(POLY_IN, 8, 20, true);
    }

    /**
     * Parked: 2 readings ignition on, 4 ignition off and still (anchor set), then towed with ignition off at
     * 27 km/h, 0.001 deg (111 m) north per reading for 10 readings (150 s, 1.1 km), then still for 11 min (the 10 min
     * stationary clear).
     */
    static Drive movedPositive() {
        Drive d = new Drive("vehicle_moved_positive", T_DAY).at(PARK, 2, 0, true).at(PARK, 4, 0, false);
        double[] towed = {PARK[0] + 0.010, PARK[1]};
        d.line(PARK, towed, 10, 27, false);
        return d.at(towed, 44, 0, false);
    }

    // Quiet fixtures: no fence event.

    /** A 20 min drive, ignition on, along lat 47.620 (3.3 km south of every circle), lng -122.400 to -122.050. */
    static Drive normalDriveNoCrossings() {
        return new Drive("fence_quiet_normal_drive", T_DAY)
                .line(new double[]{47.620, -122.405}, new double[]{47.620, -122.050}, 80, 70, true);
    }

    /** South of gf-enter with ONE GPS jump to its centre between outside readings (hysteresis, D4). */
    static Drive gpsJumpIntoEnterFence() {
        return new Drive("fence_quiet_gps_jump", T_DAY).at(ENTER_S, 4, 30, true).at(ENTER_C, 1, 30, true)
                .at(ENTER_S, 6, 30, true);
    }

    /** Side INSIDE gf-dwell for 570 s (record 5 to record 43), 30 s short of the 10 min dwell, then out. */
    static Drive dwellShortStay() {
        return new Drive("fence_quiet_dwell_short", T_DAY).at(DWELL_S, 4, 30, true).at(DWELL_C, 40, 0, true)
                .at(DWELL_S, 4, 30, true);
    }

    /** Inside gf-speed at exactly the 50 km/h limit for 2 min, with one 90 km/h reading (1 reading, no hold). */
    static Drive speedAtLimit() {
        return new Drive("fence_quiet_speed_at_limit", T_DAY).at(SPEED_S, 4, 50, true).at(SPEED_C, 4, 50, true)
                .at(SPEED_C, 1, 90, true).at(SPEED_C, 4, 50, true).at(SPEED_S, 2, 50, true);
    }

    /** The {@link #hoursPositive} drive at 21:00 local: outside gf-hours' active hours. */
    static Drive hoursOutside() {
        return new Drive("fence_quiet_outside_active_hours", T_NIGHT).at(HOURS_S, 4, 30, true)
                .at(HOURS_C, 8, 20, true);
    }

    /** Into the L polygon's notch: inside its bounding box, outside the polygon. */
    static Drive polygonNotch() {
        return new Drive("fence_quiet_polygon_notch", T_DAY).at(POLY_S, 4, 30, true).at(POLY_NOTCH, 8, 20, true);
    }

    /** Parked with ignition off for 20 min: speed 0, GPS jitter of 0.0003 deg (33 m) around the spot. */
    static Drive parkedJitter() {
        Drive d = new Drive("vehicle_moved_quiet_parked", T_DAY).at(PARK, 2, 0, true);
        for (int i = 0; i < 80; i++) {
            double j = (i % 2 == 0 ? 0.0003 : -0.0003);
            d.at(new double[]{PARK[0] + j, PARK[1] - j}, 1, 0, false);
        }
        return d;
    }
}
