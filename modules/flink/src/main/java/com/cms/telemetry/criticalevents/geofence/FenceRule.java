// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import java.io.Serializable;
import java.util.LinkedHashMap;
import java.util.Map;

/** One rule on a fence (spec D3). */
public final class FenceRule implements Serializable {
    private static final long serialVersionUID = 1L;

    /** "enter" | "exit" | "dwell" | "speed" | "arrival". */
    public final String type;
    /** e.g. "minutes", "limit_kph". */
    public final Map<String, Double> params;
    /** null = always. */
    public final ActiveHours activeHours;

    public FenceRule(String type, Map<String, Double> params, ActiveHours activeHours) {
        this.type = type;
        this.params = params == null ? Map.of() : java.util.Collections.unmodifiableMap(new LinkedHashMap<>(params));
        this.activeHours = activeHours;
    }

    /** Full catalog event id for this rule type; null for an unknown type. */
    public String eventId() {
        if (type == null) return null;
        switch (type) {
            case "enter":   return "critical_event.geofence_enter";
            case "exit":    return "critical_event.geofence_exit";
            case "dwell":   return "critical_event.geofence_dwell";
            case "speed":   return "critical_event.geofence_speed";
            case "arrival": return "critical_event.geofence_missed_arrival";
            default:        return null;
        }
    }
}
