// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.CommonTypes.*;

import java.util.*;

/**
 * Builds a {@link ConditionNode} protobuf tree from a {@link ConditionAst}
 * produced by {@link ConditionParser} (spec 2026-12-02 §D3, D10).
 *
 * <h3>Tree-shape rules (§D3)</h3>
 * <ul>
 *   <li>Runs of AND/OR are stored in the AST as flat lists; the builder converts
 *       them to balanced binary trees:
 *       {@code build([a]) = a}, {@code build([a1..an]) = OP(build(first ⌈n/2⌉), build(rest))}.
 *       Because undefined propagates through every operator (F4), the balanced
 *       tree and a left-leaning chain are semantically equivalent.
 *   <li>Arithmetic keeps its written shape (left-associative, already binary in the AST).
 *   <li>Math functions ({@code abs}, {@code ceil}, {@code floor}, {@code pow},
 *       {@code log}, {@code min}, {@code max}) become
 *       {@link ConditionNode.NodeFunction.CustomFunction} nodes with the
 *       FWE function name and each argument as a {@code params} child.
 *   <li>{@code multi_rising_edge_trigger} becomes
 *       {@code CustomFunction{MULTI_RISING_EDGE_TRIGGER, [name1_str, cond1, name2_str, cond2, …]}}
 *       — trigger names as {@link ConditionNode#getNodeStringValue()} params, in order.
 *   <li>Window functions become {@link ConditionNode.NodeFunction.WindowFunction} nodes.
 * </ul>
 */
public final class ConditionTreeBuilder {

    private ConditionTreeBuilder() {}

    /**
     * Builds a {@link ConditionNode} from a successfully-parsed {@link ConditionAst}.
     *
     * @param ast a non-error AST from {@link ConditionParser#parse}
     * @return the root {@link ConditionNode}
     * @throws IllegalArgumentException if {@code ast} is an error or null
     * @throws IllegalStateException    if the internal tree shape is unexpected
     */
    public static ConditionNode build(ConditionAst ast) {
        if (ast == null || ast.isError()) {
            throw new IllegalArgumentException("ConditionTreeBuilder.build: ast must be a success");
        }
        // ConditionAst stores the raw tree as Object (package-private); we access it via
        // the JSON round-trip that ConditionAst.toTreeJson() exposes, then re-parse with
        // Jackson so we can walk the same Map<String,Object> structure the parser produced.
        // However, the internal tree is already the Object from the parser — we can call
        // the internal treeDepth helper (package-private) and use the JSON as a bridge.
        //
        // Simpler: we directly walk the tree through a JSON->Object bridge, since
        // ConditionAst stores Object internally and serialises it via Jackson.
        try {
            com.fasterxml.jackson.databind.ObjectMapper om =
                    new com.fasterxml.jackson.databind.ObjectMapper();
            Object tree = om.readValue(ast.toTreeJson(), Object.class);
            return buildNode(tree);
        } catch (Exception e) {
            throw new IllegalStateException("ConditionTreeBuilder: failed to build tree: " + e.getMessage(), e);
        }
    }

    // ── Internal tree walker ──────────────────────────────────────────────────

    @SuppressWarnings("unchecked")
    private static ConditionNode buildNode(Object node) {
        if (!(node instanceof Map)) {
            throw new IllegalStateException("ConditionTreeBuilder: unexpected non-Map node: " + node);
        }
        Map<String, Object> m = (Map<String, Object>) node;

        // AND
        if (m.containsKey("and")) {
            List<Object> children = (List<Object>) m.get("and");
            return buildLogical(ConditionNode.NodeOperator.Operator.LOGICAL_AND, children);
        }

        // OR
        if (m.containsKey("or")) {
            List<Object> children = (List<Object>) m.get("or");
            return buildLogical(ConditionNode.NodeOperator.Operator.LOGICAL_OR, children);
        }

        // NOT
        if (m.containsKey("not")) {
            ConditionNode child = buildNode(m.get("not"));
            return ConditionNode.newBuilder()
                    .setNodeOperator(ConditionNode.NodeOperator.newBuilder()
                            .setOperator(ConditionNode.NodeOperator.Operator.LOGICAL_NOT)
                            .setLeftChild(child))
                    .build();
        }

        // CMP
        if (m.containsKey("cmp")) {
            String op = (String) m.get("cmp");
            ConditionNode left  = buildNode(m.get("left"));
            ConditionNode right = buildNode(m.get("right"));
            return ConditionNode.newBuilder()
                    .setNodeOperator(ConditionNode.NodeOperator.newBuilder()
                            .setOperator(cmpOperator(op))
                            .setLeftChild(left)
                            .setRightChild(right))
                    .build();
        }

        // ARITH
        if (m.containsKey("arith")) {
            String op = (String) m.get("arith");
            ConditionNode left  = buildNode(m.get("left"));
            ConditionNode right = buildNode(m.get("right"));
            return ConditionNode.newBuilder()
                    .setNodeOperator(ConditionNode.NodeOperator.newBuilder()
                            .setOperator(arithOperator(op))
                            .setLeftChild(left)
                            .setRightChild(right))
                    .build();
        }

        // SIGNAL
        if (m.containsKey("signal") && !m.containsKey("window")) {
            int id = ((Number) m.get("signal")).intValue();
            return ConditionNode.newBuilder().setNodeSignalId(id).build();
        }

        // CONST
        if (m.containsKey("const")) {
            double v = ((Number) m.get("const")).doubleValue();
            return ConditionNode.newBuilder().setNodeDoubleValue(v).build();
        }

        // NAME_LITERAL (string literal — should only appear inside mret params)
        if (m.containsKey("name_literal")) {
            String s = (String) m.get("name_literal");
            return ConditionNode.newBuilder().setNodeStringValue(s).build();
        }

        // WINDOW
        if (m.containsKey("window")) {
            String winName = (String) m.get("window");
            int    sigId   = ((Number) m.get("signal")).intValue();
            ConditionNode.NodeFunction.WindowFunction wf =
                    ConditionNode.NodeFunction.WindowFunction.newBuilder()
                            .setSignalId(sigId)
                            .setWindowType(windowType(winName))
                            .build();
            return ConditionNode.newBuilder()
                    .setNodeFunction(ConditionNode.NodeFunction.newBuilder()
                            .setWindowFunction(wf))
                    .build();
        }

        // FN (math: abs, ceil, floor, pow, log, min, max)
        if (m.containsKey("fn")) {
            String fnName = (String) m.get("fn");
            List<Object> args = (List<Object>) m.get("args");
            ConditionNode.NodeFunction.CustomFunction.Builder cfb =
                    ConditionNode.NodeFunction.CustomFunction.newBuilder()
                            .setFunctionName(fnName);
            for (Object arg : args) {
                cfb.addParams(buildNode(arg));
            }
            return ConditionNode.newBuilder()
                    .setNodeFunction(ConditionNode.NodeFunction.newBuilder()
                            .setCustomFunction(cfb))
                    .build();
        }

        // MRET (multi_rising_edge_trigger)
        if (m.containsKey("mret")) {
            List<Object> pairs = (List<Object>) m.get("mret");
            ConditionNode.NodeFunction.CustomFunction.Builder cfb =
                    ConditionNode.NodeFunction.CustomFunction.newBuilder()
                            .setFunctionName("MULTI_RISING_EDGE_TRIGGER");
            for (Object pairObj : pairs) {
                List<Object> pair = (List<Object>) pairObj;
                // name as node_string_value
                String name = (String) pair.get(0);
                cfb.addParams(ConditionNode.newBuilder().setNodeStringValue(name).build());
                // condition
                cfb.addParams(buildNode(pair.get(1)));
            }
            return ConditionNode.newBuilder()
                    .setNodeFunction(ConditionNode.NodeFunction.newBuilder()
                            .setCustomFunction(cfb))
                    .build();
        }

        // PYTHON: custom_function('python', prefix, module, args...) (spec p481 D3)
        if (m.containsKey("python")) {
            Map<String, Object> py = (Map<String, Object>) m.get("python");
            ConditionNode.NodeFunction.CustomFunction.Builder cfb =
                    ConditionNode.NodeFunction.CustomFunction.newBuilder()
                            .setFunctionName("python");
            cfb.addParams(ConditionNode.newBuilder().setNodeStringValue((String) py.get("s3Prefix")).build());
            cfb.addParams(ConditionNode.newBuilder().setNodeStringValue((String) py.get("module")).build());
            for (Object arg : (List<Object>) py.get("args")) {
                cfb.addParams(buildNode(arg));
            }
            return ConditionNode.newBuilder()
                    .setNodeFunction(ConditionNode.NodeFunction.newBuilder()
                            .setCustomFunction(cfb))
                    .build();
        }

        throw new IllegalStateException("ConditionTreeBuilder: unrecognized node keys: " + m.keySet());
    }

    // ── Balanced binary build for AND/OR ─────────────────────────────────────

    /**
     * Recursively builds a balanced binary tree from a flat list of AND or OR operands.
     *
     * <p>Split: {@code ⌈n/2⌉} elements in the left subtree, {@code ⌊n/2⌋} in the right.
     * This matches the depth function in {@link ConditionParser#balancedDepth}.
     */
    private static ConditionNode buildLogical(
            ConditionNode.NodeOperator.Operator op, List<Object> children) {
        int n = children.size();
        if (n == 1) return buildNode(children.get(0));
        int half = (n + 1) / 2; // ceil(n/2)
        ConditionNode left  = buildLogical(op, children.subList(0, half));
        ConditionNode right = buildLogical(op, children.subList(half, n));
        return ConditionNode.newBuilder()
                .setNodeOperator(ConditionNode.NodeOperator.newBuilder()
                        .setOperator(op)
                        .setLeftChild(left)
                        .setRightChild(right))
                .build();
    }

    // ── Operator mappings ─────────────────────────────────────────────────────

    private static ConditionNode.NodeOperator.Operator cmpOperator(String op) {
        switch (op) {
            case ">":  return ConditionNode.NodeOperator.Operator.COMPARE_BIGGER;
            case "<":  return ConditionNode.NodeOperator.Operator.COMPARE_SMALLER;
            case ">=": return ConditionNode.NodeOperator.Operator.COMPARE_BIGGER_EQUAL;
            case "<=": return ConditionNode.NodeOperator.Operator.COMPARE_SMALLER_EQUAL;
            case "==": return ConditionNode.NodeOperator.Operator.COMPARE_EQUAL;
            case "!=": return ConditionNode.NodeOperator.Operator.COMPARE_NOT_EQUAL;
            default:
                throw new IllegalStateException("ConditionTreeBuilder: unknown cmp op: " + op);
        }
    }

    private static ConditionNode.NodeOperator.Operator arithOperator(String op) {
        switch (op) {
            case "+": return ConditionNode.NodeOperator.Operator.ARITHMETIC_PLUS;
            case "-": return ConditionNode.NodeOperator.Operator.ARITHMETIC_MINUS;
            case "*": return ConditionNode.NodeOperator.Operator.ARITHMETIC_MULTIPLY;
            case "/": return ConditionNode.NodeOperator.Operator.ARITHMETIC_DIVIDE;
            default:
                throw new IllegalStateException("ConditionTreeBuilder: unknown arith op: " + op);
        }
    }

    private static ConditionNode.NodeFunction.WindowFunction.WindowType windowType(String name) {
        switch (name) {
            case "LAST_WINDOW_MIN":      return ConditionNode.NodeFunction.WindowFunction.WindowType.LAST_WINDOW_MIN;
            case "LAST_WINDOW_MAX":      return ConditionNode.NodeFunction.WindowFunction.WindowType.LAST_WINDOW_MAX;
            case "LAST_WINDOW_AVG":      return ConditionNode.NodeFunction.WindowFunction.WindowType.LAST_WINDOW_AVG;
            case "PREV_LAST_WINDOW_MIN": return ConditionNode.NodeFunction.WindowFunction.WindowType.PREV_LAST_WINDOW_MIN;
            case "PREV_LAST_WINDOW_MAX": return ConditionNode.NodeFunction.WindowFunction.WindowType.PREV_LAST_WINDOW_MAX;
            case "PREV_LAST_WINDOW_AVG": return ConditionNode.NodeFunction.WindowFunction.WindowType.PREV_LAST_WINDOW_AVG;
            default:
                throw new IllegalStateException("ConditionTreeBuilder: unknown window type: " + name);
        }
    }
}
