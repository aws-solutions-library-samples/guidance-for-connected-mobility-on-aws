// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.Test;

import java.io.InputStream;
import java.util.*;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import static org.junit.Assert.*;

/**
 * Validates {@code seed-rows.pre-vss.json} (the v0.5.x rows, PRE_VSS_ROWS: staging signal IDs of prompt 125) in two ways:
 *
 * <p>(a) Every row is accepted by {@link EventRuleValidator} against a catalog fixture whose
 * IDs, {@code json_field} values and units match today's staging snapshot
 * ({@code catalog-units-pre-2026-12-09.json} for the new pressure / coolant IDs; signal_catalog_seed.json
 * for per-wheel and car-wide tire-temperature IDs 197/200/203/206/211).
 *
 * <p>(b) After re-keying (67→196, 69→199, 72→202, 74→205, 50→257) and converting each threshold
 * via {@code vss-conversions.json} (factor-only for window differences, affine for levels), every
 * threshold is within 0.5 of the corresponding value in {@code stage1-rules.vss.json}.
 *
 * <p>Mutations caught:
 * <ul>
 *   <li>Pressure drop left at 3 (old D10 value) → (b) fails (3 × 6.895 = 20.7, expected 14 ± 0.5)</li>
 *   <li>Coolant input left at 257 → (a) fails (257 not in CMS catalog) or ID-set test fails</li>
 *   <li>Unit {@code kPa} on signal 67 → (a) fails: EVENT_RULE_UNIT_MISMATCH</li>
 * </ul>
 */
public class SeedRowsCmsUnitsTest {

    private static final ObjectMapper MAPPER = new ObjectMapper();

    // Re-key: today's staging ID → VSS 6.1 ID (for conversion lookup)
    private static final Map<Integer, Integer> REKEY;
    static {
        Map<Integer, Integer> m = new HashMap<>();
        m.put(67, 196);
        m.put(69, 199);
        m.put(72, 202);
        m.put(74, 205);
        m.put(50, 257);
        REKEY = Collections.unmodifiableMap(m);
    }

    // ── catalog fixture ───────────────────────────────────────────────────

    /**
     * Today's staging catalog rows for the stage-1 inputs (also used by SeedRowsParityTest): json_fields from
     * catalog-units-pre-2026-12-09.json and signal_catalog_seed.json, units PSI / °F (prompt 125).
     */
    static SignalCatalog buildCmsStagingCatalog() {
        List<SignalCatalog.Entry> e = new ArrayList<>();
        // Pressure signals — new IDs from catalog-units-pre-2026-12-09.json
        e.add(new SignalCatalog.Entry(67,  "tiresFLPressure",             List.of(), "PSI", null, "Vehicle.Tires.FL.Pressure"));
        e.add(new SignalCatalog.Entry(69,  "tiresFRPressure",             List.of(), "PSI", null, "Vehicle.Tires.FR.Pressure"));
        e.add(new SignalCatalog.Entry(72,  "tiresRLPressure",             List.of(), "PSI", null, "Vehicle.Tires.RL.Pressure"));
        e.add(new SignalCatalog.Entry(74,  "tiresRRPressure",             List.of(), "PSI", null, "Vehicle.Tires.RR.Pressure"));
        // MQTT-path pressures (already PSI today), read by tire_overheat per_wheel (review g5 cycle 2 W1)
        e.add(new SignalCatalog.Entry(196, "tire_pressure_fl", List.of(), "PSI", null, "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure"));
        e.add(new SignalCatalog.Entry(199, "tire_pressure_fr", List.of(), "PSI", null, "Vehicle.Chassis.Axle.Row1.Wheel.Right.Tire.Pressure"));
        e.add(new SignalCatalog.Entry(202, "tire_pressure_rl", List.of(), "PSI", null, "Vehicle.Chassis.Axle.Row2.Wheel.Left.Tire.Pressure"));
        e.add(new SignalCatalog.Entry(205, "tire_pressure_rr", List.of(), "PSI", null, "Vehicle.Chassis.Axle.Row2.Wheel.Right.Tire.Pressure"));
        // Coolant — new ID from catalog-units-pre-2026-12-09.json
        e.add(new SignalCatalog.Entry(50,  "powertrainEngineCoolantTemp", List.of(), "°F",  null, "Vehicle.Powertrain.Engine.CoolantTemp"));
        // Per-wheel tire temperatures — IDs unchanged, from signal_catalog_seed.json
        e.add(new SignalCatalog.Entry(197, "tire_temp_fl",                List.of(), "°F",  null, "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Temperature"));
        e.add(new SignalCatalog.Entry(200, "tire_temp_fr",                List.of(), "°F",  null, "Vehicle.Chassis.Axle.Row1.Wheel.Right.Tire.Temperature"));
        e.add(new SignalCatalog.Entry(203, "tire_temp_rl",                List.of(), "°F",  null, "Vehicle.Chassis.Axle.Row2.Wheel.Left.Tire.Temperature"));
        e.add(new SignalCatalog.Entry(206, "tire_temp_rr",                List.of(), "°F",  null, "Vehicle.Chassis.Axle.Row2.Wheel.Right.Tire.Temperature"));
        // Car-wide tire temp max — unchanged, from signal_catalog_seed.json
        e.add(new SignalCatalog.Entry(211, "tire_temp_max",               List.of(), "°F",  null, "Vehicle.CMS.TireTempMax"));
        // Stage 2a inputs — units from the VSS 6.1 spec's classification of today's staging catalog
        // (~/cms-wt-vss-61 classification-draft.csv / conversions-6.1.json from_unit)
        e.add(new SignalCatalog.Entry(55,  "oilPressure",                 List.of(), "PSI", null, "Vehicle.Powertrain.Engine.OilPressure"));
        e.add(new SignalCatalog.Entry(56,  "engineRPM",                   List.of(), "rpm", null, "Vehicle.Powertrain.Engine.RPM"));
        e.add(new SignalCatalog.Entry(59,  "fuelLevel",                   List.of(), "%",   null, "Vehicle.Powertrain.FuelLevel"));
        e.add(new SignalCatalog.Entry(64,  "trans_temp",                  List.of(), "°F",  null, "Vehicle.Powertrain.Transmission.Temperature"));
        e.add(new SignalCatalog.Entry(66,  "speed",                       List.of(), "mph", null, "Vehicle.Speed"));
        e.add(new SignalCatalog.Entry(255, "ev_motor_temp",               List.of(), "°C",  null, "Vehicle.Powertrain.ElectricMotor.Temperature"));
        e.add(new SignalCatalog.Entry(276, "ev_soc",                      List.of(), "%",   null, "Vehicle.Powertrain.TractionBattery.StateOfCharge.Current"));
        e.add(new SignalCatalog.Entry(278, "ev_battery_temp",             List.of(), "°C",  null, "Vehicle.Powertrain.TractionBattery.Temperature.Average"));
        e.add(new SignalCatalog.Entry(279, "ev_battery_temp_max",         List.of(), "°C",  null, "Vehicle.Powertrain.TractionBattery.Temperature.Max"));
        // Boolean-input rows (prompt 199): 12 V "V"; ignition "bool" and hazards "" (no unit; the validator takes
        // them only as rule unit "bool" with range 0..1)
        e.add(new SignalCatalog.Entry(45,  "batteryVoltage",              List.of(), "V",    null, null));
        e.add(new SignalCatalog.Entry(60,  "ignitionOn",                  List.of(), "bool", null, null));
        e.add(new SignalCatalog.Entry(139, "hazard_on",                   List.of(), "",     null, "Vehicle.Body.Lights.Hazard.IsSignaling"));
        return SignalCatalog.of(e);
    }

    // ── load helpers ──────────────────────────────────────────────────────

    private static List<JsonNode> loadCmsRows() throws Exception {
        try (InputStream in = SeedRowsCmsUnitsTest.class.getResourceAsStream(
                "/critical-events/rules/seed-rows.pre-vss.json")) {
            assertNotNull("seed-rows.pre-vss.json not found on classpath", in);
            List<JsonNode> rows = new ArrayList<>();
            for (JsonNode n : MAPPER.readTree(in)) rows.add(n);
            return rows;
        }
    }

    private static List<JsonNode> loadVssRows() throws Exception {
        List<JsonNode> rows = new ArrayList<>();
        for (String name : List.of("stage1-rules.vss.json", "stage2-rules.vss.json")) {
            try (InputStream in = SeedRowsCmsUnitsTest.class.getResourceAsStream("/critical-events/rules/" + name)) {
                assertNotNull(name + " not found on classpath", in);
                for (JsonNode n : MAPPER.readTree(in)) rows.add(n);
            }
        }
        return rows;
    }

    /** Load vss-conversions.json keyed by VSS signal ID → [factor, offset]. */
    private static Map<Integer, double[]> loadConversions() throws Exception {
        try (InputStream in = SeedRowsCmsUnitsTest.class.getResourceAsStream(
                "/critical-events/rules/vss-conversions.json")) {
            assertNotNull("vss-conversions.json not found on classpath", in);
            JsonNode root = MAPPER.readTree(in);
            Map<Integer, double[]> out = new HashMap<>();
            Iterator<Map.Entry<String, JsonNode>> it = root.fields();
            while (it.hasNext()) {
                Map.Entry<String, JsonNode> entry = it.next();
                if ("source".equals(entry.getKey())) continue;
                int id = Integer.parseInt(entry.getKey());
                double factor = entry.getValue().get("factor").asDouble();
                double offset = entry.getValue().get("offset").asDouble();
                out.put(id, new double[]{factor, offset});
            }
            return out;
        }
    }

    // ── threshold extraction ──────────────────────────────────────────────

    private static final Pattern DIFF_P = Pattern.compile(
            "(?:prev_last_window_avg|last_window_avg)\\(signal\\((\\d+)\\),\\s*\\d+\\)" +
            "\\s*-\\s*(?:last_window_avg|prev_last_window_avg)\\(signal\\(\\d+\\),\\s*\\d+\\)" +
            "\\s*>=\\s*([\\d.]+)");

    private static final Pattern LEVEL_AVG_P = Pattern.compile(
            "last_window_avg\\(signal\\((\\d+)\\),\\s*\\d+\\)\\s*>=\\s*([\\d.]+)");

    private static final Pattern SIGNAL_GE_P = Pattern.compile(
            "\\bsignal\\((\\d+)\\)\\s*>=\\s*([\\d.]+)");

    private static final Pattern SIGNAL_LT_P = Pattern.compile(
            "\\bsignal\\((\\d+)\\)\\s*<\\s*([\\d.]+)");

    /** [signalId, isDiff (1=diff 0=level), value] */
    private static List<double[]> extractThresholds(String cond) {
        List<double[]> result = new ArrayList<>();
        // Split on ' AND '
        for (String part : cond.split(" AND ")) {
            part = part.trim();
            Matcher mDiff = DIFF_P.matcher(part);
            if (mDiff.find()) {
                result.add(new double[]{Double.parseDouble(mDiff.group(1)), 1.0,
                        Double.parseDouble(mDiff.group(2))});
                continue;
            }
            Matcher mLvlAvg = LEVEL_AVG_P.matcher(part);
            if (mLvlAvg.find()) {
                result.add(new double[]{Double.parseDouble(mLvlAvg.group(1)), 0.0,
                        Double.parseDouble(mLvlAvg.group(2))});
                continue;
            }
            Matcher mGe = SIGNAL_GE_P.matcher(part);
            if (mGe.find()) {
                result.add(new double[]{Double.parseDouble(mGe.group(1)), 0.0,
                        Double.parseDouble(mGe.group(2))});
                continue;
            }
            Matcher mLt = SIGNAL_LT_P.matcher(part);
            if (mLt.find()) {
                result.add(new double[]{Double.parseDouble(mLt.group(1)), 0.0,
                        Double.parseDouble(mLt.group(2))});
            }
        }
        return result;
    }

    private static List<double[]> collectAllThresholds(List<JsonNode> rows) {
        List<double[]> all = new ArrayList<>();
        for (JsonNode row : rows) {
            if (row.has("forms")) {
                for (JsonNode form : row.get("forms")) {
                    collectFromFormBlock(form, all);
                }
            } else {
                collectFromFormBlock(row, all);
            }
        }
        return all;
    }

    private static void collectFromFormBlock(JsonNode node, List<double[]> out) {
        if (node.has("condition")) {
            out.addAll(extractThresholds(node.get("condition").asText()));
        }
        if (node.has("any_of")) {
            for (JsonNode term : node.get("any_of")) {
                if (term.has("condition")) {
                    out.addAll(extractThresholds(term.get("condition").asText()));
                }
            }
        }
        if (node.has("clear") && node.get("clear").has("condition")) {
            out.addAll(extractThresholds(node.get("clear").get("condition").asText()));
        }
    }

    // ── conversion helper ─────────────────────────────────────────────────

    /**
     * Convert a CMS-unit threshold to its VSS-unit equivalent.
     * Re-keys the CMS signal ID to its VSS equivalent, then applies:
     *   diff  → value * factor
     *   level → value * factor + offset
     * Signals not in REKEY (197/200/203/206/211) have no conversion entry — returned unchanged.
     */
    private static double convertToVss(int cmsSid, boolean isDiff, double value,
                                        Map<Integer, double[]> conversions) {
        int vssSid = REKEY.getOrDefault(cmsSid, cmsSid);
        double[] conv = conversions.get(vssSid);
        if (conv == null) return value; // no conversion (e.g. signal 211)
        return isDiff ? value * conv[0] : value * conv[0] + conv[1];
    }

    // ── tests ─────────────────────────────────────────────────────────────

    /**
     * (a) Every row in seed-rows.pre-vss.json is accepted by EventRuleValidator against
     * the today's-IDs catalog fixture.
     * Mutation: unit "kPa" on signal 67 → EVENT_RULE_UNIT_MISMATCH → fails here.
     * Mutation: coolant input left at 257 → catalog lacks 257 → EVENT_RULE_UNIT_MISSING or
     *   CONDITION_SIGNAL_UNKNOWN → fails here.
     * Mutation: a bool input (60/139) valid_max 2 → EVENT_RULE_UNIT_MISMATCH → fails here.
     */
    @Test
    public void allRowsValidAgainstCmsStagingCatalog() throws Exception {
        List<JsonNode> rows = loadCmsRows();
        SignalCatalog catalog = buildCmsStagingCatalog();
        assertEquals("seed-rows.pre-vss.json must have exactly 18 rows (3 stage 1 + 9 stage 2a + 6 geofence)", 18, rows.size());
        // Geofence rows (spec 2026-12-12-geofencing D3/D8) are not condition rules: the engine reads them as
        // FenceRuleBounds (T4.1), so EventRuleValidator checks only the other 12.
        int geofence = 0;
        for (JsonNode row : rows) if ("geofence".equals(row.path("family").asText())) geofence++;
        assertEquals("exactly 6 geofence rows", 6, geofence);

        List<String> refused = new ArrayList<>();
        for (JsonNode row : rows) {
            if ("geofence".equals(row.path("family").asText())) continue;
            EventRuleValidator.Result result = EventRuleValidator.validate(row, catalog);
            if (!result.isOk()) {
                refused.add(row.path("event_id").asText()
                        + ": " + result.errorCode
                        + (result.detailCode != null ? "/" + result.detailCode : "")
                        + " — " + result.errorMessage);
            }
        }
        assertTrue("All CMS rows must be accepted by validator; refused: " + refused,
                refused.isEmpty());
    }

    /**
     * (b) After re-keying (67→196 etc.) and applying vss-conversions.json, every threshold
     * in seed-rows.pre-vss.json is within 0.5 of the corresponding value in stage1-rules.vss.json.
     *
     * <p>Coarse: it pools values per re-keyed signal. The position-by-position pin (operands, direction,
     * pairing, timings, ranges) is deployment/scripts/tests/test_seed_rows_structural.py (review g5 cycle 2 C1).
     *
     * <p>Mutation: pressure drop left at 3 (old D10) → 3 × 6.895 = 20.7, expected 14 ± 0.5 → fails.
     */
    @Test
    public void thresholdValuesMatchVssWithinHalfUnit() throws Exception {
        List<JsonNode> cmsRows = loadCmsRows();
        List<JsonNode> vssRows = loadVssRows();
        Map<Integer, double[]> conversions = loadConversions();

        List<double[]> cmsAll = collectAllThresholds(cmsRows);
        List<double[]> vssAll = collectAllThresholds(vssRows);

        assertFalse("CMS rows must contain thresholds", cmsAll.isEmpty());
        assertFalse("VSS rows must contain thresholds", vssAll.isEmpty());

        // Build a lookup for VSS thresholds: (vssSignalId, isDiff) → sorted list of values
        Map<Long, List<Double>> vssLookup = new HashMap<>();
        for (double[] t : vssAll) {
            long key = ((long) (int) t[0] << 1) | (long) t[1];
            vssLookup.computeIfAbsent(key, k -> new ArrayList<>()).add(t[2]);
        }

        List<String> failures = new ArrayList<>();
        for (double[] t : cmsAll) {
            int cmsSid = (int) t[0];
            boolean isDiff = t[1] == 1.0;
            double cmsValue = t[2];

            // Convert to VSS units
            double vssConverted = convertToVss(cmsSid, isDiff, cmsValue, conversions);

            // Look up the VSS thresholds for the re-keyed signal
            int vssSid = REKEY.getOrDefault(cmsSid, cmsSid);
            long key = ((long) vssSid << 1) | (isDiff ? 1L : 0L);
            List<Double> candidates = vssLookup.get(key);

            if (candidates == null) {
                // signal 211 has no entry in vss-conversions.json and appears only in CMS
                // (car-wide is a CMS extension); skip conversion check for 211.
                if (vssSid == 211) continue;
                failures.add(String.format(
                        "cms sid=%d isDiff=%b value=%.4f → vss sid=%d: no VSS threshold found",
                        cmsSid, isDiff, cmsValue, vssSid));
                continue;
            }

            boolean withinTolerance = candidates.stream()
                    .anyMatch(v -> Math.abs(v - vssConverted) <= 0.5);
            if (!withinTolerance) {
                failures.add(String.format(
                        "cms sid=%d isDiff=%b value=%.4f → converted=%.4f; "
                                + "nearest VSS (sid=%d) candidates %s not within 0.5",
                        cmsSid, isDiff, cmsValue, vssConverted, vssSid, candidates));
            }
        }

        assertTrue("Threshold conversion failures:\n" + String.join("\n", failures),
                failures.isEmpty());
    }
}
