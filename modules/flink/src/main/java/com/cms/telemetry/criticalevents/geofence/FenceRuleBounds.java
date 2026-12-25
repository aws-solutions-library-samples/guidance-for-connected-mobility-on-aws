// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import java.io.Serializable;
import java.util.LinkedHashMap;
import java.util.Map;

/** Allowed rule types and their parameter bounds, built by the engine from the catalog rows (D3). */
public final class FenceRuleBounds implements Serializable {
    private static final long serialVersionUID = 1L;

    private final LinkedHashMap<String, LinkedHashMap<String, double[]>> boundsByType = new LinkedHashMap<>();

    /** key = rule type; value = param → {min, max} inclusive. A type with no params maps to an empty map. */
    public FenceRuleBounds(Map<String, Map<String, double[]>> boundsByType) {
        if (boundsByType == null) return;
        for (Map.Entry<String, Map<String, double[]>> e : boundsByType.entrySet()) {
            LinkedHashMap<String, double[]> params = new LinkedHashMap<>();
            if (e.getValue() != null) {
                for (Map.Entry<String, double[]> p : e.getValue().entrySet()) {
                    params.put(p.getKey(), p.getValue().clone());
                }
            }
            this.boundsByType.put(e.getKey(), params);
        }
    }

    /** True when no rule type is allowed (the catalog rows did not load): {@link FenceSource} refuses to load. */
    public boolean isEmpty() {
        return boundsByType.isEmpty();
    }

    /** The five D3 rule types; the engine evaluates fences only when the bounds hold all of them (T4.1). */
    public static final java.util.List<String> RULE_TYPES =
            java.util.List.of("enter", "exit", "dwell", "speed", "arrival");

    /** True when every one of {@link #RULE_TYPES} is allowed. */
    public boolean holdsAllRuleTypes() {
        return boundsByType.keySet().containsAll(RULE_TYPES);
    }

    /**
     * Bounds from the critical-event rules table items (spec D3): each {@code family: geofence} row with a
     * {@code fence_rule} S gives that type, its {@code param_bounds} M {@code {param: {min N, max N}}} the params.
     * A param without a numeric min and max is left out (FenceRow then refuses a rule using it). Never throws.
     */
    public static FenceRuleBounds fromCatalogRows(
            java.util.List<Map<String, software.amazon.awssdk.services.dynamodb.model.AttributeValue>> rows) {
        Map<String, Map<String, double[]>> m = new LinkedHashMap<>();
        if (rows == null) return new FenceRuleBounds(m);
        for (Map<String, software.amazon.awssdk.services.dynamodb.model.AttributeValue> row : rows) {
            software.amazon.awssdk.services.dynamodb.model.AttributeValue fam = row.get("family");
            software.amazon.awssdk.services.dynamodb.model.AttributeValue type = row.get("fence_rule");
            if (fam == null || !"geofence".equals(fam.s()) || type == null || type.s() == null) continue;
            Map<String, double[]> params = new LinkedHashMap<>();
            software.amazon.awssdk.services.dynamodb.model.AttributeValue pb = row.get("param_bounds");
            if (pb != null && pb.hasM()) {
                for (Map.Entry<String, software.amazon.awssdk.services.dynamodb.model.AttributeValue> e
                        : pb.m().entrySet()) {
                    if (!e.getValue().hasM()) continue;
                    Double min = num(e.getValue().m().get("min"));
                    Double max = num(e.getValue().m().get("max"));
                    if (min != null && max != null) params.put(e.getKey(), new double[]{min, max});
                }
            }
            m.put(type.s(), params);
        }
        return new FenceRuleBounds(m);
    }

    private static Double num(software.amazon.awssdk.services.dynamodb.model.AttributeValue v) {
        if (v == null || v.n() == null) return null;
        try {
            double d = Double.parseDouble(v.n());
            return Double.isFinite(d) ? d : null;
        } catch (NumberFormatException e) {
            return null;
        }
    }

    boolean allows(String type) {
        return type != null && boundsByType.containsKey(type);
    }

    /** Param → {min, max} for an allowed type (empty map for a type without params); null for an unknown type. */
    Map<String, double[]> paramsOf(String type) {
        return boundsByType.get(type);
    }
}
