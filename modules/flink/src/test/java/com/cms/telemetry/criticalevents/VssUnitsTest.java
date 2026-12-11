// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.junit.Test;

import static org.junit.Assert.*;

/**
 * T5.1 unit tests for {@link VssUnits}: verifies conversion math and pass-through of untranslated signals.
 */
public class VssUnitsTest {
    private static final ObjectMapper MAPPER = new ObjectMapper();
    private static final double EPS = 1e-2;

    private static VssUnits vss() {
        return VssUnits.forCatalog(TestCatalog.vssCatalog());
    }

    // ── Conversion math ──────────────────────────────────────────────────────

    @Test
    public void tirePressure_15psi_to_kpa() throws Exception {
        // 15 PSI * 6.894757293168361 ≈ 103.42 kPa
        ObjectNode rec = MAPPER.createObjectNode()
                .put("vehicleId", "v1").put("timestamp", 1000L);
        rec.put("tire_pressure_fl", 15.0);
        JsonNode out = vss().convert(rec);
        assertEquals(103.42, out.get("tire_pressure_fl").asDouble(), EPS);
    }

    @Test
    public void tireTemp_212f_to_celsius() throws Exception {
        // 212 °F → 100 °C exactly: 212 * 5/9 + (-160/9) = 100
        ObjectNode rec = MAPPER.createObjectNode()
                .put("vehicleId", "v1").put("timestamp", 1000L);
        rec.put("tire_temp_fl", 212.0);
        JsonNode out = vss().convert(rec);
        assertEquals(100.0, out.get("tire_temp_fl").asDouble(), EPS);
    }

    @Test
    public void tireTempMax_211_unchanged() throws Exception {
        // signal 211 (tire_temp_max) is a CMS extension, no conversion entry → pass through
        ObjectNode rec = MAPPER.createObjectNode()
                .put("vehicleId", "v1").put("timestamp", 1000L);
        rec.put("tire_temp_max", 180.0);
        JsonNode out = vss().convert(rec);
        assertEquals(180.0, out.get("tire_temp_max").asDouble(), 1e-9);
    }

    @Test
    public void tiresFLPressure_alternate_converted() throws Exception {
        // "tiresFLPressure" is an alternate field for signal 196 (P_FL) → must be converted
        ObjectNode rec = MAPPER.createObjectNode()
                .put("vehicleId", "v1").put("timestamp", 1000L);
        rec.put("tiresFLPressure", 30.0);
        JsonNode out = vss().convert(rec);
        double expected = 30.0 * 6.894757293168361;
        assertEquals(expected, out.get("tiresFLPressure").asDouble(), EPS);
    }

    @Test
    public void nonNumericFieldsPassThrough() throws Exception {
        ObjectNode rec = MAPPER.createObjectNode()
                .put("vehicleId", "v1").put("timestamp", 1000L);
        rec.put("tire_pressure_fl", 32.0);
        rec.put("some_string", "hello");
        JsonNode out = vss().convert(rec);
        assertEquals("hello", out.get("some_string").asText());
    }

    @Test
    public void coolantTemp_converted() throws Exception {
        // coolant_temp: (230-32)*5/9 = 110 °C
        ObjectNode rec = MAPPER.createObjectNode()
                .put("vehicleId", "v1").put("timestamp", 1000L);
        rec.put("coolant_temp", 230.0);
        JsonNode out = vss().convert(rec);
        assertEquals(110.0, out.get("coolant_temp").asDouble(), EPS);
    }

    @Test
    public void powertrainEngineCoolantTemp_alternate_converted() throws Exception {
        // "powertrainEngineCoolantTemp" is an alternate of signal 257 (COOLANT)
        ObjectNode rec = MAPPER.createObjectNode()
                .put("vehicleId", "v1").put("timestamp", 1000L);
        rec.put("powertrainEngineCoolantTemp", 230.0);
        JsonNode out = vss().convert(rec);
        assertEquals(110.0, out.get("powertrainEngineCoolantTemp").asDouble(), EPS);
    }
}
