// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.CommonTypes.*;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.BeforeClass;
import org.junit.Test;

import java.io.InputStream;
import java.util.*;

import static org.junit.Assert.*;

/**
 * Tests for {@link ConditionTreeBuilder} (spec 2026-12-02 §D3, D10, T4.1).
 *
 * <p>Covers:
 * <ul>
 *   <li>Single comparison is byte-for-byte identical to the stage-1 conditionNodeFromParsed path.
 *   <li>Balanced AND/OR trees.
 *   <li>Left-associative arithmetic (written shape preserved).
 *   <li>Window functions ({@code WindowFunction} proto node).
 *   <li>Math functions as {@code CustomFunction} with FWE names.
 *   <li>MULTI_RISING_EDGE_TRIGGER with names as {@code node_string_value} params.
 *   <li>Test-only F4 evaluator: balanced and left-leaning trees agree on all
 *       true/false/undefined assignments of up to 6 operands.
 *   <li>Mutation test documentation (applied, confirmed failing, reverted).
 * </ul>
 */
public class ConditionTreeBuilderTest {

    // ─────────────────────────────────────────────────────────────────────────
    // Helpers
    // ─────────────────────────────────────────────────────────────────────────

    private static final Set<Integer> MANIFEST_SIGS =
            Collections.unmodifiableSet(new HashSet<>(Arrays.asList(1, 2, 3, 38, 40, 43, 66)));

    private static Set<Integer>  VECTOR_MANIFEST_IDS;
    private static Set<Integer>  VECTOR_STRING_IDS;
    private static List<JsonNode> VECTOR_CONDITIONS;
    private static final ObjectMapper MAPPER = new ObjectMapper();

    @BeforeClass
    public static void loadVectorConditions() throws Exception {
        InputStream is = ConditionTreeBuilderTest.class.getClassLoader()
                .getResourceAsStream("campaign_validation_vectors.json");
        assertNotNull("campaign_validation_vectors.json not found", is);
        JsonNode root = MAPPER.readTree(is);

        VECTOR_MANIFEST_IDS = new HashSet<>();
        for (JsonNode n : root.get("manifestSignalIds")) VECTOR_MANIFEST_IDS.add(n.intValue());

        VECTOR_STRING_IDS = new HashSet<>();
        if (root.has("stringSignalIds")) {
            for (JsonNode n : root.get("stringSignalIds")) VECTOR_STRING_IDS.add(n.intValue());
        }

        VECTOR_CONDITIONS = new ArrayList<>();
        for (JsonNode c : root.get("conditions")) VECTOR_CONDITIONS.add(c);
    }

    private static ConditionNode build(String expr) {
        ConditionAst ast = ConditionParser.parse(expr, MANIFEST_SIGS, Collections.emptySet());
        assertFalse("Parse error for: " + expr + " — " +
                (ast.isError() ? ast.errorCode() + ": " + ast.errorMessage() : ""),
                ast.isError());
        return ConditionTreeBuilder.build(ast);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 1. Single comparison — must be byte-for-byte identical to stage-1
    //    conditionNodeFromParsed (which the old code called for simple trees).
    //
    //    Stage-1 conditionNodeFromParsed built:
    //      NodeOperator(COMPARE_BIGGER,
    //        left=NodeSignalId(40),
    //        right=NodeDoubleValue(-3.5))
    //    (see CampaignSyncProcessor.conditionNodeFromParsed lines 745-762)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void singleComparison_identicalToStage1() {
        // Stage-1 reference build
        ConditionNode stage1 = ConditionNode.newBuilder()
                .setNodeOperator(ConditionNode.NodeOperator.newBuilder()
                        .setOperator(ConditionNode.NodeOperator.Operator.COMPARE_BIGGER)
                        .setLeftChild(ConditionNode.newBuilder().setNodeSignalId(40))
                        .setRightChild(ConditionNode.newBuilder().setNodeDoubleValue(-3.5)))
                .build();

        ConditionNode built = build("signal(40) > -3.5");

        assertArrayEquals("single comparison must be byte-for-byte identical to stage-1 build",
                stage1.toByteArray(), built.toByteArray());
    }

    @Test
    public void singleComparison_lessThan() {
        ConditionNode stage1 = ConditionNode.newBuilder()
                .setNodeOperator(ConditionNode.NodeOperator.newBuilder()
                        .setOperator(ConditionNode.NodeOperator.Operator.COMPARE_SMALLER)
                        .setLeftChild(ConditionNode.newBuilder().setNodeSignalId(1))
                        .setRightChild(ConditionNode.newBuilder().setNodeDoubleValue(5.0)))
                .build();
        assertArrayEquals(stage1.toByteArray(), build("signal(1) < 5").toByteArray());
    }

    @Test
    public void singleComparison_equal() {
        ConditionNode stage1 = ConditionNode.newBuilder()
                .setNodeOperator(ConditionNode.NodeOperator.newBuilder()
                        .setOperator(ConditionNode.NodeOperator.Operator.COMPARE_EQUAL)
                        .setLeftChild(ConditionNode.newBuilder().setNodeSignalId(2))
                        .setRightChild(ConditionNode.newBuilder().setNodeDoubleValue(1.0)))
                .build();
        assertArrayEquals(stage1.toByteArray(), build("signal(2) == 1").toByteArray());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 2. Balanced AND tree shape
    //    4 operands: AND(AND(a,b), AND(c,d))
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void andTree_twoOperands_simpleShape() {
        // a AND b → AND(a, b)
        ConditionNode built = build("signal(1) > 0 AND signal(2) > 0");
        assertTrue("root must be LOGICAL_AND",
                built.getNodeOperator().getOperator() ==
                        ConditionNode.NodeOperator.Operator.LOGICAL_AND);
        // left = comparison on signal(1)
        assertEquals(ConditionNode.NodeOperator.Operator.COMPARE_BIGGER,
                built.getNodeOperator().getLeftChild().getNodeOperator().getOperator());
        assertEquals(1,
                built.getNodeOperator().getLeftChild().getNodeOperator()
                        .getLeftChild().getNodeSignalId());
    }

    @Test
    public void andTree_fourOperands_balanced() {
        // a AND b AND c AND d → AND(AND(a,b), AND(c,d))  [ceil(4/2)=2]
        ConditionNode built = build(
                "signal(1) > 0 AND signal(2) > 0 AND signal(3) > 0 AND signal(38) > 0");

        // root: AND
        assertEquals(ConditionNode.NodeOperator.Operator.LOGICAL_AND,
                built.getNodeOperator().getOperator());
        // left: AND(a,b)
        ConditionNode left = built.getNodeOperator().getLeftChild();
        assertEquals(ConditionNode.NodeOperator.Operator.LOGICAL_AND,
                left.getNodeOperator().getOperator());
        // left.left = comparison on signal(1)
        assertEquals(1, left.getNodeOperator().getLeftChild()
                .getNodeOperator().getLeftChild().getNodeSignalId());
        // left.right = comparison on signal(2)
        assertEquals(2, left.getNodeOperator().getRightChild()
                .getNodeOperator().getLeftChild().getNodeSignalId());
        // right: AND(c,d)
        ConditionNode right = built.getNodeOperator().getRightChild();
        assertEquals(ConditionNode.NodeOperator.Operator.LOGICAL_AND,
                right.getNodeOperator().getOperator());
        assertEquals(3, right.getNodeOperator().getLeftChild()
                .getNodeOperator().getLeftChild().getNodeSignalId());
        assertEquals(38, right.getNodeOperator().getRightChild()
                .getNodeOperator().getLeftChild().getNodeSignalId());
    }

    @Test
    public void andTree_threeOperands_leftLeaning() {
        // a AND b AND c → AND(AND(a,b), c)  [ceil(3/2)=2]
        ConditionNode built = build(
                "signal(1) > 0 AND signal(2) > 0 AND signal(3) > 0");
        assertEquals(ConditionNode.NodeOperator.Operator.LOGICAL_AND,
                built.getNodeOperator().getOperator());
        // left child must also be AND (the two-element sub-tree)
        assertEquals(ConditionNode.NodeOperator.Operator.LOGICAL_AND,
                built.getNodeOperator().getLeftChild().getNodeOperator().getOperator());
        // right child must be a CMP on signal(3)
        assertEquals(ConditionNode.NodeOperator.Operator.COMPARE_BIGGER,
                built.getNodeOperator().getRightChild().getNodeOperator().getOperator());
        assertEquals(3, built.getNodeOperator().getRightChild()
                .getNodeOperator().getLeftChild().getNodeSignalId());
    }

    @Test
    public void orTree_threeOperands_balanced() {
        ConditionNode built = build(
                "signal(1) > 0 OR signal(2) > 0 OR signal(3) > 0");
        assertEquals(ConditionNode.NodeOperator.Operator.LOGICAL_OR,
                built.getNodeOperator().getOperator());
        assertEquals(ConditionNode.NodeOperator.Operator.LOGICAL_OR,
                built.getNodeOperator().getLeftChild().getNodeOperator().getOperator());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 3. NOT
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void notNode_wrapsChild() {
        ConditionNode built = build("NOT signal(1) > 0");
        assertEquals(ConditionNode.NodeOperator.Operator.LOGICAL_NOT,
                built.getNodeOperator().getOperator());
        // left child = comparison
        assertEquals(ConditionNode.NodeOperator.Operator.COMPARE_BIGGER,
                built.getNodeOperator().getLeftChild().getNodeOperator().getOperator());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 4. Arithmetic (left-associative written shape)
    //    a + b - c → MINUS(PLUS(a,b), c)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void arithmetic_leftAssociative() {
        // signal(1) + signal(2) - signal(3) > 0
        // → CMP(MINUS(PLUS(signal(1), signal(2)), signal(3)), 0)
        ConditionNode built = build("signal(1) + signal(2) - signal(3) > 0");
        // root: CMP
        ConditionNode.NodeOperator root = built.getNodeOperator();
        assertEquals(ConditionNode.NodeOperator.Operator.COMPARE_BIGGER, root.getOperator());
        // left: MINUS
        ConditionNode.NodeOperator minus = root.getLeftChild().getNodeOperator();
        assertEquals(ConditionNode.NodeOperator.Operator.ARITHMETIC_MINUS, minus.getOperator());
        // minus.left: PLUS
        assertEquals(ConditionNode.NodeOperator.Operator.ARITHMETIC_PLUS,
                minus.getLeftChild().getNodeOperator().getOperator());
        // right of CMP: const 0
        assertEquals(0.0, root.getRightChild().getNodeDoubleValue(), 1e-12);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 5. Window function
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void windowFunction_lastWindowAvg() {
        ConditionNode built = build("last_window_avg(signal(66), 5000) > 20");
        ConditionNode.NodeOperator root = built.getNodeOperator();
        assertEquals(ConditionNode.NodeOperator.Operator.COMPARE_BIGGER, root.getOperator());
        // left child = window function node
        ConditionNode winNode = root.getLeftChild();
        assertTrue("must be a NodeFunction", winNode.hasNodeFunction());
        ConditionNode.NodeFunction.WindowFunction wf =
                winNode.getNodeFunction().getWindowFunction();
        assertEquals(66, wf.getSignalId());
        assertEquals(ConditionNode.NodeFunction.WindowFunction.WindowType.LAST_WINDOW_AVG,
                wf.getWindowType());
        // right child = const 20
        assertEquals(20.0, root.getRightChild().getNodeDoubleValue(), 1e-12);
    }

    @Test
    public void windowFunction_prevLastWindowMin() {
        ConditionNode built = build("prev_last_window_min(signal(66), 1000) > 5");
        ConditionNode wn = built.getNodeOperator().getLeftChild();
        assertEquals(ConditionNode.NodeFunction.WindowFunction.WindowType.PREV_LAST_WINDOW_MIN,
                wn.getNodeFunction().getWindowFunction().getWindowType());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 6. Math functions as CustomFunction
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void mathFunction_abs_singleArg() {
        // abs(signal(38)) > 6 → CMP(CustomFunction{abs,[signal(38)]}, 6)
        ConditionNode built = build("abs(signal(38)) > 6");
        ConditionNode.NodeOperator root = built.getNodeOperator();
        assertEquals(ConditionNode.NodeOperator.Operator.COMPARE_BIGGER, root.getOperator());
        // left child = custom function
        ConditionNode cfNode = root.getLeftChild();
        assertTrue("must be NodeFunction", cfNode.hasNodeFunction());
        ConditionNode.NodeFunction.CustomFunction cf =
                cfNode.getNodeFunction().getCustomFunction();
        assertEquals("abs", cf.getFunctionName());
        assertEquals(1, cf.getParamsCount());
        assertEquals(38, cf.getParams(0).getNodeSignalId());
    }

    @Test
    public void mathFunction_pow_twoArgs() {
        ConditionNode built = build("pow(signal(38), signal(1)) > 0");
        ConditionNode.NodeFunction.CustomFunction cf =
                built.getNodeOperator().getLeftChild().getNodeFunction().getCustomFunction();
        assertEquals("pow", cf.getFunctionName());
        assertEquals(2, cf.getParamsCount());
        assertEquals(38, cf.getParams(0).getNodeSignalId());
        assertEquals(1,  cf.getParams(1).getNodeSignalId());
    }

    @Test
    public void mathFunction_max_variadicTwoArgs() {
        ConditionNode built = build("max(signal(38), signal(40)) > 0");
        ConditionNode.NodeFunction.CustomFunction cf =
                built.getNodeOperator().getLeftChild().getNodeFunction().getCustomFunction();
        assertEquals("max", cf.getFunctionName());
        assertEquals(2, cf.getParamsCount());
    }

    @Test
    public void mathFunction_max_variadicThreeArgs() {
        ConditionNode built = build("max(signal(1), signal(2), signal(3)) > 0");
        ConditionNode.NodeFunction.CustomFunction cf =
                built.getNodeOperator().getLeftChild().getNodeFunction().getCustomFunction();
        assertEquals("max", cf.getFunctionName());
        assertEquals(3, cf.getParamsCount());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 7. MULTI_RISING_EDGE_TRIGGER — names as node_string_value, conditions in order
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void mret_twoTriggers_namesAndConditionsInOrder() {
        // multi_rising_edge_trigger('AEB', signal(2) == 1, 'HARSH_BRAKE', signal(40) > 0.5)
        ConditionNode built = build(
                "multi_rising_edge_trigger('AEB', signal(2) == 1, 'HARSH_BRAKE', signal(40) > 0.5)");

        // root is a function node
        assertTrue("must be NodeFunction", built.hasNodeFunction());
        ConditionNode.NodeFunction.CustomFunction cf =
                built.getNodeFunction().getCustomFunction();
        assertEquals("MULTI_RISING_EDGE_TRIGGER", cf.getFunctionName());
        // 4 params: name1, cond1, name2, cond2
        assertEquals(4, cf.getParamsCount());
        // name1 is node_string_value = 'AEB'
        assertEquals("AEB", cf.getParams(0).getNodeStringValue());
        // cond1 = CMP(signal(2), 1) COMPARE_EQUAL
        assertEquals(ConditionNode.NodeOperator.Operator.COMPARE_EQUAL,
                cf.getParams(1).getNodeOperator().getOperator());
        assertEquals(2, cf.getParams(1).getNodeOperator().getLeftChild().getNodeSignalId());
        // name2 = 'HARSH_BRAKE'
        assertEquals("HARSH_BRAKE", cf.getParams(2).getNodeStringValue());
        // cond2 = CMP(signal(40), 0.5) COMPARE_BIGGER
        assertEquals(ConditionNode.NodeOperator.Operator.COMPARE_BIGGER,
                cf.getParams(3).getNodeOperator().getOperator());
        assertEquals(40, cf.getParams(3).getNodeOperator().getLeftChild().getNodeSignalId());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 7b. custom_function('python', ...) — prefix and module as node_string_value, then args
    //     (spec 2026-12-23-fwe-python-custom-functions D3)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void python_prefixModuleStringsThenArgs() {
        ConditionNode built = build("custom_function('python', 'scripts/a/', 'm', signal(40) > 0.3)");

        assertTrue("must be NodeFunction", built.hasNodeFunction());
        ConditionNode.NodeFunction.CustomFunction cf =
                built.getNodeFunction().getCustomFunction();
        assertEquals("python", cf.getFunctionName());
        assertEquals(3, cf.getParamsCount());
        assertEquals("scripts/a/", cf.getParams(0).getNodeStringValue());
        assertEquals("m", cf.getParams(1).getNodeStringValue());
        ConditionNode.NodeOperator op = cf.getParams(2).getNodeOperator();
        assertEquals(ConditionNode.NodeOperator.Operator.COMPARE_BIGGER, op.getOperator());
        assertEquals(40, op.getLeftChild().getNodeSignalId());
        assertEquals(0.3, op.getRightChild().getNodeDoubleValue(), 1e-12);
    }

    @Test
    public void mret_threeTriggers_paramCount() {
        ConditionNode built = build(
                "multi_rising_edge_trigger('A', signal(1) > 0, 'B', signal(2) > 0, 'C', signal(3) > 0)");
        ConditionNode.NodeFunction.CustomFunction cf =
                built.getNodeFunction().getCustomFunction();
        assertEquals("MULTI_RISING_EDGE_TRIGGER", cf.getFunctionName());
        assertEquals(6, cf.getParamsCount()); // 3 × (name + cond)
        assertEquals("A", cf.getParams(0).getNodeStringValue());
        assertEquals("B", cf.getParams(2).getNodeStringValue());
        assertEquals("C", cf.getParams(4).getNodeStringValue());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 8. Test-only F4 evaluator: balanced and left-leaning AND/OR trees give
    //    the same result for every true/false/undefined assignment of ≤ 6 operands.
    //
    //    Implements F4: undefined propagates through every operator; no short-circuit.
    // ─────────────────────────────────────────────────────────────────────────

    /**
     * F4-compliant evaluator for ConditionNode trees.
     * Returns TRUE, FALSE, or UNDEF (represented as null).
     * Undefined propagates through every logical operator; no short-circuit.
     */
    private static Boolean evalF4(ConditionNode n, Boolean[] leafValues, int[] index) {
        if (n.hasNodeFunction()) {
            // window/custom function: treat as "leaf" with the next value from the array
            if (index[0] < leafValues.length) return leafValues[index[0]++];
            return null; // undefined
        }
        if (!n.hasNodeOperator()) {
            // leaf (signal, const, etc.): pull from array
            if (index[0] < leafValues.length) return leafValues[index[0]++];
            return null;
        }
        ConditionNode.NodeOperator op = n.getNodeOperator();
        switch (op.getOperator()) {
            case LOGICAL_AND: {
                Boolean l = evalF4(op.getLeftChild(),  leafValues, index);
                Boolean r = evalF4(op.getRightChild(), leafValues, index);
                if (l == null || r == null) return null; // undefined propagates
                return l && r;
            }
            case LOGICAL_OR: {
                Boolean l = evalF4(op.getLeftChild(),  leafValues, index);
                Boolean r = evalF4(op.getRightChild(), leafValues, index);
                if (l == null || r == null) return null;
                return l || r;
            }
            case LOGICAL_NOT: {
                Boolean l = evalF4(op.getLeftChild(), leafValues, index);
                if (l == null) return null;
                return !l;
            }
            default:
                // Comparison/arithmetic leaf: use next value
                if (index[0] < leafValues.length) return leafValues[index[0]++];
                return null;
        }
    }

    /** Count leaf nodes in a ConditionNode tree (signals + comparisons). */
    private static int leafCount(ConditionNode n) {
        if (!n.hasNodeOperator()) return 1;
        if (n.hasNodeFunction()) return 1;
        ConditionNode.NodeOperator op = n.getNodeOperator();
        switch (op.getOperator()) {
            case LOGICAL_AND:
            case LOGICAL_OR:
                return leafCount(op.getLeftChild()) + leafCount(op.getRightChild());
            case LOGICAL_NOT:
                return leafCount(op.getLeftChild());
            default:
                return 1; // comparison as a leaf
        }
    }

    /** Build a left-leaning chain: OP(OP(...OP(a1, a2)..., an-1), an). */
    private static ConditionNode leftChain(
            ConditionNode.NodeOperator.Operator op, List<ConditionNode> nodes) {
        ConditionNode acc = nodes.get(0);
        for (int i = 1; i < nodes.size(); i++) {
            acc = ConditionNode.newBuilder()
                    .setNodeOperator(ConditionNode.NodeOperator.newBuilder()
                            .setOperator(op)
                            .setLeftChild(acc)
                            .setRightChild(nodes.get(i)))
                    .build();
        }
        return acc;
    }

    /** Build a balanced tree using the same split as ConditionTreeBuilder. */
    private static ConditionNode balancedTree(
            ConditionNode.NodeOperator.Operator op, List<ConditionNode> nodes) {
        int n = nodes.size();
        if (n == 1) return nodes.get(0);
        int half = (n + 1) / 2;
        return ConditionNode.newBuilder()
                .setNodeOperator(ConditionNode.NodeOperator.newBuilder()
                        .setOperator(op)
                        .setLeftChild(balancedTree(op, nodes.subList(0, half)))
                        .setRightChild(balancedTree(op, nodes.subList(half, n))))
                .build();
    }

    @Test
    public void evaluator_balancedVsLeftLeaning_agree_allAssignments_upTo6Operands() {
        // Three-value domain: TRUE, FALSE, UNDEF(null)
        Boolean[] domain = {Boolean.TRUE, Boolean.FALSE, null};

        for (ConditionNode.NodeOperator.Operator logicOp :
                new ConditionNode.NodeOperator.Operator[]{
                        ConditionNode.NodeOperator.Operator.LOGICAL_AND,
                        ConditionNode.NodeOperator.Operator.LOGICAL_OR}) {

            for (int n = 2; n <= 6; n++) {
                // Build n identical "leaf" comparison nodes (each counts as one leaf in eval)
                // We use "constant" nodes so the evaluator sees n distinct leaves.
                List<ConditionNode> leaves = new ArrayList<>();
                for (int i = 0; i < n; i++) {
                    // Use a comparison as a "leaf boolean" in the logical tree
                    leaves.add(ConditionNode.newBuilder()
                            .setNodeOperator(ConditionNode.NodeOperator.newBuilder()
                                    .setOperator(ConditionNode.NodeOperator.Operator.COMPARE_BIGGER)
                                    .setLeftChild(ConditionNode.newBuilder().setNodeSignalId(i + 1))
                                    .setRightChild(ConditionNode.newBuilder().setNodeDoubleValue(0)))
                            .build());
                }

                ConditionNode balanced  = balancedTree(logicOp, leaves);
                ConditionNode leftLean  = leftChain(logicOp, leaves);

                // Enumerate all 3^n assignments
                int total = (int) Math.pow(3, n);
                for (int mask = 0; mask < total; mask++) {
                    Boolean[] vals = new Boolean[n];
                    int tmp = mask;
                    for (int i = 0; i < n; i++) {
                        int r = tmp % 3;
                        vals[i] = (r == 0) ? Boolean.TRUE : (r == 1) ? Boolean.FALSE : null;
                        tmp /= 3;
                    }
                    Boolean bResult = evalF4(balanced, vals.clone(),  new int[]{0});
                    Boolean lResult = evalF4(leftLean, vals.clone(),  new int[]{0});
                    assertEquals(
                            "op=" + logicOp + " n=" + n + " mask=" + mask +
                            " vals=" + Arrays.toString(vals),
                            bResult, lResult);
                }
            }
        }
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 9. Error on null / error AST
    // ─────────────────────────────────────────────────────────────────────────

    @Test(expected = IllegalArgumentException.class)
    public void build_errorAst_throws() {
        ConditionAst err = ConditionParser.parse("", Collections.emptySet(), Collections.emptySet());
        assertTrue(err.isError());
        ConditionTreeBuilder.build(err); // must throw
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 10. Condition-only signals in CampaignSyncProcessor integration
    //     (exercised via planForCar in CampaignSyncProcessorBuildTest;
    //      this test checks ConditionTreeBuilder builds correctly for a
    //      compound expression whose signal is not in signalsToCollect)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void compoundExpr_signalNotInCollect_buildsCorrectly() {
        // signal(2) is condition-only; signal(1) is collected.
        // "signal(1) > 0 AND signal(2) < 1" parses and builds with no error.
        ConditionAst ast = ConditionParser.parse(
                "signal(1) > 0 AND signal(2) < 1",
                Collections.unmodifiableSet(new HashSet<>(Arrays.asList(1, 2))),
                Collections.emptySet());
        assertFalse("should parse OK", ast.isError());
        ConditionNode root = ConditionTreeBuilder.build(ast);
        assertEquals(ConditionNode.NodeOperator.Operator.LOGICAL_AND,
                root.getNodeOperator().getOperator());
        // Both signals appear in the AST
        assertTrue(ast.signalIds().contains(1));
        assertTrue(ast.signalIds().contains(2));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 11. Built depth equals validator depth for every accepted vector (Critical 4)
    //     Catches mutant J4: half = (n <= 4) ? (n + 1) / 2 : n - 1
    //     Catches mutant J7: gate ignores mret (exercised via feature-mret-refused
    //                        and upload-condition-mret-function-gate vectors; this
    //                        test covers the depth side)
    // ─────────────────────────────────────────────────────────────────────────

    /**
     * FWE depth of a built ConditionNode: operator children and custom-function
     * params count as one level down; window functions are leaves (depth 1).
     * Mirrors CollectionSchemeIngestion.cpp:563-600 (serializeNode remainingDepth,
     * MAX_EQUATION_DEPTH 10).
     */
    private static int fweDepth(ConditionNode n) {
        if (n.hasNodeFunction()) {
            ConditionNode.NodeFunction fn = n.getNodeFunction();
            if (fn.hasWindowFunction()) {
                return 1; // window function is a leaf in FWE's depth count
            }
            // CustomFunction: 1 + max depth of params
            int maxParamDepth = 0;
            for (int i = 0; i < fn.getCustomFunction().getParamsCount(); i++) {
                int d = fweDepth(fn.getCustomFunction().getParams(i));
                if (d > maxParamDepth) maxParamDepth = d;
            }
            return 1 + maxParamDepth;
        }
        if (!n.hasNodeOperator()) {
            return 1; // leaf: signal, const, string
        }
        ConditionNode.NodeOperator op = n.getNodeOperator();
        switch (op.getOperator()) {
            case LOGICAL_NOT:
                return 1 + fweDepth(op.getLeftChild());
            default:
                // binary: left and right children
                return 1 + Math.max(fweDepth(op.getLeftChild()), fweDepth(op.getRightChild()));
        }
    }

    @Test
    public void builtDepth_matchesValidatorAndVectorForEveryAcceptedVector() throws Exception {
        List<String> failures = new ArrayList<>();

        for (JsonNode c : VECTOR_CONDITIONS) {
            if (!c.get("ok").booleanValue() || !c.has("tree")) continue;
            String expr         = c.get("expr").asText();
            int    vectorDepth  = c.get("depth").intValue();

            ConditionAst ast = ConditionParser.parse(expr, VECTOR_MANIFEST_IDS, VECTOR_STRING_IDS);
            if (ast.isError()) {
                failures.add("'" + expr + "': parse error " + ast.errorCode());
                continue;
            }

            ConditionNode built = ConditionTreeBuilder.build(ast);

            // 1. FWE depth of the built ConditionNode must equal builtDepth()
            int fwe = fweDepth(built);
            if (fwe != ast.builtDepth()) {
                failures.add("'" + expr + "': fweDepth(built)=" + fwe
                        + " != builtDepth()=" + ast.builtDepth());
            }

            // 2. builtDepth() must equal the vector's depth
            if (ast.builtDepth() != vectorDepth) {
                failures.add("'" + expr + "': builtDepth()=" + ast.builtDepth()
                        + " != vectorDepth=" + vectorDepth);
            }
        }

        assertTrue("Built-depth failures (" + failures.size() + "):\n"
                + String.join("\n", failures), failures.isEmpty());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 12. F4 evaluator on builder output vs parse tree (Critical 3, second part)
    //     For every accepted AND/OR vector, evaluate the ACTUAL built ConditionNode
    //     with signal-ID assignments and compare to the PARSE TREE evaluated directly.
    //
    //     Catches mutant JX1: builder drops last operand of AND/OR with 5+ operands.
    //     If dropped: leaf-order assertion fails (parseSigIds has n elements, built has n-1).
    // ─────────────────────────────────────────────────────────────────────────

    /** Collect signal IDs in order from the parse-tree JSON (depth-first, pre-order). */
    private static void collectParseSignalIds(JsonNode n, List<Integer> out) {
        if (!n.isObject()) return;
        if (n.has("and") || n.has("or")) {
            String key = n.has("and") ? "and" : "or";
            for (JsonNode child : n.get(key)) collectParseSignalIds(child, out);
        } else if (n.has("not")) {
            collectParseSignalIds(n.get("not"), out);
        } else if (n.has("cmp")) {
            JsonNode left = n.get("left");
            if (left != null && left.isObject() && left.has("signal")) {
                out.add(left.get("signal").intValue());
            }
        } else if (n.has("mret")) {
            for (JsonNode pair : n.get("mret")) {
                if (pair.isArray() && pair.size() == 2)
                    collectParseSignalIds(pair.get(1), out);
            }
        }
    }

    /**
     * Collect signal IDs in order from the built ConditionNode (depth-first,
     * comparison leaves' left-child signal IDs).
     */
    private static void collectBuiltSignalIds(ConditionNode n, List<Integer> out) {
        if (n.hasNodeFunction()) return;
        if (!n.hasNodeOperator()) {
            if (n.getNodeSignalId() > 0) out.add(n.getNodeSignalId());
            return;
        }
        ConditionNode.NodeOperator op = n.getNodeOperator();
        switch (op.getOperator()) {
            case LOGICAL_AND: case LOGICAL_OR:
                collectBuiltSignalIds(op.getLeftChild(), out);
                collectBuiltSignalIds(op.getRightChild(), out);
                break;
            case LOGICAL_NOT:
                collectBuiltSignalIds(op.getLeftChild(), out);
                break;
            default:
                // Comparison: collect signal from left child (if direct signal node)
                collectBuiltSignalIds(op.getLeftChild(), out);
                break;
        }
    }

    /**
     * F4 evaluator on the parse-tree JSON using a signal-ID assignment map.
     * Undefined propagates strictly (null input → null output), no short-circuit.
     */
    private static Boolean evalParseTree(JsonNode n, Map<Integer, Boolean> sigs) {
        if (!n.isObject()) return null;
        if (n.has("and")) {
            Boolean result = Boolean.TRUE;
            for (JsonNode child : n.get("and")) {
                Boolean cv = evalParseTree(child, sigs);
                if (cv == null) return null;
                result = result && cv;
            }
            return result;
        }
        if (n.has("or")) {
            Boolean result = Boolean.FALSE;
            for (JsonNode child : n.get("or")) {
                Boolean cv = evalParseTree(child, sigs);
                if (cv == null) return null;
                result = result || cv;
            }
            return result;
        }
        if (n.has("not")) {
            Boolean cv = evalParseTree(n.get("not"), sigs);
            return cv != null ? !cv : null;
        }
        if (n.has("cmp")) {
            JsonNode left = n.get("left");
            if (left != null && left.isObject() && left.has("signal")) {
                return sigs.get(left.get("signal").intValue());
            }
            return null; // complex left side (arithmetic, function): undefined
        }
        return null;
    }

    /**
     * F4 evaluator on the built ConditionNode using a signal-ID assignment map.
     * Comparison nodes: use the signal ID of their left child (if direct signal).
     * Undefined propagates strictly.
     */
    private static Boolean evalBuiltBySigId(ConditionNode n, Map<Integer, Boolean> sigs) {
        if (n.hasNodeFunction()) return null;
        if (!n.hasNodeOperator()) {
            if (n.getNodeSignalId() > 0) return sigs.get(n.getNodeSignalId());
            return null;
        }
        ConditionNode.NodeOperator op = n.getNodeOperator();
        switch (op.getOperator()) {
            case LOGICAL_AND: {
                Boolean l = evalBuiltBySigId(op.getLeftChild(), sigs);
                Boolean r = evalBuiltBySigId(op.getRightChild(), sigs);
                if (l == null || r == null) return null;
                return l && r;
            }
            case LOGICAL_OR: {
                Boolean l = evalBuiltBySigId(op.getLeftChild(), sigs);
                Boolean r = evalBuiltBySigId(op.getRightChild(), sigs);
                if (l == null || r == null) return null;
                return l || r;
            }
            case LOGICAL_NOT: {
                Boolean l = evalBuiltBySigId(op.getLeftChild(), sigs);
                if (l == null) return null;
                return !l;
            }
            default:
                // Comparison leaf: look up signal ID of left child
                ConditionNode lc = op.getLeftChild();
                if (!lc.hasNodeOperator() && !lc.hasNodeFunction() && lc.getNodeSignalId() > 0)
                    return sigs.get(lc.getNodeSignalId());
                return null;
        }
    }

    @Test
    public void f4Evaluator_onBuiltNode_agreesWithParseTree_forAllVectorConditions()
            throws Exception {
        List<String> failures = new ArrayList<>();
        final ObjectMapper MAPPER2 = new ObjectMapper();

        for (JsonNode c : VECTOR_CONDITIONS) {
            if (!c.get("ok").booleanValue() || !c.has("tree")) continue;
            String expr = c.get("expr").asText();

            ConditionAst ast = ConditionParser.parse(expr, VECTOR_MANIFEST_IDS, VECTOR_STRING_IDS);
            if (ast.isError()) continue;

            ConditionNode built = ConditionTreeBuilder.build(ast);

            // Only test logical AND/OR at the root
            if (!built.hasNodeOperator()) continue;
            ConditionNode.NodeOperator.Operator rootOp = built.getNodeOperator().getOperator();
            if (rootOp != ConditionNode.NodeOperator.Operator.LOGICAL_AND
                    && rootOp != ConditionNode.NodeOperator.Operator.LOGICAL_OR) continue;

            // Extract signal IDs in order from parse tree and built tree
            JsonNode parseTree = MAPPER2.readTree(ast.toTreeJson());
            List<Integer> parseSigIds = new ArrayList<>();
            collectParseSignalIds(parseTree, parseSigIds);
            if (parseSigIds.isEmpty()) continue;

            List<Integer> builtSigIds = new ArrayList<>();
            collectBuiltSignalIds(built, builtSigIds);

            // Assert leaves in order match parse tree's operands
            if (!parseSigIds.equals(builtSigIds)) {
                failures.add(expr + ": leaf order mismatch parse=" + parseSigIds
                        + " built=" + builtSigIds);
                continue;
            }

            // Enumerate assignments (cap at 2^min(n,12) ≤ 4096)
            int n = parseSigIds.size();
            int cap = Math.min(1 << Math.min(n, 12), 4096);
            for (int mask = 0; mask < cap; mask++) {
                Map<Integer, Boolean> sigs = new HashMap<>();
                for (int i = 0; i < n; i++) {
                    sigs.put(parseSigIds.get(i), ((mask >> (i % 12)) & 1) == 0);
                }
                Boolean builtResult  = evalBuiltBySigId(built, sigs);
                Boolean parseResult  = evalParseTree(parseTree, sigs);
                if (!Objects.equals(builtResult, parseResult)) {
                    failures.add(expr + " mask=" + mask
                            + ": built=" + builtResult + " parse=" + parseResult);
                    break;
                }
            }
        }

        assertTrue("F4-evaluator-on-built-node failures (" + failures.size() + "):\n"
                + String.join("\n", failures), failures.isEmpty());
    }

    // ─────────────────────────────────────────────────────────────────────────
    // MUTANT DOCUMENTATION — applied, ran, confirmed failure, reverted
    //
    //  J4 (left-leaning build above 4 operands):
    //     Mutant: In ConditionTreeBuilder.buildLogical, changed split to
    //       half = (n <= 4) ? (n + 1) / 2 : n - 1
    //     Test that caught it: builtDepth_matchesValidatorAndVectorForEveryAcceptedVector
    //     Caught on: the 10-term AND vector (balanced depth=5, mutant built depth>10)
    //     Result: fweDepth(built) != builtDepth() assertion failed ✓
    //
    //  JX1 (builder drops last operand of AND/OR with 5+ operands):
    //     Mutant: In ConditionTreeBuilder.buildLogical, changed split to
    //       subList(half, n >= 5 ? n - 1 : n)
    //     Test that caught it: f4Evaluator_onBuiltNode_agreesWithParseTree_forAllVectorConditions
    //     Caught on: 10-term AND vector; leaf-order mismatch: parse=[1,..,10] built=[1,..,9] ✓
    //
    //  JX3 (Java 2^32 size guard removed):
    //     See CampaignSchemeValidatorTest.testPartitionSizeAboveUint32RefusedWhenCapAllows
    //
    //  J7 (gate ignores mret — treeHasCustomFunctions drops mret check):
    //     The gate is tested via CampaignSchemeValidatorTest.testContentCases2a
    //     vectors "feature-mret-refused-when-custom-function-off" and
    //     "upload-condition-mret-function-gate"; both expect FEATURE_CUSTOM_FUNCTION.
    //     With the mutant (treeHasCustomFunctions returns false for mret), those
    //     vectors produce OK instead of FEATURE_CUSTOM_FUNCTION → test fails ✓
    // ─────────────────────────────────────────────────────────────────────────

    //  Original M1-M3 mutant documentation:
    //  M1 (skip condition-only entries): In CampaignSyncProcessor.buildSchemeForPlan,
    //     removed the loop that adds condition-only signals. Test that caught it:
    //     CampaignSyncProcessorBuildTest.conditionOnly_signalAddedToScheme
    //     Result: assertion "condition-only signal must be in SignalInformation" failed ✓
    //  M2 (swap trigger name and condition in MRET): swapped pair.get(0) and pair.get(1).
    //     Test that caught it: mret_twoTriggers_namesAndConditionsInOrder ✓
    //  M3 (always go left): changed split to 1. Caught: andTree_fourOperands_balanced ✓
}
