// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;

import java.io.InputStream;
import java.util.ArrayList;
import java.util.List;

/**
 * Catalog and rule rows for tests (architect-owned shared fixture). IDs and json fields follow the real catalog
 * ({@code signal_catalog_seed.json}) so tests read like production; units are set as T2.6 will set them. Extra IDs
 * 900-903 exist only for unit, alias and path tests. The three stage 1 rule rows (spec D10, starting numbers) are in
 * {@code src/test/resources/critical-events/rules/stage1-rules.test.json}.
 */
public final class TestCatalog {
    private TestCatalog() {}

    public static final int P_FL = 196, P_FR = 199, P_RL = 202, P_RR = 205;
    public static final int T_FL = 197, T_FR = 200, T_RL = 203, T_RR = 206;
    public static final int T_MAX = 211;
    public static final int COOLANT = 257;
    public static final int KPA_SIGNAL = 900;
    public static final int UNITLESS_SIGNAL = 901;
    public static final int BOOL_SIGNAL = 902;
    /** Alias row of {@link #P_FL} ({@code alias_of_signal_id} = 196). */
    public static final int P_FL_ALIAS = 903;

    public static final String EVT_FAST_LEAK = "critical_event.tire_fast_leak";
    public static final String EVT_OVERHEAT = "critical_event.engine_overheat_fast";
    public static final String EVT_TIRE_OVERHEAT = "critical_event.tire_overheat";

    private static final ObjectMapper MAPPER = new ObjectMapper();

    public static List<SignalCatalog.Entry> entries() {
        List<SignalCatalog.Entry> e = new ArrayList<>();
        e.add(new SignalCatalog.Entry(P_FL, "tire_pressure_fl", List.of("tpmsFlPress", "tiresFLPressure", "tire_fl"), "PSI", null, "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure"));
        e.add(new SignalCatalog.Entry(P_FR, "tire_pressure_fr", List.of("tpmsFrPress", "tiresFRPressure", "tire_fr"), "PSI", null, "Vehicle.Chassis.Axle.Row1.Wheel.Right.Tire.Pressure"));
        e.add(new SignalCatalog.Entry(P_RL, "tire_pressure_rl", List.of("tpmsRlPress", "tiresRLPressure", "tire_rl"), "PSI", null, "Vehicle.Chassis.Axle.Row2.Wheel.Left.Tire.Pressure"));
        e.add(new SignalCatalog.Entry(P_RR, "tire_pressure_rr", List.of("tpmsRrPress", "tiresRRPressure", "tire_rr"), "PSI", null, "Vehicle.Chassis.Axle.Row2.Wheel.Right.Tire.Pressure"));
        e.add(new SignalCatalog.Entry(T_FL, "tire_temp_fl", List.of("tpmsFlTemp"), "°F", null, "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Temperature"));
        e.add(new SignalCatalog.Entry(T_FR, "tire_temp_fr", List.of("tpmsFrTemp"), "°F", null, "Vehicle.Chassis.Axle.Row1.Wheel.Right.Tire.Temperature"));
        e.add(new SignalCatalog.Entry(T_RL, "tire_temp_rl", List.of("tpmsRlTemp"), "°F", null, "Vehicle.Chassis.Axle.Row2.Wheel.Left.Tire.Temperature"));
        e.add(new SignalCatalog.Entry(T_RR, "tire_temp_rr", List.of("tpmsRrTemp"), "°F", null, "Vehicle.Chassis.Axle.Row2.Wheel.Right.Tire.Temperature"));
        e.add(new SignalCatalog.Entry(T_MAX, "tire_temp_max", List.of("tireTempMaxExp"), "°F", null, "Vehicle.CMS.TireTempMax"));
        e.add(new SignalCatalog.Entry(COOLANT, "coolant_temp", List.of("coolantTemp"), "°F", null, "Vehicle.CMS.CoolantTemp"));
        e.add(new SignalCatalog.Entry(KPA_SIGNAL, "pressure_kpa", List.of(), "kPa", null, "Vehicle.Test.PressureKpa"));
        e.add(new SignalCatalog.Entry(UNITLESS_SIGNAL, "unitless_value", List.of(), "", null, "Vehicle.Test.Unitless"));
        e.add(new SignalCatalog.Entry(BOOL_SIGNAL, "bool_value", List.of(), "bool", null, "Vehicle.Test.Bool"));
        e.add(new SignalCatalog.Entry(P_FL_ALIAS, "tirePressureFrontLeftAlias", List.of(), "PSI", P_FL, "Vehicle.Test.AliasOfFl"));
        return e;
    }

    public static SignalCatalog catalog() {
        return SignalCatalog.of(entries());
    }

    /**
     * VSS 6.1 catalog: tire pressures in kPa, tire/coolant temps in Celsius; tire_temp_max (211)
     * stays °F as a CMS extension. Merged field alternates from VSS 6.1 cleanup:
     * 257 gains "powertrainEngineCoolantTemp", 211 gains "tiresMaxTemp"; 196–205 keep their
     * "tires??Pressure" alternates from entries().
     */
    public static SignalCatalog vssCatalog() {
        List<SignalCatalog.Entry> e = new ArrayList<>();
        e.add(new SignalCatalog.Entry(P_FL, "tire_pressure_fl", List.of("tpmsFlPress", "tiresFLPressure", "tire_fl"), "kPa", null, "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure"));
        e.add(new SignalCatalog.Entry(P_FR, "tire_pressure_fr", List.of("tpmsFrPress", "tiresFRPressure", "tire_fr"), "kPa", null, "Vehicle.Chassis.Axle.Row1.Wheel.Right.Tire.Pressure"));
        e.add(new SignalCatalog.Entry(P_RL, "tire_pressure_rl", List.of("tpmsRlPress", "tiresRLPressure", "tire_rl"), "kPa", null, "Vehicle.Chassis.Axle.Row2.Wheel.Left.Tire.Pressure"));
        e.add(new SignalCatalog.Entry(P_RR, "tire_pressure_rr", List.of("tpmsRrPress", "tiresRRPressure", "tire_rr"), "kPa", null, "Vehicle.Chassis.Axle.Row2.Wheel.Right.Tire.Pressure"));
        e.add(new SignalCatalog.Entry(T_FL, "tire_temp_fl", List.of("tpmsFlTemp"), "Celsius", null, "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.AirTemperature"));
        e.add(new SignalCatalog.Entry(T_FR, "tire_temp_fr", List.of("tpmsFrTemp"), "Celsius", null, "Vehicle.Chassis.Axle.Row1.Wheel.Right.Tire.AirTemperature"));
        e.add(new SignalCatalog.Entry(T_RL, "tire_temp_rl", List.of("tpmsRlTemp"), "Celsius", null, "Vehicle.Chassis.Axle.Row2.Wheel.Left.Tire.AirTemperature"));
        e.add(new SignalCatalog.Entry(T_RR, "tire_temp_rr", List.of("tpmsRrTemp"), "Celsius", null, "Vehicle.Chassis.Axle.Row2.Wheel.Right.Tire.AirTemperature"));
        // 211: CMS extension, stays °F; gains merged alternate "tiresMaxTemp" (71→211)
        e.add(new SignalCatalog.Entry(T_MAX, "tire_temp_max", List.of("tireTempMaxExp", "tiresMaxTemp"), "°F", null, "Vehicle.CMS.TireTempMax"));
        // 257: gains merged alternate "powertrainEngineCoolantTemp" (50→257)
        e.add(new SignalCatalog.Entry(COOLANT, "coolant_temp", List.of("coolantTemp", "powertrainEngineCoolantTemp"), "Celsius", null, "Vehicle.Powertrain.CombustionEngine.EngineCoolant.Temperature"));
        e.add(new SignalCatalog.Entry(KPA_SIGNAL, "pressure_kpa", List.of(), "kPa", null, "Vehicle.Test.PressureKpa"));
        e.add(new SignalCatalog.Entry(UNITLESS_SIGNAL, "unitless_value", List.of(), "", null, "Vehicle.Test.Unitless"));
        e.add(new SignalCatalog.Entry(BOOL_SIGNAL, "bool_value", List.of(), "bool", null, "Vehicle.Test.Bool"));
        e.add(new SignalCatalog.Entry(P_FL_ALIAS, "tirePressureFrontLeftAlias", List.of(), "kPa", P_FL, "Vehicle.Test.AliasOfFl"));
        return SignalCatalog.of(e);
    }

    /** The three stage 1 rule rows as JSON, in file order (fast leak, engine overheat, tire overheating). */
    public static List<JsonNode> stage1Rows() {
        try (InputStream in = TestCatalog.class.getResourceAsStream("/critical-events/rules/stage1-rules.test.json")) {
            List<JsonNode> out = new ArrayList<>();
            for (JsonNode n : MAPPER.readTree(in)) out.add(n);
            return out;
        } catch (Exception e) {
            throw new IllegalStateException(e);
        }
    }

    /** A stage 1 row by event id, as a mutable deep copy (tests edit it to build bad rows). */
    public static com.fasterxml.jackson.databind.node.ObjectNode row(String eventId) {
        for (JsonNode n : stage1Rows()) {
            if (eventId.equals(n.path("event_id").asText())) return (com.fasterxml.jackson.databind.node.ObjectNode) n.deepCopy();
        }
        throw new IllegalArgumentException(eventId);
    }
}
