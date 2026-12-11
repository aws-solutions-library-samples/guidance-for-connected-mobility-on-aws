// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;

import java.io.InputStream;
import java.util.ArrayList;
import java.util.List;

/**
 * Builds the three stage 1 rule rows in VSS 6.1 units (spec D10, T5.1).
 *
 * <p>Default thresholds match {@code stage1-rules.vss.json}:
 * <ul>
 *   <li>Fast leak: drop ≥ 14 kPa per 60 s window; clear ≥ 193 kPa for 120 s; valid 7–550 kPa</li>
 *   <li>Engine overheat: rise ≥ 4 °C, floor ≥ 110 °C; clear &lt; 104 °C for 300 s; valid −40–150 °C</li>
 *   <li>Tire overheat per_wheel: temp rise ≥ 5.5 °C, floor ≥ 71 °C, pressure drop ≥ 6 kPa;
 *       clear &lt; 60 °C for 300 s</li>
 *   <li>Tire overheat car_wide: 211 rise ≥ 10 °F, floor ≥ 160 °F, pressure drop ≥ 6 kPa;
 *       clear 211 &lt; 140 °F for 300 s; 211 valid −40–300 °F</li>
 * </ul>
 * The file-equality test ({@code vssRulesDefaultsEqualFile}) guarantees that tuning one requires editing both.
 */
public final class ReplayRules {
    private ReplayRules() {}
    private static final ObjectMapper MAPPER = new ObjectMapper();

    public static final class Params {
        public final double fastLeakDropKpa;
        public final double fastLeakClearKpa;
        public final long fastLeakClearHoldMs;
        public final double coolantRiseC;
        public final double coolantFloorC;
        public final double coolantClearC;
        public final long coolantClearHoldMs;
        public final double tireTempRiseC;
        public final double tireTempFloorC;
        public final double tirePressDropKpa;
        public final double tireTempClearC;
        public final long tireTempClearHoldMs;
        public final double tireTempMaxRiseF;
        public final double tireTempMaxFloorF;
        public final double tireTempMaxClearF;
        public final long maxIntervalMs;

        private Params(Builder b) {
            this.fastLeakDropKpa = b.fastLeakDropKpa;
            this.fastLeakClearKpa = b.fastLeakClearKpa;
            this.fastLeakClearHoldMs = b.fastLeakClearHoldMs;
            this.coolantRiseC = b.coolantRiseC;
            this.coolantFloorC = b.coolantFloorC;
            this.coolantClearC = b.coolantClearC;
            this.coolantClearHoldMs = b.coolantClearHoldMs;
            this.tireTempRiseC = b.tireTempRiseC;
            this.tireTempFloorC = b.tireTempFloorC;
            this.tirePressDropKpa = b.tirePressDropKpa;
            this.tireTempClearC = b.tireTempClearC;
            this.tireTempClearHoldMs = b.tireTempClearHoldMs;
            this.tireTempMaxRiseF = b.tireTempMaxRiseF;
            this.tireTempMaxFloorF = b.tireTempMaxFloorF;
            this.tireTempMaxClearF = b.tireTempMaxClearF;
            this.maxIntervalMs = b.maxIntervalMs;
        }

        public static class Builder {
            double fastLeakDropKpa = 14;      // tuned T5.1 (prompt 118); D10 3 PSI = 20.7 kPa
            double fastLeakClearKpa = 193;
            long fastLeakClearHoldMs = 120000;
            double coolantRiseC = 4;          // tuned T5.1; D10 10 degF = 5.6 C
            double coolantFloorC = 110;
            double coolantClearC = 104;
            long coolantClearHoldMs = 300000;
            double tireTempRiseC = 5.5;
            double tireTempFloorC = 71;
            double tirePressDropKpa = 6;      // tuned T5.1; D10 1 PSI = 6.9 kPa
            double tireTempClearC = 60;
            long tireTempClearHoldMs = 300000;
            double tireTempMaxRiseF = 10;
            double tireTempMaxFloorF = 160;
            double tireTempMaxClearF = 140;
            long maxIntervalMs = 32000;       // tuned T5.1 (W1 FG5): 36–44 s cars are TOO_SLOW at 32 000 ms

            public Params build() { return new Params(this); }
        }
    }

    public static Params defaults() {
        return new Params.Builder().build();
    }

    /** Builds the three VSS stage 1 rule rows from the given params. */
    public static List<JsonNode> rows(Params p) {
        try {
            String json = buildJson(p);
            List<JsonNode> out = new ArrayList<>();
            for (JsonNode n : MAPPER.readTree(json)) out.add(n);
            return out;
        } catch (Exception e) {
            throw new IllegalStateException(e);
        }
    }

    /** Convenience: rows from default params. */
    public static List<JsonNode> defaultRows() {
        return rows(defaults());
    }

    /** The three rows from {@code stage1-rules.vss.json}. */
    public static List<JsonNode> fileRows() {
        try (InputStream in = ReplayRules.class.getResourceAsStream(
                "/critical-events/rules/stage1-rules.vss.json")) {
            if (in == null) throw new IllegalStateException("stage1-rules.vss.json not on classpath");
            List<JsonNode> out = new ArrayList<>();
            for (JsonNode n : MAPPER.readTree(in)) out.add(n);
            return out;
        } catch (Exception e) {
            throw new IllegalStateException(e);
        }
    }

    private static String buildJson(Params p) {
        double mi = p.maxIntervalMs;
        return "[\n"
            + fastLeakRow(p, mi) + ",\n"
            + engineOverheatRow(p, mi) + ",\n"
            + tireOverheatRow(p, mi) + "\n"
            + "]";
    }

    private static String fastLeakRow(Params p, double mi) {
        return "{"
            + "\"event_id\":\"critical_event.tire_fast_leak\","
            + "\"kind\":\"event\",\"rule_version\":1,"
            + "\"alert_code\":\"EVT_TIRE_FAST_LEAK\","
            + "\"severity_hint\":\"P0\",\"rule_type\":\"condition\",\"enabled\":true,"
            + "\"any_of\":["
            +   cond("FL", "prev_last_window_avg(signal(196), 60000) - last_window_avg(signal(196), 60000) >= " + fmt(p.fastLeakDropKpa)) + ","
            +   cond("FR", "prev_last_window_avg(signal(199), 60000) - last_window_avg(signal(199), 60000) >= " + fmt(p.fastLeakDropKpa)) + ","
            +   cond("RL", "prev_last_window_avg(signal(202), 60000) - last_window_avg(signal(202), 60000) >= " + fmt(p.fastLeakDropKpa)) + ","
            +   cond("RR", "prev_last_window_avg(signal(205), 60000) - last_window_avg(signal(205), 60000) >= " + fmt(p.fastLeakDropKpa))
            + "],"
            + "\"clear\":{\"condition\":\"signal(196) >= " + fmt(p.fastLeakClearKpa) + " AND signal(199) >= " + fmt(p.fastLeakClearKpa)
            +              " AND signal(202) >= " + fmt(p.fastLeakClearKpa) + " AND signal(205) >= " + fmt(p.fastLeakClearKpa) + "\","
            +   "\"hold_ms\":" + p.fastLeakClearHoldMs + ",\"max_open_ms\":86400000},"
            + "\"inputs\":["
            +   kpaInput(196, mi) + "," + kpaInput(199, mi) + "," + kpaInput(202, mi) + "," + kpaInput(205, mi)
            + "]}";
    }

    private static String engineOverheatRow(Params p, double mi) {
        return "{"
            + "\"event_id\":\"critical_event.engine_overheat_fast\","
            + "\"kind\":\"event\",\"rule_version\":1,"
            + "\"alert_code\":\"EVT_ENGINE_OVERHEAT_FAST\","
            + "\"severity_hint\":\"P0\",\"rule_type\":\"condition\",\"enabled\":true,"
            + "\"condition\":\"last_window_avg(signal(257), 60000) - prev_last_window_avg(signal(257), 60000) >= " + fmt(p.coolantRiseC)
            +   " AND last_window_avg(signal(257), 60000) >= " + fmt(p.coolantFloorC) + "\","
            + "\"clear\":{\"condition\":\"signal(257) < " + fmt(p.coolantClearC) + "\","
            +   "\"hold_ms\":" + p.coolantClearHoldMs + ",\"max_open_ms\":43200000},"
            + "\"inputs\":[" + celsiusInput(257, mi) + "],"
            + "\"requires_engine\":true"
            + "}";
    }

    private static String tireOverheatRow(Params p, double mi) {
        return "{"
            + "\"event_id\":\"critical_event.tire_overheat\","
            + "\"kind\":\"event\",\"rule_version\":1,"
            + "\"alert_code\":\"EVT_TIRE_OVERHEAT\","
            + "\"severity_hint\":\"P0\",\"rule_type\":\"condition\",\"enabled\":true,"
            + "\"forms\":[" + perWheelForm(p, mi) + "," + carWideForm(p, mi) + "]}";
    }

    private static String perWheelForm(Params p, double mi) {
        return "{"
            + "\"name\":\"per_wheel\","
            + "\"any_of\":["
            + perWheelCond("FL", 197, 196, p) + "," + perWheelCond("FR", 200, 199, p) + ","
            + perWheelCond("RL", 203, 202, p) + "," + perWheelCond("RR", 206, 205, p)
            + "],"
            + "\"clear\":{\"condition\":\"signal(197) < " + fmt(p.tireTempClearC) + " AND signal(200) < " + fmt(p.tireTempClearC)
            +   " AND signal(203) < " + fmt(p.tireTempClearC) + " AND signal(206) < " + fmt(p.tireTempClearC) + "\","
            +   "\"hold_ms\":" + p.tireTempClearHoldMs + ",\"max_open_ms\":43200000},"
            + "\"inputs\":["
            +   celsiusInput(197, mi) + "," + celsiusInput(200, mi) + "," + celsiusInput(203, mi) + "," + celsiusInput(206, mi) + ","
            +   kpaInput(196, mi) + "," + kpaInput(199, mi) + "," + kpaInput(202, mi) + "," + kpaInput(205, mi)
            + "]}";
    }

    private static String carWideForm(Params p, double mi) {
        return "{"
            + "\"name\":\"car_wide\","
            + "\"any_of\":["
            + carWideCond("FL", 196, p) + "," + carWideCond("FR", 199, p) + ","
            + carWideCond("RL", 202, p) + "," + carWideCond("RR", 205, p)
            + "],"
            + "\"clear\":{\"condition\":\"signal(211) < " + fmt(p.tireTempMaxClearF) + "\","
            +   "\"hold_ms\":" + p.tireTempClearHoldMs + ",\"max_open_ms\":43200000},"
            + "\"inputs\":["
            +   fInput(211, mi) + ","
            +   kpaInput(196, mi) + "," + kpaInput(199, mi) + "," + kpaInput(202, mi) + "," + kpaInput(205, mi)
            + "]}";
    }

    private static String perWheelCond(String lbl, int tSig, int pSig, Params p) {
        return "{\"label\":\"" + lbl + "\",\"condition\":"
            + "\"last_window_avg(signal(" + tSig + "), 60000) - prev_last_window_avg(signal(" + tSig + "), 60000) >= " + fmt(p.tireTempRiseC)
            + " AND last_window_avg(signal(" + tSig + "), 60000) >= " + fmt(p.tireTempFloorC)
            + " AND prev_last_window_avg(signal(" + pSig + "), 60000) - last_window_avg(signal(" + pSig + "), 60000) >= " + fmt(p.tirePressDropKpa)
            + "\"}";
    }

    private static String carWideCond(String lbl, int pSig, Params p) {
        return "{\"label\":\"" + lbl + "\",\"condition\":"
            + "\"last_window_avg(signal(211), 60000) - prev_last_window_avg(signal(211), 60000) >= " + fmt(p.tireTempMaxRiseF)
            + " AND last_window_avg(signal(211), 60000) >= " + fmt(p.tireTempMaxFloorF)
            + " AND prev_last_window_avg(signal(" + pSig + "), 60000) - last_window_avg(signal(" + pSig + "), 60000) >= " + fmt(p.tirePressDropKpa)
            + "\"}";
    }

    private static String cond(String lbl, String expr) {
        return "{\"label\":\"" + lbl + "\",\"condition\":\"" + expr + "\"}";
    }

    /** Format a double as integer if it is whole (e.g. 20.0 → "20"), or with decimal (e.g. 5.5 → "5.5"). */
    static String fmt(double v) {
        if (v == Math.floor(v) && !Double.isInfinite(v)) return Long.toString((long) v);
        return Double.toString(v);
    }

    private static String kpaInput(int id, double mi) {
        return "{\"signal_id\":" + id + ",\"unit\":\"kPa\",\"max_interval_ms\":" + (long) mi + ",\"valid_min\":7,\"valid_max\":550}";
    }

    private static String celsiusInput(int id, double mi) {
        return "{\"signal_id\":" + id + ",\"unit\":\"Celsius\",\"max_interval_ms\":" + (long) mi + ",\"valid_min\":-40,\"valid_max\":150}";
    }

    private static String fInput(int id, double mi) {
        return "{\"signal_id\":" + id + ",\"unit\":\"°F\",\"max_interval_ms\":" + (long) mi + ",\"valid_min\":-40,\"valid_max\":300}";
    }
}
