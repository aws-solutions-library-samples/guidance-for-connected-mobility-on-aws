// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;

import java.io.InputStream;
import java.util.HashMap;
import java.util.Iterator;
import java.util.Map;

/**
 * Converts a CMS-unit telemetry record to VSS 6.1 units for the replay gate tests (T5.1).
 *
 * <p>Uses {@code /critical-events/rules/vss-conversions.json} (factor/offset per signal ID).
 * Every numeric top-level field that maps — via the provided {@link SignalCatalog}'s
 * {@link SignalCatalog#fieldsFor} — to a signal ID with a conversion entry is rewritten
 * as {@code value * factor + offset}. All other fields (including signal 211 / tire_temp_max,
 * which is a CMS extension with no conversion entry) are passed through unchanged.
 * Nested objects and arrays are not traversed; only top-level record fields are converted.
 */
public final class VssUnits {
    /** [factor, offset] */
    private final Map<String, double[]> fieldConversions;
    private static final ObjectMapper MAPPER = new ObjectMapper();

    private VssUnits(Map<String, double[]> fieldConversions) {
        this.fieldConversions = fieldConversions;
    }

    /** Builds a converter wired to the given VSS catalog. */
    public static VssUnits forCatalog(SignalCatalog catalog) {
        Map<Integer, double[]> convById = loadConversions();
        Map<String, double[]> fieldConv = new HashMap<>();
        for (Map.Entry<Integer, double[]> e : convById.entrySet()) {
            for (String field : catalog.fieldsFor(e.getKey())) {
                fieldConv.put(field, e.getValue());
            }
        }
        return new VssUnits(fieldConv);
    }

    /**
     * Returns a new JSON object with converted numeric fields; the original is not mutated.
     * Non-numeric, nested, or unknown fields are copied unchanged.
     */
    public JsonNode convert(JsonNode record) {
        ObjectNode out = (ObjectNode) record.deepCopy();
        Iterator<Map.Entry<String, JsonNode>> it = record.fields();
        while (it.hasNext()) {
            Map.Entry<String, JsonNode> e = it.next();
            JsonNode v = e.getValue();
            if (v.isNumber()) {
                double[] conv = fieldConversions.get(e.getKey());
                if (conv != null) {
                    out.put(e.getKey(), v.asDouble() * conv[0] + conv[1]);
                }
            }
        }
        return out;
    }

    private static Map<Integer, double[]> loadConversions() {
        try (InputStream in = VssUnits.class.getResourceAsStream(
                "/critical-events/rules/vss-conversions.json")) {
            if (in == null) throw new IllegalStateException("vss-conversions.json not on classpath");
            JsonNode root = MAPPER.readTree(in);
            Map<Integer, double[]> out = new HashMap<>();
            Iterator<Map.Entry<String, JsonNode>> it = root.fields();
            while (it.hasNext()) {
                Map.Entry<String, JsonNode> e = it.next();
                if ("source".equals(e.getKey())) continue;
                int id = Integer.parseInt(e.getKey());
                double factor = e.getValue().get("factor").asDouble();
                double offset = e.getValue().get("offset").asDouble();
                out.put(id, new double[]{factor, offset});
            }
            return out;
        } catch (Exception e) {
            throw new IllegalStateException("failed to load vss-conversions.json", e);
        }
    }
}
