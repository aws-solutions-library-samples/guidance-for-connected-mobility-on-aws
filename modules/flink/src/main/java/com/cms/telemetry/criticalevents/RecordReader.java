// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.JsonNode;

import java.util.ArrayList;
import java.util.Collection;
import java.util.Comparator;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;

/**
 * Reads rule inputs out of one {@code cms-telemetry-preprocessed} record (spec D2, D3). Pure; implemented by T2.1.
 *
 * <p>Record shapes: simulator records carry {@code timestamp} (epoch ms; car time for the simulator); FW records
 * ({@code FWTelemetryProcessor:296-397}) carry {@code timestamp} (cloud receive time), {@code vehicleTime} (largest
 * sample time) and {@code signalTimes} (field → sample time, epoch ms); OEM records follow
 * {@code OEMTelemetryProcessor:245}. Values sit at the record's top level under their {@code json_field}.
 */
public final class RecordReader {
    private RecordReader() {}

    /** One input value read from a record. */
    public static final class Reading {
        public final int signalId;
        public final String field;
        public final double value;
        /** {@code signalTimes[field]}, else the record car time. */
        public final long carTimeMs;

        public Reading(int signalId, String field, double value, long carTimeMs) {
            this.signalId = signalId;
            this.field = field;
            this.value = value;
            this.carTimeMs = carTimeMs;
        }
    }

    /**
     * Record car time: {@code vehicleTime}, else {@code timestamp} (epoch ms, number or numeric string).
     * @return -1 when the record has neither
     */
    public static long recordCarTimeMs(JsonNode record) {
        JsonNode vt = record.get("vehicleTime");
        if (vt != null && !vt.isNull() && vt.isNumber()) {
            return vt.asLong();
        }
        JsonNode ts = record.get("timestamp");
        if (ts != null && !ts.isNull()) {
            if (ts.isNumber()) return ts.asLong();
            if (ts.isTextual()) {
                try { return Long.parseLong(ts.asText()); } catch (NumberFormatException ignored) {}
            }
        }
        return -1L;
    }

    /**
     * One reading per requested ID that the record carries: the first field of {@link SignalCatalog#fieldsFor}
     * present with a finite numeric value (number, or a numeric string) wins. A JSON boolean reads as 1/0 only for a
     * signal whose catalog unit is {@code bool} or empty (ignition 60: MQTT cars send {@code "ignitionOn": true}, FWE
     * cars 1/0; hazards 139 has catalog unit {@code ""}; stage 2 decision 7); for any other unit a boolean gives no
     * reading. Nulls, non-numeric strings
     * and missing fields give no reading. Never reads the record's {@code signals} map or any path-keyed field.
     * Valid ranges are not applied here (see {@link EventRule.Input#isValid}).
     */
    public static List<Reading> read(JsonNode record, SignalCatalog catalog, Collection<Integer> signalIds) {
        long defaultCarTimeMs = recordCarTimeMs(record);
        JsonNode signalTimes = record.get("signalTimes");

        List<Reading> results = new ArrayList<>();
        for (int signalId : signalIds) {
            List<String> fields = catalog.fieldsFor(signalId);
            String unit = catalog.unitOf(signalId);
            boolean boolUnit = "bool".equals(unit) || "".equals(unit);
            for (String field : fields) {
                JsonNode node = record.get(field);
                if (node == null || node.isNull()) continue;
                double value;
                if (node.isBoolean()) {
                    if (!boolUnit) continue;
                    value = node.asBoolean() ? 1.0 : 0.0;
                } else if (node.isNumber()) {
                    value = node.asDouble();
                } else if (node.isTextual()) {
                    try { value = Double.parseDouble(node.asText()); }
                    catch (NumberFormatException e) { continue; }
                } else {
                    continue;
                }
                if (!Double.isFinite(value)) continue;
                // Determine carTimeMs: signalTimes[field] if present, else default
                long carTimeMs = defaultCarTimeMs;
                if (signalTimes != null && !signalTimes.isNull()) {
                    JsonNode st = signalTimes.get(field);
                    if (st != null && !st.isNull() && st.isNumber()) {
                        carTimeMs = st.asLong();
                    }
                }
                results.add(new Reading(signalId, field, value, carTimeMs));
                break; // first field that has a valid value wins
            }
        }
        return results;
    }

    /** What {@link #readSamples} read from a car-trigger record's {@code samples}, and what it dropped. */
    public static final class Samples {
        /** Per requested signal ID, readings in car-time order (ties keep field-lookup order). */
        public final Map<Integer, List<Reading>> bySignal = new LinkedHashMap<>();
        /** Samples with a NaN or infinite value (or a non-numeric one). */
        public int nonFinite;
        /** Samples dated more than the future tolerance past processing time (stage 1 S5). */
        public int future;
        /** Second and later samples at one car time within one field. */
        public int duplicates;
    }

    /**
     * Reads a car-trigger record's {@code samples} ({@code {field: [{"t": carTimeMs, "v": value}, ...]}},
     * {@code FWTelemetryProcessor.addFullSamples}, stage 2b D6) for {@code signalIds}, with {@link #read}'s rules:
     * every field of {@link SignalCatalog#fieldsFor} is read and their samples are merged by car time (unlike
     * {@link #read}, which stops at the first field: an upload's samples of one signal may sit under several keys);
     * a value is a number, a numeric string, or a boolean for a {@code bool}/empty-unit signal; NaN and infinities
     * are dropped. A sample whose {@code t} is not an integral number is skipped. A sample with
     * {@code t - nowMs > futureToleranceMs} is dropped (stage 1 S5, per sample). Within one field, a second sample at
     * a car time already read is dropped. Valid ranges are not applied here.
     */
    public static Samples readSamples(JsonNode record, SignalCatalog catalog, Collection<Integer> signalIds,
                                      long nowMs, long futureToleranceMs) {
        Samples out = new Samples();
        JsonNode samples = record.get("samples");
        if (samples == null || !samples.isObject()) return out;
        for (int signalId : signalIds) {
            String unit = catalog.unitOf(signalId);
            boolean boolUnit = "bool".equals(unit) || "".equals(unit);
            List<Reading> merged = new ArrayList<>();
            for (String field : catalog.fieldsFor(signalId)) {
                JsonNode arr = samples.get(field);
                if (arr == null || !arr.isArray()) continue;
                Set<Long> seen = new HashSet<>();
                for (JsonNode s : arr) {
                    JsonNode t = s.get("t");
                    if (t == null || !t.isIntegralNumber()) continue;
                    Double value = numeric(s.get("v"), boolUnit);
                    if (value == null) continue;
                    if (!Double.isFinite(value)) { out.nonFinite++; continue; }
                    long carTimeMs = t.asLong();
                    if (carTimeMs - nowMs > futureToleranceMs) { out.future++; continue; }
                    if (!seen.add(carTimeMs)) { out.duplicates++; continue; }
                    merged.add(new Reading(signalId, field, value, carTimeMs));
                }
            }
            if (merged.isEmpty()) continue;
            merged.sort(Comparator.comparingLong(r -> r.carTimeMs)); // stable: ties keep field order
            out.bySignal.put(signalId, merged);
        }
        return out;
    }

    /** {@link #read}'s value rules; NaN for a non-numeric string (dropped as non-finite); null for no value. */
    private static Double numeric(JsonNode node, boolean boolUnit) {
        if (node == null || node.isNull()) return null;
        if (node.isBoolean()) return boolUnit ? (node.asBoolean() ? 1.0 : 0.0) : null;
        if (node.isNumber()) return node.asDouble();
        if (node.isTextual()) {
            try { return Double.parseDouble(node.asText()); }
            catch (NumberFormatException e) { return Double.NaN; }
        }
        return null;
    }
}
