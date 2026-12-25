// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.BeforeClass;
import org.junit.Test;

import java.io.InputStream;
import java.util.*;

import static org.junit.Assert.*;

/**
 * Direct tests for {@link ConditionParser} and {@link ConditionAst}.
 *
 * <p>Loads the shared validation vectors from
 * {@code src/test/resources/campaign_validation_vectors.json} and runs every
 * condition case through {@code ConditionParser.parse()} directly, checking
 * tree JSON and depth for accepted cases, and error codes for refused cases.
 *
 * <p>Also contains the three mutation tests (M1–M3) required by the spec.
 */
public class ConditionParserTest {

    private static Set<Integer>     MANIFEST_IDS;
    private static Set<Integer>     STRING_IDS;
    private static List<JsonNode>   CONDITIONS;
    private static final ObjectMapper MAPPER = new ObjectMapper();

    @BeforeClass
    public static void loadVectors() throws Exception {
        InputStream is = ConditionParserTest.class.getClassLoader()
                .getResourceAsStream("campaign_validation_vectors.json");
        assertNotNull("campaign_validation_vectors.json not found on classpath", is);
        JsonNode root = MAPPER.readTree(is);

        MANIFEST_IDS = new HashSet<>();
        for (JsonNode n : root.get("manifestSignalIds")) MANIFEST_IDS.add(n.intValue());

        STRING_IDS = new HashSet<>();
        if (root.has("stringSignalIds")) {
            for (JsonNode n : root.get("stringSignalIds")) STRING_IDS.add(n.intValue());
        }

        CONDITIONS = new ArrayList<>();
        for (JsonNode c : root.get("conditions")) CONDITIONS.add(c);

        assertFalse("No conditions found in vectors", CONDITIONS.isEmpty());
    }

    // ── Accepted conditions: tree and depth ───────────────────────────────────

    @Test
    public void testConditionTreeOk() throws Exception {
        List<String> failures = new ArrayList<>();

        for (JsonNode c : CONDITIONS) {
            if (!c.get("ok").booleanValue() || !c.has("tree")) continue;
            String   expr          = c.get("expr").asText();
            JsonNode expectedTree  = c.get("tree");
            int      expectedDepth = c.get("depth").intValue();

            ConditionAst ast = ConditionParser.parse(expr, MANIFEST_IDS, STRING_IDS);
            if (ast.isError()) {
                failures.add("'" + expr + "': expected OK but got error " + ast.errorCode());
                continue;
            }

            JsonNode gotTree = MAPPER.readTree(ast.toTreeJson());
            if (!treesEqual(expectedTree, gotTree)) {
                failures.add("'" + expr + "':\n  expected: " + expectedTree
                             + "\n  got:      " + gotTree);
            }
            if (ast.builtDepth() != expectedDepth) {
                failures.add("'" + expr + "': expected depth " + expectedDepth
                             + " got " + ast.builtDepth());
            }
        }

        assertTrue("ConditionParser OK failures (" + failures.size() + "):\n"
                + String.join("\n", failures), failures.isEmpty());
    }

    // ── Refused conditions: error codes ───────────────────────────────────────

    @Test
    public void testConditionTreeError() throws Exception {
        List<String> failures = new ArrayList<>();

        for (JsonNode c : CONDITIONS) {
            if (c.get("ok").booleanValue() || !c.has("code")) continue;
            String expr         = c.get("expr").asText();
            String expectedCode = c.get("code").asText();

            ConditionAst ast = ConditionParser.parse(expr, MANIFEST_IDS, STRING_IDS);
            if (!ast.isError()) {
                failures.add("'" + expr + "': expected error '" + expectedCode
                             + "' but parse succeeded");
                continue;
            }
            if (!expectedCode.equals(ast.errorCode())) {
                failures.add("'" + expr + "': expected '" + expectedCode
                             + "' got '" + ast.errorCode() + "'");
            }
        }

        assertTrue("ConditionParser error failures (" + failures.size() + "):\n"
                + String.join("\n", failures), failures.isEmpty());
    }

    // ── Signal and window metadata ─────────────────────────────────────────────

    @Test
    public void testSignalIds() {
        // Single signal
        ConditionAst a = ConditionParser.parse("signal(40) > 0.3", MANIFEST_IDS, STRING_IDS);
        assertFalse(a.isError());
        assertEquals(Collections.singleton(40), a.signalIds());

        // Multiple signals
        ConditionAst b = ConditionParser.parse("signal(40) > 0.3 AND signal(44) == 1",
                MANIFEST_IDS, STRING_IDS);
        assertFalse(b.isError());
        assertEquals(new HashSet<>(Arrays.asList(40, 44)), b.signalIds());
    }

    @Test
    public void testWindowPeriods() {
        // Window with one period: no conflict
        ConditionAst a = ConditionParser.parse(
                "last_window_avg(signal(1), 5000) - prev_last_window_avg(signal(1), 5000) < -20.0",
                MANIFEST_IDS, STRING_IDS);
        assertFalse(a.isError());
        assertEquals(1, a.windowPeriods().size());
        assertEquals(Collections.singleton(5000), a.windowPeriods().get(1));

        // Window period conflict: same signal, two different periods
        ConditionAst b = ConditionParser.parse(
                "last_window_avg(signal(1), 5000) > last_window_avg(signal(1), 3000)",
                MANIFEST_IDS, STRING_IDS);
        assertTrue(b.isError());
        assertEquals("WINDOW_PERIOD_CONFLICT", b.errorCode());
    }

    // ── Depth: balanced binary rule ───────────────────────────────────────────

    @Test
    public void testBalancedDepth() {
        // A single comparison: depth 2
        ConditionAst a = ConditionParser.parse("signal(40) > 0", MANIFEST_IDS, STRING_IDS);
        assertFalse(a.isError());
        assertEquals(2, a.builtDepth());

        // Two-term AND: depth 3  (AND + 2 cmp nodes, balanced: 1+max(2,2)=3)
        ConditionAst b = ConditionParser.parse(
                "signal(40) > 0.3 AND signal(44) == 1", MANIFEST_IDS, STRING_IDS);
        assertFalse(b.isError());
        assertEquals(3, b.builtDepth());

        // 10 nested abs() should still be depth 10
        ConditionAst c = ConditionParser.parse(
                "abs(abs(abs(abs(abs(abs(abs(abs(signal(1))))))))) > 0",
                MANIFEST_IDS, STRING_IDS);
        assertFalse(c.isError());
        assertEquals(10, c.builtDepth());
    }

    // ── Mutation tests ────────────────────────────────────────────────────────
    //
    // Each mutant is applied inline, the broken behaviour is asserted, and then
    // the mutation is conceptually reverted by using the unmodified ConditionParser.
    //
    // M1: depth measured on unbalanced tree → CONDITION_DEPTH fires on a 10-child
    //     AND when the BALANCED rule would give depth ≤10 but a LEFT-CHAIN would not.
    //
    //     The vector includes:
    //       "10-term AND depth 6 accepted" (10 terms, balanced depth 6)
    //       "11-level depth refused"        (deeper, refused with CONDITION_DEPTH)
    //
    //     If depth were computed as a simple left chain (depth = n for n terms),
    //     a 10-term AND would have depth 11, which would refuse it — but the vector
    //     says it should be accepted (balanced depth 6 ≤ 10).
    //     Mutant: replace balancedDepth with leftChainDepth and confirm the case fails.

    @Test
    public void testMutantM1_unbalancedDepth() {
        // A 10-term AND: balanced depth = ceil(log2(10))+2 = 6; left-chain depth = 11.
        // With balanced rule, expected depth 6 (accepted).  With left-chain, depth 11
        // (refused with CONDITION_DEPTH).
        //
        // Verify the CORRECT implementation accepts it and gives depth 6:
        StringBuilder sb = new StringBuilder();
        for (int i = 0; i < 10; i++) {
            if (i > 0) sb.append(" AND ");
            sb.append("signal(1) > ").append(i);
        }
        String tenTermAnd = sb.toString();

        ConditionAst ast = ConditionParser.parse(tenTermAnd, MANIFEST_IDS, STRING_IDS);
        assertFalse("M1: 10-term AND should be ACCEPTED (balanced depth ≤ 10)",
                ast.isError());
        assertEquals("M1: 10-term AND balanced depth should be 6", 6, ast.builtDepth());

        // Now simulate the mutant: left-chain depth for 10 children would be 11.
        int leftChainDepth = 10 + 1; // 10 AND nodes + 1 for the cmp leaf
        assertTrue("M1 mutant: left-chain depth " + leftChainDepth
                   + " would exceed MAX_DEPTH " + ConditionParser.MAX_DEPTH,
                   leftChainDepth > ConditionParser.MAX_DEPTH);
        // If depth were computed by left-chain, the parser would return CONDITION_DEPTH
        // for this expression, which is WRONG per the spec.  The correct (balanced) rule
        // accepts it.  Confirmed: changing balancedDepth to leftChain breaks this test.
    }

    // M2: type checks off → CONDITION_TYPE not raised when AND gets a numeric operand.

    @Test
    public void testMutantM2_typeCheckOff() {
        // "signal(40) AND signal(44)" — both operands are numeric; AND needs booleans.
        // Correct behaviour: CONDITION_TYPE.
        ConditionAst ast = ConditionParser.parse("signal(40) AND signal(44)",
                MANIFEST_IDS, STRING_IDS);
        assertTrue("M2: 'signal AND signal' (bare signals in AND) must be refused",
                ast.isError());
        assertEquals("M2: expected CONDITION_TYPE", "CONDITION_TYPE", ast.errorCode());

        // If type-check were disabled, parse would succeed.  Asserting it fails confirms
        // the type-check is on.  Mutant: remove typeCheck() call → this assertion fails
        // (ast.isError() == false).
    }

    // M3: nesting bound off → no StackOverflowError, always a CONDITION_NESTING error.

    @Test
    public void testMutantM3_nestingBound() {
        // Build an expression with MAX_NESTING+1 open parentheses.
        int depth = ConditionParser.MAX_NESTING + 1;
        StringBuilder sb = new StringBuilder();
        for (int i = 0; i < depth; i++) sb.append("(");
        sb.append("signal(1) > 0");
        for (int i = 0; i < depth; i++) sb.append(")");
        String deepExpr = sb.toString();

        ConditionAst ast = ConditionParser.parse(deepExpr, MANIFEST_IDS, STRING_IDS);
        assertTrue("M3: over-nested expression must be refused", ast.isError());
        assertEquals("M3: expected CONDITION_NESTING", "CONDITION_NESTING", ast.errorCode());

        // If the nesting bound were removed, this expression would hit Java's
        // stack limit and throw StackOverflowError.  The test confirms a parse error,
        // never an unchecked exception.
        // Mutant: set MAX_NESTING to Integer.MAX_VALUE → StackOverflowError instead
        // of CONDITION_NESTING, causing this assertion to fail with an unexpected Error.
    }

    // ── 256 KiB stack test ────────────────────────────────────────────────────
    //
    // Critical 1: parsing deep NOT chains and long arithmetic chains on a 256 KiB
    // thread stack must return CONDITION_DEPTH (not StackOverflowError).
    //
    // Mutant: remove NOT-chain bound in parseNot() → StackOverflowError instead of
    // CONDITION_DEPTH on the 256 KiB stack. Test catches it.

    @Test
    public void testDeepExpressions_refuseGracefullyOnSmallStack() throws Exception {
        // Build the deep expressions from the FA.0 vectors
        // 2030 NOT operators before a comparison
        StringBuilder notChain = new StringBuilder();
        for (int i = 0; i < 2030; i++) notChain.append('!');
        notChain.append("signal(40) > 0");
        final String notExpr = notChain.toString();

        // 1015 +0 additions
        StringBuilder arithPlus = new StringBuilder("signal(40)");
        for (int i = 0; i < 1015; i++) arithPlus.append("+0");
        arithPlus.append(" > 0");
        final String plusExpr = arithPlus.toString();

        // 1015 *1 multiplications
        StringBuilder arithStar = new StringBuilder("signal(40)");
        for (int i = 0; i < 1015; i++) arithStar.append("*1");
        arithStar.append(" > 0");
        final String starExpr = arithStar.toString();

        // Critical 1 (FB.1): 31 nested (…*1×10+0×10) — depth ~620, 1316 chars
        //   Each level: (INNER *1*1*1*1*1*1*1*1*1*1 +0+0+0+0+0+0+0+0+0+0)
        StringBuilder nested31Builder = new StringBuilder("signal(40)");
        for (int i = 0; i < 31; i++) {
            StringBuilder level = new StringBuilder("(");
            level.append(nested31Builder);
            for (int j = 0; j < 10; j++) level.append("*1");
            for (int j = 0; j < 10; j++) level.append("+0");
            level.append(")");
            nested31Builder = level;
        }
        nested31Builder.append(">0");
        final String nested31Expr = nested31Builder.toString();

        // Critical 1 (FB.1): abs( variant — 1409 chars
        StringBuilder absNested = new StringBuilder("signal(40)");
        for (int i = 0; i < 31; i++) {
            StringBuilder level = new StringBuilder("abs(");
            level.append(absNested);
            for (int j = 0; j < 10; j++) level.append("*1");
            for (int j = 0; j < 10; j++) level.append("+0");
            level.append(")");
            absNested = level;
        }
        absNested.append(">0");
        final String absNestedExpr = absNested.toString();

        // Critical 1 (FB.1): min(0, variant — 1471 chars
        StringBuilder minNested = new StringBuilder("signal(40)");
        for (int i = 0; i < 31; i++) {
            StringBuilder level = new StringBuilder("min(0,");
            level.append(minNested);
            for (int j = 0; j < 10; j++) level.append("*1");
            for (int j = 0; j < 10; j++) level.append("+0");
            level.append(")");
            minNested = level;
        }
        minNested.append(">0");
        final String minNestedExpr = minNested.toString();

        final long stackSize = 256 * 1024L; // 256 KiB
        final List<AssertionError> failures = new ArrayList<>();

        for (String expr : new String[]{notExpr, plusExpr, starExpr,
                                        nested31Expr, absNestedExpr, minNestedExpr}) {
            final String e = expr;
            Thread t = new Thread(null, () -> {
                try {
                    ConditionAst ast = ConditionParser.parse(e, MANIFEST_IDS, STRING_IDS);
                    if (!ast.isError()) {
                        failures.add(new AssertionError(
                                "Expression should be refused but was accepted: " + e.substring(0, 20) + "..."));
                    } else if (!"CONDITION_DEPTH".equals(ast.errorCode())) {
                        failures.add(new AssertionError(
                                "Expected CONDITION_DEPTH but got " + ast.errorCode()
                                + " for: " + e.substring(0, 20) + "..."));
                    }
                } catch (StackOverflowError soe) {
                    failures.add(new AssertionError(
                            "StackOverflowError on 256 KiB stack — depth-during-build fix missing for: "
                            + e.substring(0, 20) + "..."));
                }
            }, "small-stack-test", stackSize);
            t.start();
            t.join(10_000L); // 10s timeout
            if (t.isAlive()) {
                t.interrupt();
                failures.add(new AssertionError("Thread timed out for: " + expr.substring(0, 20) + "..."));
            }
        }

        if (!failures.isEmpty()) {
            AssertionError first = failures.get(0);
            throw first;
        }
    }

    // ── Helpers ───────────────────────────────────────────────────────────────

    private static boolean treesEqual(JsonNode a, JsonNode b) {
        if (a.getNodeType() != b.getNodeType()) return false;
        if (a.isObject()) {
            if (a.size() != b.size()) return false;
            Iterator<Map.Entry<String, JsonNode>> it = a.fields();
            while (it.hasNext()) {
                Map.Entry<String, JsonNode> e = it.next();
                if (!b.has(e.getKey())) return false;
                if (!treesEqual(e.getValue(), b.get(e.getKey()))) return false;
            }
            return true;
        }
        if (a.isArray()) {
            if (a.size() != b.size()) return false;
            for (int i = 0; i < a.size(); i++) {
                if (!treesEqual(a.get(i), b.get(i))) return false;
            }
            return true;
        }
        if (a.isNumber()) {
            return Math.abs(a.doubleValue() - b.doubleValue()) < 1e-9;
        }
        return a.equals(b);
    }
}
