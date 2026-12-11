// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.JsonNode;

import java.util.ArrayList;
import java.util.Collection;
import java.util.List;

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
     * present with a finite numeric value (number, or a numeric string) wins. Booleans, nulls, non-numeric strings
     * and missing fields give no reading. Never reads the record's {@code signals} map or any path-keyed field.
     * Valid ranges are not applied here (see {@link EventRule.Input#isValid}).
     */
    public static List<Reading> read(JsonNode record, SignalCatalog catalog, Collection<Integer> signalIds) {
        long defaultCarTimeMs = recordCarTimeMs(record);
        JsonNode signalTimes = record.get("signalTimes");

        List<Reading> results = new ArrayList<>();
        for (int signalId : signalIds) {
            List<String> fields = catalog.fieldsFor(signalId);
            for (String field : fields) {
                JsonNode node = record.get(field);
                if (node == null || node.isNull() || node.isBoolean()) continue;
                double value;
                if (node.isNumber()) {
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
}
