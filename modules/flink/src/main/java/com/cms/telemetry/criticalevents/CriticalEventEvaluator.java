// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.cms.telemetry.ConditionAst;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;

/**
 * Evaluates parsed FWE condition trees against one car's {@link CarSignals} (spec D2, § Window semantics). Pure, no
 * Flink types; implemented by T2.1, which may add a public {@code Object tree()} accessor to {@link ConditionAst}
 * (the only change allowed outside this package).
 *
 * <p>Tree nodes are the maps {@code ConditionParser} builds: {@code or}, {@code and}, {@code not}, {@code cmp}
 * ({@code left}, {@code right}), {@code arith}, {@code const}, {@code signal} (latest value), {@code window}
 * ({@code signal}, {@code periodMs}; {@code LAST_WINDOW_*} → {@link WindowState#last}, {@code PREV_LAST_WINDOW_*} →
 * {@link WindowState#prevLast}), {@code fn} ({@code abs ceil floor pow log min max}). Semantics as FWE v1.3.5
 * (docs/tech.md § FWE conditions F4, F5, F17): any undefined operand makes the whole expression
 * {@link Truth#UNDEFINED}, which never matches; comparisons and arithmetic take numbers (a boolean is 0/1);
 * AND/OR/NOT take booleans (a number is true when non-zero); {@code ==}/{@code !=} use an absolute tolerance of
 * 0.001; a division by zero or a math domain error is undefined.
 */
public final class CriticalEventEvaluator {
    private CriticalEventEvaluator() {}

    public enum Truth { TRUE, FALSE, UNDEFINED }

    /** The first TRUE term of a form. */
    public static final class TermMatch {
        public final int termIndex;
        /** The term's label (e.g. "FL"), or null for a single unlabelled condition. */
        public final String label;
        /**
         * For a completed {@code hold} term: car time of the hold's first TRUE evaluation
         * ({@link HoldTracker#holdStartCarMs}); -1 for a window/threshold match. Not kept in Flink state.
         */
        public final long holdStartCarMs;

        public TermMatch(int termIndex, String label) {
            this(termIndex, label, -1L);
        }

        public TermMatch(int termIndex, String label, long holdStartCarMs) {
            this.termIndex = termIndex;
            this.label = label;
            this.holdStartCarMs = holdStartCarMs;
        }

        /** True when this match is a completed hold (carries the hold's start car time). */
        public boolean isHold() {
            return holdStartCarMs >= 0;
        }
    }

    public static Truth evaluate(ConditionAst ast, CarSignals signals) {
        if (ast == null || ast.isError()) return Truth.UNDEFINED;
        Object r = evalNode(ast.tree(), signals);
        if (r == null) return Truth.UNDEFINED;
        Boolean b = toBool(r);
        return b == null ? Truth.UNDEFINED : (b ? Truth.TRUE : Truth.FALSE);
    }

    /** The first term, in order, that evaluates TRUE, or null when none does. */
    public static TermMatch firstMatch(EventRule.Form form, CarSignals signals) {
        for (int i = 0; i < form.terms.size(); i++) {
            EventRule.Term t = form.terms.get(i);
            if (evaluate(t.ast, signals) == Truth.TRUE)
                return new TermMatch(i, t.label);
        }
        return null;
    }

    /** Registers in {@code signals} every (signal, period) the form's terms and clear read through window nodes. */
    public static void trackForm(EventRule.Form form, CarSignals signals) {
        for (EventRule.Term t : form.terms) trackWindows(t.ast, signals);
        if (form.clear != null) trackWindows(form.clear.ast, signals);
    }

    // ── private helpers ───────────────────────────────────────────────────────

    private static void trackWindows(ConditionAst ast, CarSignals signals) {
        if (ast != null && !ast.isError()) trackNode(ast.tree(), signals);
    }

    @SuppressWarnings("unchecked")
    private static void trackNode(Object node, CarSignals signals) {
        if (!(node instanceof Map)) return;
        Map<String, Object> m = (Map<String, Object>) node;
        if (m.containsKey("window")) {
            signals.track((int) m.get("signal"), ((Number) m.get("periodMs")).longValue());
            return;
        }
        for (Object v : m.values()) {
            if (v instanceof Map) {
                trackNode(v, signals);
            } else if (v instanceof List) {
                for (Object item : (List<?>) v) {
                    if (item instanceof Map) trackNode(item, signals);
                    else if (item instanceof List)          // mret pair list
                        for (Object sub : (List<?>) item)
                            if (sub instanceof Map) trackNode(sub, signals);
                }
            }
        }
    }

    @SuppressWarnings("unchecked")
    private static Object evalNode(Object node, CarSignals signals) {
        if (!(node instanceof Map)) return null;
        Map<String, Object> m = (Map<String, Object>) node;

        if (m.containsKey("const"))
            return ((Number) m.get("const")).doubleValue();

        if (m.containsKey("signal") && !m.containsKey("window"))
            return signals.latest((int) m.get("signal"));

        if (m.containsKey("window")) {
            String wt = (String) m.get("window");
            int sid = (int) m.get("signal");
            long pms = ((Number) m.get("periodMs")).longValue();
            WindowState ws = signals.window(sid, pms);
            if (ws == null) return null;
            WindowState.Stats s = wt.startsWith("PREV_") ? ws.prevLast() : ws.last();
            if (s == null) return null;
            if (wt.endsWith("_MIN")) return s.min;
            if (wt.endsWith("_MAX")) return s.max;
            return s.avg;
        }

        if (m.containsKey("fn")) {
            String name = (String) m.get("fn");
            List<Object> argNodes = (List<Object>) m.get("args");
            List<Double> nums = new ArrayList<>(argNodes.size());
            for (Object a : argNodes) {
                Double d = toNum(evalNode(a, signals));
                if (d == null) return null;
                nums.add(d);
            }
            return applyFn(name, nums);
        }

        if (m.containsKey("arith")) {
            String op = (String) m.get("arith");
            Double l = toNum(evalNode(m.get("left"), signals));
            Double r = toNum(evalNode(m.get("right"), signals));
            if (l == null || r == null) return null;
            switch (op) {
                case "+": return l + r;
                case "-": return l - r;
                case "*": return l * r;
                case "/": return r == 0.0 ? null : l / r;
                default:  return null;
            }
        }

        if (m.containsKey("cmp")) {
            String op = (String) m.get("cmp");
            Double l = toNum(evalNode(m.get("left"), signals));
            Double r = toNum(evalNode(m.get("right"), signals));
            if (l == null || r == null) return null;
            switch (op) {
                case ">":  return l > r;
                case ">=": return l >= r;
                case "<":  return l < r;
                case "<=": return l <= r;
                case "==": return Math.abs(l - r) <= 0.001;
                case "!=": return Math.abs(l - r) > 0.001;
                default:   return null;
            }
        }

        if (m.containsKey("not")) {
            Boolean b = toBool(evalNode(m.get("not"), signals));
            return b == null ? null : !b;
        }

        if (m.containsKey("and")) {
            List<Object> children = (List<Object>) m.get("and");
            // Evaluate all children; any UNDEFINED → UNDEFINED (FWE F4, no short-circuit on false)
            Object[] vals = new Object[children.size()];
            for (int i = 0; i < children.size(); i++) {
                vals[i] = evalNode(children.get(i), signals);
                if (vals[i] == null) return null;
            }
            for (Object v : vals) {
                Boolean b = toBool(v);
                if (b != null && !b) return false;
            }
            return true;
        }

        if (m.containsKey("or")) {
            List<Object> children = (List<Object>) m.get("or");
            Object[] vals = new Object[children.size()];
            for (int i = 0; i < children.size(); i++) {
                vals[i] = evalNode(children.get(i), signals);
                if (vals[i] == null) return null;
            }
            for (Object v : vals) {
                Boolean b = toBool(v);
                if (b != null && b) return true;
            }
            return false;
        }

        return null; // mret, name_literal, unknown → UNDEFINED
    }

    private static Double toNum(Object v) {
        if (v == null) return null;
        if (v instanceof Double) return (Double) v;
        if (v instanceof Boolean) return (Boolean) v ? 1.0 : 0.0;
        return null;
    }

    private static Boolean toBool(Object v) {
        if (v == null) return null;
        if (v instanceof Boolean) return (Boolean) v;
        if (v instanceof Double) return (Double) v != 0.0;
        return null;
    }

    private static Double applyFn(String name, List<Double> nums) {
        double r;
        switch (name) {
            case "abs":   r = Math.abs(nums.get(0)); break;
            case "ceil":  r = Math.ceil(nums.get(0)); break;
            case "floor": r = Math.floor(nums.get(0)); break;
            case "pow":   r = Math.pow(nums.get(0), nums.get(1)); break;
            case "log": {
                double base = nums.get(0), val = nums.get(1);
                r = Math.log(val) / Math.log(base);
                break;
            }
            case "min":   r = nums.stream().mapToDouble(Double::doubleValue).min().orElse(0); break;
            case "max":   r = nums.stream().mapToDouble(Double::doubleValue).max().orElse(0); break;
            default: return null;
        }
        return Double.isFinite(r) ? r : null;
    }
}
