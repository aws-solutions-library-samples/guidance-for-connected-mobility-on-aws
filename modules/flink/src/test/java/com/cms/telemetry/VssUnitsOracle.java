package com.cms.telemetry;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;

import java.nio.file.Files;
import java.nio.file.Paths;

/**
 * Test oracle for spec 2026-12-07-vss-6-1-signal-alignment D11: the value a reader emits for an old-snapshot sample,
 * read from the canonical {@code deployment/config/vss/conversions-6.1.json} (not from the production
 * {@code VssUnitConversions}), so tests that decode through an old snapshot state the converted value
 * independently.
 */
final class VssUnitsOracle {

    private static final JsonNode CONVERSIONS;
    static {
        try {
            CONVERSIONS = new ObjectMapper().readTree(Files.readAllBytes(
                    Paths.get("..", "..", "deployment", "config", "vss", "conversions-6.1.json")));
        } catch (Exception e) {
            throw new IllegalStateException(e);
        }
    }

    private VssUnitsOracle() {}

    /** {@code factor·raw + offset} for {@code canonicalId}'s entry; {@code raw} when it has none. */
    static double old(int canonicalId, double raw) {
        JsonNode e = CONVERSIONS.get(String.valueOf(canonicalId));
        if (e == null) return raw;
        return e.get("factor").asDouble() * raw + e.get("offset").asDouble();
    }
}
