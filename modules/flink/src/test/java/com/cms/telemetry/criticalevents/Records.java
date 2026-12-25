// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;

/**
 * Builds {@code cms-telemetry-preprocessed} records for tests (architect-owned shared fixture).
 * <ul>
 *   <li>{@link #sim}: simulator shape, car time in {@code timestamp} (epoch ms), values at the top level.</li>
 *   <li>{@link #fw}: FW shape ({@code FWTelemetryProcessor:296-397}): {@code timestamp} = cloud receive time,
 *       {@code vehicleTime} = largest sample time, {@code signalTimes} field → sample time, plus a path-keyed
 *       {@code signals} map the engine must never read.</li>
 * </ul>
 */
public final class Records {
    private static final ObjectMapper MAPPER = new ObjectMapper();

    private final ObjectNode root = MAPPER.createObjectNode();
    private final boolean fw;

    private Records(String vehicleId, boolean fw) {
        this.fw = fw;
        root.put("vehicleId", vehicleId);
    }

    public static Records sim(String vehicleId, long carTimeMs) {
        Records r = new Records(vehicleId, false);
        r.root.put("timestamp", carTimeMs);
        return r;
    }

    public static Records fw(String vehicleId, long receiveTimeMs) {
        Records r = new Records(vehicleId, true);
        r.root.put("timestamp", receiveTimeMs);
        r.root.putObject("signalTimes");
        r.root.putObject("signals");
        return r;
    }

    /** A top-level value (simulator), or a value with no sample time (FW). */
    public Records put(String field, double value) {
        root.put(field, value);
        return this;
    }

    /** FW value with its sample time; {@code vehicleTime} becomes the largest sample time. */
    public Records put(String field, double value, long sampleTimeMs) {
        if (!fw) throw new IllegalStateException("sample times are for FW records");
        root.put(field, value);
        ((ObjectNode) root.get("signalTimes")).put(field, sampleTimeMs);
        long vt = root.has("vehicleTime") ? root.get("vehicleTime").asLong() : Long.MIN_VALUE;
        if (sampleTimeMs > vt) root.put("vehicleTime", sampleTimeMs);
        return this;
    }

    /** A value only under the FW record's path-keyed {@code signals} map (never read by the engine). */
    public Records putPath(String vssPath, double value) {
        if (!fw) throw new IllegalStateException("signals map is FW-only");
        ((ObjectNode) root.get("signals")).put(vssPath, value);
        return this;
    }

    public Records putRaw(String field, String text) {
        root.put(field, text);
        return this;
    }

    public ObjectNode node() {
        return root;
    }

    public String json() {
        return root.toString();
    }
}
