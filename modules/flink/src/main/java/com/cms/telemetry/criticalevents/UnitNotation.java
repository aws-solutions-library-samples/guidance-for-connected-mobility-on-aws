// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import java.util.Map;

/**
 * Unit notation table for rule-vs-catalog unit checks (spec D2). Implemented by T2.1.
 *
 * <p>Both the rule's {@code inputs[].unit} and the catalog unit of the input's signal ID go through
 * {@link #normalise} before comparing. The table is the VSS 6.1 spec's CMS-to-VSS notation table
 * ({@code cms-wt-vss-61/.kiro/specs/2026-12-07-vss-6-1-signal-alignment/spec.md:108-117}): a CMS unit the table lists
 * and its VSS spelling normalise to one token ({@code %} and {@code percent}, {@code °C} and {@code Celsius}); every
 * other unit compares as its own exact text, so {@code PSI} ≠ {@code psi} ≠ {@code kPa}.
 *
 * <p>"No unit": {@code null}, {@code ""}, whitespace, and every unit the table maps to no unit ({@code bool},
 * {@code enum}, ...) normalise to {@code null}. A threshold rule on such an input is refused
 * ({@code EVENT_RULE_UNIT_MISSING}).
 */
public final class UnitNotation {
    private UnitNotation() {}

    // Units that map to null ("no unit")
    private static final java.util.Set<String> NO_UNIT = java.util.Set.of(
            "bool", "enum", "count", "level"
    );

    // CMS → VSS canonical token (both sides of each pair normalise to the right-hand value)
    private static final Map<String, String> TABLE = Map.of(
            "%",        "percent",
            "°C",       "Celsius",
            "deg",      "degrees",
            "deg/s",    "degrees/s",
            "m/s²",     "m/s^2",
            "seconds",  "s",
            "hrs",      "h",
            "L/h",      "l/h"
    );

    /**
     * @return the normalised token for {@code unit}, or {@code null} for "no unit". A non-empty unit the table
     *         doesn't list returns its trimmed text unchanged (two unknown units compare by exact text).
     */
    public static String normalise(String unit) {
        if (unit == null) return null;
        String t = unit.trim();
        if (t.isEmpty()) return null;
        if (NO_UNIT.contains(t)) return null;
        String mapped = TABLE.get(t);
        if (mapped != null) return mapped;
        // VSS canonical forms that appear on the right side of the table also normalise to themselves
        // (e.g. "percent" → "percent", "Celsius" → "Celsius")
        // They aren't in TABLE keys, but we just return trimmed text which is correct.
        return t;
    }

    /** True only when both normalise to the same non-null token. */
    public static boolean sameUnit(String a, String b) {
        String na = normalise(a);
        if (na == null) return false;
        return na.equals(normalise(b));
    }
}
