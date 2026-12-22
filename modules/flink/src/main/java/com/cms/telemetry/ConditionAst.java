// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry;

import com.fasterxml.jackson.databind.ObjectMapper;

import java.util.*;

/**
 * Result of {@link ConditionParser#parse}. Either a successfully-parsed
 * condition tree or an error.
 *
 * <p>Success fields: {@link #toTreeJson()}, {@link #builtDepth()},
 * {@link #signalIds()}, {@link #windowPeriods()}.
 *
 * <p>Error fields: {@link #isError()}, {@link #errorCode()}.
 */
public final class ConditionAst {

    private static final ObjectMapper MAPPER = new ObjectMapper();

    // Null when isError=true
    private final Object tree;
    private final int    depth;
    private final Set<Integer>              sigIds;
    private final Map<Integer, Set<Integer>> winPeriods;
    private final boolean isErr;
    private final String  errCode;
    private final String  errMessage;

    private ConditionAst(Object tree, int depth,
                         Set<Integer> sigIds,
                         Map<Integer, Set<Integer>> winPeriods,
                         boolean isErr, String errCode, String errMessage) {
        this.tree       = tree;
        this.depth      = depth;
        this.sigIds     = sigIds     != null ? Collections.unmodifiableSet(sigIds)     : Collections.emptySet();
        this.winPeriods = winPeriods != null ? Collections.unmodifiableMap(winPeriods) : Collections.emptyMap();
        this.isErr      = isErr;
        this.errCode    = errCode;
        this.errMessage = errMessage;
    }

    // ── Factories ─────────────────────────────────────────────────────────────

    static ConditionAst ok(Object tree, int depth,
                           Set<Integer> sigIds,
                           Map<Integer, Set<Integer>> winPeriods) {
        return new ConditionAst(tree, depth, sigIds, winPeriods, false, null, null);
    }

    static ConditionAst error(String code, String message) {
        return new ConditionAst(null, 0, null, null, true, code, message);
    }

    // ── Success accessors ─────────────────────────────────────────────────────

    /** Returns the raw parse tree (a {@link java.util.Map} hierarchy) for evaluator use. Null when isError. */
    public Object tree() { return tree; }

    /**
     * Returns the parse tree serialised as a JSON string (spec D2 format).
     * Keys are ordered so the string is stable (Jackson honours insertion order
     * of {@link java.util.LinkedHashMap}).
     *
     * @throws RuntimeException if Jackson serialisation fails (should never happen)
     */
    public String toTreeJson() {
        try {
            return MAPPER.writeValueAsString(tree);
        } catch (Exception e) {
            throw new RuntimeException("ConditionAst: tree serialisation failed", e);
        }
    }

    /** Built depth of the condition tree (balanced-binary rule, spec D3). */
    public int builtDepth() { return depth; }

    /** Every signal ID referenced in the expression. */
    public Set<Integer> signalIds() { return sigIds; }

    /**
     * Map from signal ID to the set of window periods (ms) it is used with.
     * A conflict (same signal, multiple periods) is already refused during parse.
     */
    public Map<Integer, Set<Integer>> windowPeriods() { return winPeriods; }

    // ── Error accessors ───────────────────────────────────────────────────────

    /** True when the parse failed. */
    public boolean isError() { return isErr; }

    /** Machine-readable error code, e.g. {@code "CONDITION_SYNTAX"}. Null if not an error. */
    public String errorCode() { return errCode; }

    /** Human-readable error message. Null if not an error. */
    public String errorMessage() { return errMessage; }
}
