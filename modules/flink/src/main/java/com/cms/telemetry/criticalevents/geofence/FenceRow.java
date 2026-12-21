// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.io.Serializable;
import java.time.DateTimeException;
import java.time.OffsetDateTime;
import java.time.ZoneId;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.regex.Pattern;

/** One schema-2 fence row (spec D2) and its parser. */
public final class FenceRow implements Serializable {
    private static final long serialVersionUID = 1L;

    public enum Scope { VEHICLE, FLEET, ALL }

    static final Pattern GEOFENCE_ID = Pattern.compile("[A-Za-z0-9-]+");
    static final int MAX_NAME_LENGTH = 40;
    static final int MAX_RULES = 6;

    public final String geofenceId;
    public final Scope scope;
    public final String vehicleId;
    public final String fleetId;
    public final String name;
    public final String kind;
    public final ZoneId timezone;
    public final FenceGeometry geometry;
    public final List<FenceRule> rules;
    public final long version;
    public final long createdAtMs;

    public FenceRow(String geofenceId, Scope scope, String vehicleId, String fleetId, String name, String kind,
                    ZoneId timezone, FenceGeometry geometry, List<FenceRule> rules, long version, long createdAtMs) {
        this.geofenceId = geofenceId;
        this.scope = scope;
        this.vehicleId = vehicleId;
        this.fleetId = fleetId;
        this.name = name;
        this.kind = kind;
        this.timezone = timezone;
        this.geometry = geometry;
        this.rules = rules == null ? List.of() : Collections.unmodifiableList(new ArrayList<>(rules));
        this.version = version;
        this.createdAtMs = createdAtMs;
    }

    public static final class ParseResult implements Serializable {
        private static final long serialVersionUID = 1L;
        /** nullable: the whole fence was refused (or every rule was). */
        public final FenceRow row;
        /** never null. */
        public final List<FenceRefusal> refusals;

        ParseResult(FenceRow row, List<FenceRefusal> refusals) {
            this.row = row;
            this.refusals = Collections.unmodifiableList(new ArrayList<>(refusals));
        }
    }

    /** Thrown inside the parser for a whole-fence refusal. */
    private static final class Refused extends Exception {
        private static final long serialVersionUID = 1L;
        Refused(String reason) { super(reason, null, false, false); }
    }

    /** Parses one schema-2 DynamoDB item. row == null when the whole fence is refused. */
    public static ParseResult parse(Map<String, AttributeValue> item, FenceRuleBounds bounds) {
        String id = str(item, "geofenceId");
        try {
            if (id == null || !GEOFENCE_ID.matcher(id).matches()) {
                throw new Refused("geofenceId must be [A-Za-z0-9-]+");
            }
            Scope scope = parseScope(str(item, "scope"));
            String vehicleId = str(item, "vehicleId");
            String fleetId = str(item, "fleetId");
            if (scope == Scope.VEHICLE && isBlank(vehicleId)) throw new Refused("scope vehicle needs vehicleId");
            if (scope == Scope.FLEET && isBlank(fleetId)) throw new Refused("scope fleet needs fleetId");
            String name = checkName(str(item, "name"));
            FenceGeometry geometry = parseGeometry(item);
            ZoneId zone = parseZone(str(item, "timezone"));
            long version = parseLong(item, "version");
            long createdAtMs = parseCreatedAt(str(item, "createdAt"));

            List<FenceRefusal> ruleRefusals = new ArrayList<>();
            List<FenceRule> rules = new ArrayList<>();
            AttributeValue rulesAttr = item.get("rules");
            List<AttributeValue> ruleItems = rulesAttr != null && rulesAttr.hasL() ? rulesAttr.l() : List.of();
            if (ruleItems.isEmpty()) throw new Refused("rules: at least 1");
            if (ruleItems.size() > MAX_RULES) throw new Refused("rules: at most " + MAX_RULES);
            Set<String> seenTypes = new HashSet<>();
            for (AttributeValue r : ruleItems) {
                String type = r.hasM() ? str(r.m(), "type") : null;
                if (type != null && !seenTypes.add(type)) throw new Refused("duplicate rule type " + type);
            }
            boolean needsZone = false;
            for (AttributeValue r : ruleItems) {
                Map<String, AttributeValue> rm = r.hasM() ? r.m() : Map.of();
                String type = str(rm, "type");
                AttributeValue hoursAttr = rm.get("active_hours");
                if (hoursAttr != null || "arrival".equals(type)) needsZone = true;
                parseRule(id, type, rm, hoursAttr, bounds, rules, ruleRefusals);
            }
            if (needsZone && zone == null) throw new Refused("timezone missing or not a valid IANA zone");
            if (rules.isEmpty()) return new ParseResult(null, ruleRefusals);
            FenceRow row = new FenceRow(id, scope, scope == Scope.FLEET ? null : vehicleId,
                    scope == Scope.FLEET ? fleetId : null, name, str(item, "kind"), zone, geometry, rules,
                    version, createdAtMs);
            return new ParseResult(row, ruleRefusals);
        } catch (Refused e) {
            return new ParseResult(null, List.of(new FenceRefusal(id, null, e.getMessage())));
        }
    }

    private static void parseRule(String id, String type, Map<String, AttributeValue> rm, AttributeValue hoursAttr,
                                  FenceRuleBounds bounds, List<FenceRule> rules, List<FenceRefusal> refusals) {
        if (!bounds.allows(type)) {
            refusals.add(new FenceRefusal(id, type, "unknown rule type"));
            return;
        }
        Map<String, Double> params = new LinkedHashMap<>();
        for (Map.Entry<String, double[]> p : bounds.paramsOf(type).entrySet()) {
            Double v = num(rm.get(p.getKey()));
            double[] mm = p.getValue();
            if (v == null || !(v >= mm[0] && v <= mm[1])) {
                refusals.add(new FenceRefusal(id, type, p.getKey() + " out of bounds"));
                return;
            }
            params.put(p.getKey(), v);
        }
        ActiveHours hours = null;
        if ("arrival".equals(type)) {
            // D3/D6: the arrival window is the rule's own days/start/end (the commands API writes them at the
            // rule's top level, with window_minutes derived from them); an active_hours map on it is not used.
            try {
                List<String> days = new ArrayList<>();
                AttributeValue d = rm.get("days");
                if (d != null && d.hasL()) for (AttributeValue x : d.l()) days.add(x.s());
                hours = ActiveHours.parse(days, str(rm, "start"), str(rm, "end"));
            } catch (IllegalArgumentException | NullPointerException e) {
                refusals.add(new FenceRefusal(id, type, "arrival window invalid: " + e.getMessage()));
                return;
            }
            long minutes = Math.floorMod(
                    hours.end().toSecondOfDay() / 60 - hours.start().toSecondOfDay() / 60, 1440);
            double[] wm = bounds.paramsOf(type).get("window_minutes");
            // security g7 c1 S2: no window_minutes bounds on the catalog row refuses the rule (D5 fail-visible)
            if (wm == null || !(minutes >= wm[0] && minutes <= wm[1])) {
                refusals.add(new FenceRefusal(id, type, "window_minutes out of bounds"));
                return;
            }
            rules.add(new FenceRule(type, params, hours));
            return;
        }
        if (hoursAttr != null) {
            try {
                Map<String, AttributeValue> hm = hoursAttr.hasM() ? hoursAttr.m() : Map.of();
                List<String> days = new ArrayList<>();
                AttributeValue d = hm.get("days");
                if (d != null && d.hasL()) for (AttributeValue x : d.l()) days.add(x.s());
                hours = ActiveHours.parse(days, str(hm, "start"), str(hm, "end"));
            } catch (IllegalArgumentException | NullPointerException e) {
                refusals.add(new FenceRefusal(id, type, "active_hours invalid: " + e.getMessage()));
                return;
            }
        }
        rules.add(new FenceRule(type, params, hours));
    }

    private static Scope parseScope(String s) throws Refused {
        if ("vehicle".equals(s)) return Scope.VEHICLE;
        if ("fleet".equals(s)) return Scope.FLEET;
        if ("all".equals(s)) return Scope.ALL;
        throw new Refused("scope must be vehicle, fleet or all");
    }

    /** Returns the trimmed name or refuses the fence (reason contains "name"). */
    static String checkName(String raw) throws Refused {
        if (raw == null) throw new Refused("name missing");
        String name = raw.strip();  // not trim(): trim() also eats control characters such as \u0007
        if (name.isEmpty()) throw new Refused("name empty");
        if (name.length() > MAX_NAME_LENGTH) throw new Refused("name longer than 40 characters");
        for (int i = 0; i < name.length(); i++) {
            char c = name.charAt(i);
            if (Character.isISOControl(c) || Character.getType(c) == Character.FORMAT
                    || Character.getType(c) == Character.UNASSIGNED
                    || Character.getType(c) == Character.LINE_SEPARATOR      // keeps the name single-line
                    || Character.getType(c) == Character.PARAGRAPH_SEPARATOR
                    || Character.getType(c) == Character.PRIVATE_USE
                    || Character.isSurrogate(c)) {
                throw new Refused("name has a non-printable character");
            }
            if (c == '<' || c == '>' || c == '{' || c == '}') throw new Refused("name contains <>{}");
        }
        if (name.contains("://")) throw new Refused("name contains a URL");
        return name;
    }

    private static FenceGeometry parseGeometry(Map<String, AttributeValue> item) throws Refused {
        String shape = str(item, "shape");
        try {
            if ("circle".equals(shape)) {
                Double lat = num(item.get("centerLat"));
                Double lng = num(item.get("centerLng"));
                Double r = num(item.get("radiusKm"));
                if (lat == null || lng == null) throw new Refused("circle needs centerLat and centerLng");
                if (r == null) throw new Refused("radius missing");
                return FenceGeometry.circle(lat, lng, r);
            }
            if ("polygon".equals(shape)) {
                AttributeValue poly = item.get("polygon");
                if (poly == null || !poly.hasL()) throw new Refused("polygon vertices missing");
                List<double[]> vertices = new ArrayList<>();
                for (AttributeValue v : poly.l()) {
                    if (!v.hasL() || v.l().size() != 2) throw new Refused("polygon vertices must be [lat, lng]");
                    Double lat = num(v.l().get(0));
                    Double lng = num(v.l().get(1));
                    if (lat == null || lng == null) throw new Refused("polygon vertices must be numbers");
                    vertices.add(new double[]{lat, lng});
                }
                return FenceGeometry.polygon(vertices);
            }
        } catch (IllegalArgumentException e) {
            throw new Refused(e.getMessage());
        }
        throw new Refused("shape must be circle or polygon");
    }

    private static ZoneId parseZone(String tz) {
        if (tz == null || tz.isEmpty()) return null;
        try {
            return ZoneId.of(tz);
        } catch (DateTimeException e) {
            return null;
        }
    }

    private static long parseLong(Map<String, AttributeValue> item, String key) throws Refused {
        AttributeValue av = item.get(key);
        try {
            if (av != null && av.n() != null) return Long.parseLong(av.n());
        } catch (NumberFormatException ignored) {
            // fall through
        }
        throw new Refused(key + " missing or not an integer");
    }

    private static long parseCreatedAt(String s) throws Refused {
        if (s == null) throw new Refused("createdAt missing");
        try {
            return OffsetDateTime.parse(s).toInstant().toEpochMilli();
        } catch (DateTimeException e) {
            throw new Refused("createdAt not ISO-8601 with offset");
        }
    }

    private static boolean isBlank(String s) {
        return s == null || s.trim().isEmpty();
    }

    static String str(Map<String, AttributeValue> item, String key) {
        AttributeValue av = item.get(key);
        return av != null ? av.s() : null;
    }

    static Double num(AttributeValue av) {
        if (av == null || av.n() == null) return null;
        try {
            double d = Double.parseDouble(av.n());
            return Double.isFinite(d) ? d : null;
        } catch (NumberFormatException e) {
            return null;
        }
    }
}
