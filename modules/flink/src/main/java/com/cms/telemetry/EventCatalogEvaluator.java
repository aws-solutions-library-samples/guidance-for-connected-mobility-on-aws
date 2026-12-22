package com.cms.telemetry;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.io.Serializable;
import java.util.*;
import java.util.concurrent.ConcurrentHashMap;

/**
 * Evaluates telemetry against rules loaded from the event catalog (DynamoDB).
 * The event catalog is the single source of truth for all detection rules.
 * 
 * Rules are loaded at startup and refreshed periodically.
 * No hardcoded thresholds — everything comes from the catalog.
 */
public class EventCatalogEvaluator implements Serializable {

    private static final Logger LOG = LoggerFactory.getLogger(EventCatalogEvaluator.class);
    private static final ObjectMapper mapper = new ObjectMapper();
    private static final long REFRESH_INTERVAL_MS = 5 * 60 * 1000; // 5 minutes

    private final String catalogTableName;
    private final String categoryFilter;
    /**
     * Vehicle registry table (key {@code vehicleId}, attribute {@code fuelType}). Null turns
     * powertrain scoping off: every rule applies to every car, as before 2026-11-11.
     */
    private final String vehiclesTableName;
    private transient List<EventRule> rules;
    private transient long lastRefresh = 0;
    /** vehicleId → registry fuelType (null = unknown), with an expiry. */
    private transient Map<String, FuelTypeEntry> fuelTypeCache;

    /**
     * Registry fuel types with no combustion engine (compared trimmed, lower case). A rule
     * tagged {@code requires_engine} is skipped only for these; hybrids, combustion cars and
     * cars whose fuel type is missing or unreadable keep every rule.
     */
    static final Set<String> NO_ENGINE_FUEL_TYPES = Set.of("electric", "ev", "bev");
    static final long FUEL_TYPE_TTL_MS = 10 * 60 * 1000;
    static final long FUEL_TYPE_UNKNOWN_TTL_MS = 60 * 1000;
    private static final int FUEL_TYPE_CACHE_MAX = 50_000;

    public EventCatalogEvaluator(String catalogTableName) {
        this(catalogTableName, "maintenance", null);
    }

    public EventCatalogEvaluator(String catalogTableName, String categoryFilter) {
        this(catalogTableName, categoryFilter, null);
    }

    public EventCatalogEvaluator(String catalogTableName, String categoryFilter, String vehiclesTableName) {
        this.catalogTableName = catalogTableName;
        this.categoryFilter = categoryFilter;
        this.vehiclesTableName = vehiclesTableName;
    }

    /** Clock, overridable in tests. */
    long nowMs() {
        return System.currentTimeMillis();
    }

    /**
     * Evaluate telemetry JSON against all catalog rules.
     * Returns list of triggered alerts.
     *
     * A rule whose catalog row has {@code requires_engine: true} (BOOL) raises nothing for a car
     * whose registry {@code fuelType} is electric: an EV's frames can carry 0 for an engine signal
     * (turbo boost), which a {@code <} rule reads as a fault. The registry is read only when such a
     * rule would raise, and cached per car.
     */
    public List<MaintenanceProcessor.MaintenanceAlert> evaluate(String telemetryJson, DynamoDbClient client) {
        return evaluate(telemetryJson, client, null);
    }

    /**
     * As {@link #evaluate(String, DynamoDbClient)}; {@code clearOut}, when not null, also receives
     * the event_id of every simple rule this reading evaluated clear: at least one of its fields
     * was read (present, and not skipped as an engine-off zero) and none crossed the threshold.
     * A rule whose fields are all absent says nothing, and composite rules never report clear.
     * MaintenanceProcessor uses it to end a no-DTC catalog episode (issue
     * 2026-12-08-catalog-alert-once-per-car).
     */
    public List<MaintenanceProcessor.MaintenanceAlert> evaluate(String telemetryJson, DynamoDbClient client,
                                                                Set<String> clearOut) {
        return evaluate(telemetryJson, client, clearOut, null, null);
    }

    /**
     * As {@link #evaluate(String, DynamoDbClient, Set)}, and per tire rule ({@link #isTireRule}) the
     * wheels this reading said something about, as {@link #wheelKey}s:
     * {@code clearWheelsOut} gets, for every tire rule put in {@code clearOut}, the wheels it read
     * clear with a numeric value; {@code crossedWheelsOut} gets, for every tire rule that raised,
     * every wheel that crossed (the alert names only the first). MaintenanceProcessor ends a tire
     * episode only once every wheel that raised it has read clear
     * (issues/2026-12-12-flat-tire-missing-wheel-clear/). Either map may be null.
     */
    public List<MaintenanceProcessor.MaintenanceAlert> evaluate(String telemetryJson, DynamoDbClient client,
                                                                Set<String> clearOut,
                                                                Map<String, Set<String>> clearWheelsOut,
                                                                Map<String, Set<String>> crossedWheelsOut) {
        refreshIfNeeded(client);
        List<MaintenanceProcessor.MaintenanceAlert> alerts = new ArrayList<>();
        if (rules == null || rules.isEmpty()) return alerts;

        try {
            JsonNode json = mapper.readTree(telemetryJson);
            String vehicleId = json.path("vehicleId").asText("");
            Boolean noEngine = null; // read at most once per message

            for (EventRule rule : rules) {
                try {
                    List<MaintenanceProcessor.MaintenanceAlert> raised = new ArrayList<>(1);
                    if (rule.conditionType.equals("simple")) {
                        Set<String> clearWheels = new HashSet<>();
                        Set<String> crossedWheels = new HashSet<>();
                        boolean readClear = evaluateSimple(json, rule, raised, clearWheels, crossedWheels);
                        if (readClear && clearOut != null) clearOut.add(rule.eventId);
                        if (rule.tireRule) {
                            if (readClear && clearWheelsOut != null) clearWheelsOut.put(rule.eventId, clearWheels);
                            if (!raised.isEmpty() && crossedWheelsOut != null) crossedWheelsOut.put(rule.eventId, crossedWheels);
                        }
                    } else if (rule.conditionType.equals("composite")) {
                        evaluateComposite(json, rule, raised);
                    }
                    if (raised.isEmpty()) continue;
                    if (rule.requiresEngine) {
                        if (noEngine == null) noEngine = vehicleHasNoEngine(vehicleId, client);
                        if (noEngine) {
                            LOG.debug("Rule {} not applied: vehicle {} has no engine", rule.eventId, vehicleId);
                            continue;
                        }
                    }
                    alerts.addAll(raised);
                } catch (Exception e) {
                    LOG.warn("Error evaluating rule {}: {}", rule.eventId, e.getMessage());
                }
            }
        } catch (Exception e) {
            LOG.error("Error parsing telemetry for catalog evaluation: {}", e.getMessage());
        }

        return alerts;
    }

    /**
     * True only when the registry row for {@code vehicleId} has a no-engine fuel type. A missing
     * table name, vehicle id, row or fuelType, or a failed first read, is "unknown" and returns
     * false, so engine rules keep raising for that car (the behaviour before the scope existed).
     * A failed re-read keeps the fuel type read before. Unknown and failed reads are cached for
     * {@link #FUEL_TYPE_UNKNOWN_TTL_MS}, known ones for {@link #FUEL_TYPE_TTL_MS}.
     */
    boolean vehicleHasNoEngine(String vehicleId, DynamoDbClient client) {
        if (vehiclesTableName == null || vehiclesTableName.isEmpty() || vehicleId == null || vehicleId.isEmpty()) {
            return false;
        }
        if (fuelTypeCache == null) fuelTypeCache = new ConcurrentHashMap<>();
        long now = nowMs();
        FuelTypeEntry cached = fuelTypeCache.get(vehicleId);
        String fuelType;
        if (cached != null && now < cached.expiresAtMs) {
            fuelType = cached.fuelType;
        } else {
            long ttl = FUEL_TYPE_TTL_MS;
            fuelType = null;
            try {
                GetItemResponse resp = client.getItem(GetItemRequest.builder()
                        .tableName(vehiclesTableName)
                        .key(Map.of("vehicleId", AttributeValue.builder().s(vehicleId).build()))
                        .projectionExpression("fuelType")
                        .build());
                if (resp.hasItem() && resp.item().containsKey("fuelType")) {
                    fuelType = resp.item().get("fuelType").s();
                }
                if (fuelType == null) ttl = FUEL_TYPE_UNKNOWN_TTL_MS;
                LOG.info("Vehicle {} fuelType={} (engine-only rules {})", vehicleId, fuelType,
                        isNoEngine(fuelType) ? "skipped" : "applied");
            } catch (Exception e) {
                ttl = FUEL_TYPE_UNKNOWN_TTL_MS;
                // Keep a fuel type read earlier: a transient read error must not re-open the
                // engine rules for a car already known to be electric (fuelType doesn't change).
                if (cached != null) fuelType = cached.fuelType;
                LOG.warn("Fuel type read failed for {} in {}: {}; using fuelType={} for {} s",
                        vehicleId, vehiclesTableName, e.getMessage(), fuelType, ttl / 1000);
            }
            if (fuelTypeCache.size() >= FUEL_TYPE_CACHE_MAX) fuelTypeCache.clear();
            fuelTypeCache.put(vehicleId, new FuelTypeEntry(fuelType, now + ttl));
        }
        return isNoEngine(fuelType);
    }

    static boolean isNoEngine(String fuelType) {
        return fuelType != null && NO_ENGINE_FUEL_TYPES.contains(fuelType.trim().toLowerCase(Locale.ROOT));
    }

    /**
     * Adds the rule's alert when a field crosses; returns true when a field was read and none crossed.
     * For a tire rule, {@code clearWheels} gets the wheel of each field read clear with a numeric value
     * and {@code crossedWheels} the wheel of every field that crossed: the scan goes on past the
     * first crossing (still one alert), so a second flat wheel in the same frame is recorded too.
     */
    private boolean evaluateSimple(JsonNode json, EventRule rule, List<MaintenanceProcessor.MaintenanceAlert> alerts,
                                   Set<String> clearWheels, Set<String> crossedWheels) {
        int alertsBefore = alerts.size();
        // Skip evaluation if engine is off and this is an engine-dependent signal
        boolean engineOn = json.has("ignitionOn") ? json.get("ignitionOn").asBoolean(false) : 
                          (json.has("engineRPM") && json.get("engineRPM").asDouble() > 0);
        
        boolean read = false;
        // A tire wheel skipped as a not-moving 0 says nothing either way: the frame can't count as a
        // clear reading for this rule, or the other wheels would end an open flat-tire episode (and
        // auto-clear C2206) on a car stopped with a flat. Security review leftovers cycle 1 W.
        boolean skippedTireZero = false;
        for (String field : rule.jsonFields) {
            if (!json.has(field)) continue;
            double value = json.get(field).asDouble();
            if (value == 0.0 && !json.get(field).isNumber()) continue;
            
            // A 0 on a "<" rule is no reading while the source can't measure. Tire pressure: a
            // parked or asleep car sends 0 PSI, so 0 counts only while the car is moving (numeric
            // speed > 0), ignition on or not; a non-zero tire reading always counts. Other fields
            // (fuel_pressure, oilPressure): 0 is normal with the engine off, so skip only then.
            // issues/2026-12-09-flat-tire-follow-ons item 2 (decision 2026-12-12).
            if (value == 0.0 && rule.operator.equals("<")) {
                if (isTirePressureField(field)) {
                    if (!moving(json)) {
                        skippedTireZero = true;
                        continue;
                    }
                } else if (!engineOn) {
                    continue;
                }
            }
            read = true;

            if (thresholdCrossed(value, rule.operator, rule.threshold)) {
                if (rule.tireRule) crossedWheels.add(wheelKey(field));
                if (alerts.size() > alertsBefore) continue;   // one alert per rule, not per field
                // The alert's text is the catalog's words only: owners and drivers read it
                // (dtc-history description, alert message). The reading goes in triggerDetail,
                // which the fleet routes append (main_api dtc_text.fleet_reading_text).
                // issues/2026-12-08-alert-text-engineering-suffix/
                alerts.add(new MaintenanceProcessor.MaintenanceAlert(
                        rule.eventId, severityToString(rule.severity), rule.description,
                        value, rule.threshold, field, field + " " + rule.operator + " " + rule.threshold,
                        rule.dtcCode, readingText(field, rule.operator, rule.threshold, value)));
                if (!rule.tireRule) break; // one alert per rule, not per field
                continue;
            }
            // Only a numeric reading tells a wheel is fine: "33" can raise nothing either way.
            if (rule.tireRule && json.get(field).isNumber()) {
                // An out-of-range tire value (a TPMS "invalid" sentinel such as 255 or 65535, or a
                // number that parses to Infinity) is no reading of that wheel, so it never marks the
                // wheel clear (security review p225 cycle 1 W). The frame can still read clear on the
                // other wheels: an episode needs each raising wheel's own clear reading, and vetoing
                // the frame would keep a broken sensor on one wheel from ending a low-pressure episode
                // raised on another (security review p225 cycle 2 S3).
                if (isTirePressureField(field) && !plausibleTirePressure(value)) continue;
                clearWheels.add(wheelKey(field));
            }
        }
        return read && !skippedTireZero && alerts.size() == alertsBefore;
    }

    private static final Set<String> WHEEL_POSITIONS = Set.of("fl", "fr", "rl", "rr");

    private static final java.util.regex.Pattern WHEEL =
            java.util.regex.Pattern.compile("(?:^|_|tires|tpms)(fl|fr|rl|rr)(?:$|_|press)");

    /**
     * The wheel a tire-pressure field reads: "fl", "fr", "rl" or "rr" for every alias the catalog
     * uses (tire_pressure_fl, tiresFLPressure, tire_fl, tpmsFlPress), else the lower-cased field name.
     */
    static String wheelKey(String field) {
        String f = field.toLowerCase(Locale.ROOT);
        java.util.regex.Matcher m = WHEEL.matcher(f);
        return m.find() ? m.group(1) : f;
    }

    /** The loaded rule with this event_id, or null. */
    private EventRule rule(String eventId) {
        if (rules == null || eventId == null) return null;
        for (EventRule r : rules) {
            if (eventId.equals(r.eventId)) return r;
        }
        return null;
    }

    /**
     * A tire rule: a loaded simple rule with a tire-pressure field. Its fields are different
     * wheels (in several aliases), not aliases of one signal, so a reading of one wheel says
     * nothing about another (issues/2026-12-12-flat-tire-missing-wheel-clear/).
     */
    public boolean isTireRule(String eventId) {
        EventRule r = rule(eventId);
        return r != null && r.tireRule;
    }

    /** The {@link #wheelKey}s of a loaded tire rule's fields; empty for any other rule. */
    public Set<String> ruleWheels(String eventId) {
        EventRule r = rule(eventId);
        if (r == null || !r.tireRule) return Set.of();
        Set<String> out = new HashSet<>();
        for (String f : r.jsonFields) {
            if (f != null && isTirePressureField(f)) out.add(wheelKey(f));
        }
        // A field that names no wheel (tpmsFlTemp, tire_pressure_front_left) next to wheel fields
        // would be a key no car sends with the others, and an unknown-wheel episode could never
        // end: keep only the wheel positions when the rule has any (review p225 cycle 3 S).
        Set<String> positions = new HashSet<>(out);
        positions.retainAll(WHEEL_POSITIONS);
        return positions.isEmpty() ? out : positions;
    }

    /** The tire-pressure fields the catalog rows name: tire_pressure_*, tiresXXPressure, tire_xx, tpms*. */
    static boolean isTirePressureField(String field) {
        String f = field.toLowerCase(Locale.ROOT);
        return f.startsWith("tpms")
                || (f.contains("tire") && f.contains("press"))
                || f.matches("tire_(fl|fr|rl|rr)");
    }

    /**
     * The most a tire-pressure reading can be and still count as the wheel reading clear, in kPa: tire
     * pressures reach this evaluator in VSS 6.1 units (spec 2026-12-07-vss-6-1-signal-alignment D11; the
     * upstream processors and producers convert from the units switch; this evaluator converts nothing, and the catalog threshold is kPa). 200 PSI
     * (heavy-truck tires run about 130 PSI) = 1379 kPa; the TPMS "invalid" sentinels 255 and 65535 PSI
     * arrive as about 1758 and 451849 kPa, above it. A PSI cap here would reject every healthy tire
     * (207-241 kPa) and keep a P0 flat_tire episode open (security review p237 c3 W1).
     */
    static final double MAX_PLAUSIBLE_TIRE_KPA = 1379.0;

    /** A finite tire-pressure value from 0 to {@link #MAX_PLAUSIBLE_TIRE_KPA}. */
    static boolean plausibleTirePressure(double value) {
        return Double.isFinite(value) && value >= 0.0 && value <= MAX_PLAUSIBLE_TIRE_KPA;
    }

    /** The car is moving: a numeric {@code speed} above 0. */
    static boolean moving(JsonNode json) {
        JsonNode speed = json.get("speed");
        return speed != null && speed.isNumber() && speed.asDouble() > 0;
    }

    /**
     * The reading that crossed a simple rule, as fleet operators see it: "tire_pressure_fl &lt;
     * 15.0 (actual: 8.0)". This was the suffix of the alert text until 2026-12-08.
     */
    static String readingText(String field, String operator, double threshold, double value) {
        return field + " " + operator + " " + threshold
                + " (actual: " + String.format(Locale.ROOT, "%.1f", value) + ")";
    }

    private void evaluateComposite(JsonNode json, EventRule rule, List<MaintenanceProcessor.MaintenanceAlert> alerts) {
        if (rule.compositeConditions == null || rule.compositeConditions.isEmpty()) return;

        boolean allMet = rule.compositeLogic.equals("AND");
        boolean anyMet = false;

        for (CompositeCondition cond : rule.compositeConditions) {
            boolean met = false;
            for (String field : cond.jsonFields) {
                if (json.has(field)) {
                    double value = json.get(field).asDouble();
                    if (thresholdCrossed(value, cond.operator, cond.value)) {
                        met = true;
                        break;
                    }
                }
            }
            if (rule.compositeLogic.equals("AND") && !met) { allMet = false; break; }
            if (met) anyMet = true;
        }

        boolean triggered = rule.compositeLogic.equals("AND") ? allMet : anyMet;
        if (triggered) {
            alerts.add(new MaintenanceProcessor.MaintenanceAlert(
                    rule.eventId, severityToString(rule.severity), rule.description,
                    0, 0, rule.jsonFields.isEmpty() ? "" : rule.jsonFields.get(0),
                    "composite: " + rule.compositeLogic,
                    rule.dtcCode));
        }
    }

    private boolean thresholdCrossed(double value, String operator, double threshold) {
        switch (operator) {
            case "<":  return value < threshold;
            case "<=": return value <= threshold;
            case ">":  return value > threshold;
            case ">=": return value >= threshold;
            case "=":  return Math.abs(value - threshold) < 0.01;
            default:   return false;
        }
    }

    private String severityToString(int severity) {
        // Extended 1-4 scale to accommodate VSA P0 demo events seeded via
        // seed_vsa_demo_events.py. Historical rows use 1-3, new P0 rows
        // use 4. Both are handled here; unknown values fall through to LOW.
        switch (severity) {
            case 4: return "CRITICAL";   // P0 — stop driving
            case 3: return "HIGH";       // P1 — service within 48h
            case 2: return "MEDIUM";     // P2 — service within a week
            case 1: return "LOW";        // P3 — monitor
            default: return "LOW";
        }
    }

    private void refreshIfNeeded(DynamoDbClient client) {
        long now = System.currentTimeMillis();
        if (rules != null && (now - lastRefresh) < REFRESH_INTERVAL_MS) return;

        try {
            List<EventRule> loaded = new ArrayList<>();
            ScanRequest request = ScanRequest.builder()
                    .tableName(catalogTableName)
                    .filterExpression("category = :cat")
                    .expressionAttributeValues(java.util.Map.of(":cat", AttributeValue.builder().s(categoryFilter).build()))
                    .build();
            ScanResponse response = client.scan(request);

            for (Map<String, AttributeValue> item : response.items()) {
                try {
                    EventRule rule = parseRule(item);
                    if (rule != null) loaded.add(rule);
                } catch (Exception e) {
                    LOG.warn("Skipping malformed catalog entry: {}", e.getMessage());
                }
            }

            // Handle pagination
            while (response.lastEvaluatedKey() != null && !response.lastEvaluatedKey().isEmpty()) {
                request = ScanRequest.builder().tableName(catalogTableName)
                        .filterExpression("category = :cat")
                        .expressionAttributeValues(java.util.Map.of(":cat", AttributeValue.builder().s(categoryFilter).build()))
                        .exclusiveStartKey(response.lastEvaluatedKey()).build();
                response = client.scan(request);
                for (Map<String, AttributeValue> item : response.items()) {
                    try {
                        EventRule rule = parseRule(item);
                        if (rule != null) loaded.add(rule);
                    } catch (Exception e) {
                        LOG.warn("Skipping malformed catalog entry: {}", e.getMessage());
                    }
                }
            }

            rules = loaded;
            lastRefresh = now;
            LOG.info("📋 Loaded {} event rules from {}", rules.size(), catalogTableName);
        } catch (Exception e) {
            LOG.error("Failed to load event catalog from {}: {}", catalogTableName, e.getMessage());
            if (rules == null) rules = new ArrayList<>();
        }
    }

    private EventRule parseRule(Map<String, AttributeValue> item) {
        EventRule rule = new EventRule();
        rule.eventId = getStr(item, "event_id");
        if (rule.eventId == null || rule.eventId.isEmpty()) return null;

        rule.category = getStr(item, "category");
        rule.description = getStr(item, "description");
        rule.conditionType = getStr(item, "condition_type");
        if (rule.conditionType == null) rule.conditionType = "simple";
        rule.operator = getStr(item, "threshold_operator");
        if (rule.operator == null) rule.operator = "<";
        rule.threshold = getNum(item, "threshold_value");
        rule.severity = (int) getNum(item, "severity");
        // Optional: the canonical DTC code that the VFO triage classifier
        // will map through dtc_severity.yaml to produce a P-level. When
        // present, we emit an active-DTC row alongside the maintenance
        // alert so the VFO classifier can see the DTC.
        rule.dtcCode = getStr(item, "dtc_code");
        // Optional BOOL: the rule describes a combustion engine (turbo, fuel, emissions), so it
        // is skipped for cars the registry lists as electric. Anything but BOOL true is false.
        rule.requiresEngine = item.containsKey("requires_engine")
                && Boolean.TRUE.equals(item.get("requires_engine").bool());

        // Parse json_fields (list of strings)
        rule.jsonFields = new ArrayList<>();
        if (item.containsKey("json_fields") && item.get("json_fields").l() != null) {
            for (AttributeValue av : item.get("json_fields").l()) {
                rule.jsonFields.add(av.s());
            }
        }
        for (String f : rule.jsonFields) {
            if (f != null && isTirePressureField(f) && "simple".equals(rule.conditionType)) rule.tireRule = true;
        }

        // Parse composite conditions
        if (rule.conditionType.equals("composite") && item.containsKey("composite_condition")) {
            AttributeValue compAv = item.get("composite_condition");
            if (compAv.m() != null) {
                Map<String, AttributeValue> comp = compAv.m();
                rule.compositeLogic = comp.containsKey("logic") ? comp.get("logic").s() : "AND";
                rule.compositeConditions = new ArrayList<>();
                if (comp.containsKey("conditions") && comp.get("conditions").l() != null) {
                    for (AttributeValue condAv : comp.get("conditions").l()) {
                        if (condAv.m() != null) {
                            CompositeCondition cc = new CompositeCondition();
                            Map<String, AttributeValue> cm = condAv.m();
                            cc.signal = cm.containsKey("signal") ? cm.get("signal").s() : "";
                            cc.operator = cm.containsKey("operator") ? cm.get("operator").s() : "=";
                            cc.value = cm.containsKey("value") ? Double.parseDouble(cm.get("value").n()) : 0;
                            cc.jsonFields = new ArrayList<>();
                            if (cm.containsKey("json_fields") && cm.get("json_fields").l() != null) {
                                for (AttributeValue fav : cm.get("json_fields").l()) {
                                    cc.jsonFields.add(fav.s());
                                }
                            }
                            if (cc.jsonFields.isEmpty()) cc.jsonFields.add(cc.signal);
                            rule.compositeConditions.add(cc);
                        }
                    }
                }
            }
        }

        return rule;
    }

    private String getStr(Map<String, AttributeValue> item, String key) {
        return item.containsKey(key) && item.get(key).s() != null ? item.get(key).s() : null;
    }

    private double getNum(Map<String, AttributeValue> item, String key) {
        return item.containsKey(key) && item.get(key).n() != null ? Double.parseDouble(item.get(key).n()) : 0;
    }

    // Internal data classes
    static class EventRule implements Serializable {
        String eventId;
        String category;
        String description;
        String conditionType;
        String operator;
        double threshold;
        int severity;
        String dtcCode;  // canonical OBD-II code this event represents, e.g. "P0217". Null/empty if N/A.
        boolean requiresEngine;  // catalog `requires_engine` BOOL; skipped for electric cars
        boolean tireRule;        // a simple rule with a tire-pressure field (wheels, not aliases)
        List<String> jsonFields;
        String compositeLogic;
        List<CompositeCondition> compositeConditions;
    }

    static final class FuelTypeEntry {
        final String fuelType;
        final long expiresAtMs;
        FuelTypeEntry(String fuelType, long expiresAtMs) {
            this.fuelType = fuelType;
            this.expiresAtMs = expiresAtMs;
        }
    }

    static class CompositeCondition implements Serializable {
        String signal;
        String operator;
        double value;
        List<String> jsonFields;
    }
}
