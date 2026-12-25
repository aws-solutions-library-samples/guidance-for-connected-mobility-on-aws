// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry;

import java.util.*;

/**
 * Hand-written recursive-descent parser for FWE condition expressions
 * (spec 2026-12-02 §D2, D3, D10).
 *
 * <p>Grammar (loosest-to-tightest):
 * <pre>
 * expr   = or EOF
 * or     = and ( ("OR" | "||") and )*
 * and    = not ( ("AND" | "&&") not )*
 * not    = ("NOT" | "!") not | cmp
 * cmp    = sum (CMP sum)?
 * sum    = term ( ("+" | "-") term )*
 * term   = factor ( ("*" | "/") factor )*
 * factor = NUMBER | signal | window | nfunc | bfunc | custom_func | "(" or ")"
 * </pre>
 *
 * <p>No regex is applied over the whole input; the tokeniser is iterative.
 * Nesting is bounded by {@value #MAX_NESTING} levels, checked before each
 * descent; each node's depth is computed as it is built and refused with
 * {@code CONDITION_DEPTH} once it exceeds {@link #MAX_DEPTH}, so no
 * post-parse pass recurses more than MAX_DEPTH + 1 levels deep and the
 * parser can never overflow the JVM stack.
 */
public final class ConditionParser {

    // ── Constants ─────────────────────────────────────────────────────────────

    static final int MAX_EXPR_LEN     = 2048;
    static final int MAX_NESTING      = 32;
    static final int MAX_DEPTH        = 10;
    static final int SIGNAL_ID_MAX    = Integer.MAX_VALUE;
    static final int WINDOW_MIN_MS    = 100;
    static final int WINDOW_MAX_MS    = 3_600_000;

    // Known function names
    private static final Set<String> MATH_UNARY    = setOf("abs", "ceil", "floor");
    private static final Set<String> MATH_BINARY   = setOf("pow", "log");
    private static final Set<String> MATH_VARIADIC = setOf("min", "max");
    private static final Set<String> MATH_FUNCS;
    static {
        Set<String> s = new HashSet<>(MATH_UNARY);
        s.addAll(MATH_BINARY);
        s.addAll(MATH_VARIADIC);
        MATH_FUNCS = Collections.unmodifiableSet(s);
    }

    private static final Set<String> WINDOW_NAMES = setOf(
            "last_window_min",  "last_window_max",  "last_window_avg",
            "prev_last_window_min", "prev_last_window_max", "prev_last_window_avg");

    private static final String BFUNC_NAME   = "multi_rising_edge_trigger";
    private static final String CUSTOM_FUNC  = "custom_function";

    /** custom_function('alias', …) → real function name. */
    private static final Map<String, String> CUSTOM_ALIASES;
    static {
        Map<String, String> m = new LinkedHashMap<>();
        m.put("abs",   "abs");   m.put("ceil",  "ceil"); m.put("floor", "floor");
        m.put("pow",   "pow");   m.put("log",   "log");
        m.put("min",   "min");   m.put("max",   "max");
        m.put("MULTI_RISING_EDGE_TRIGGER", BFUNC_NAME);
        CUSTOM_ALIASES = Collections.unmodifiableMap(m);
    }

    // custom_function('python', '<s3Prefix>', '<module>' [, arg]{0,8}) (spec 2026-12-23 p481 D3)
    private static final String PYTHON_ALIAS    = "python";
    private static final int    PYTHON_MAX_ARGS = 8;
    // The trailing '/' matters: FWE lists every key under the prefix, so 'scripts/a' would also fetch 'scripts/ab/...'.
    private static final java.util.regex.Pattern PYTHON_PREFIX_RE =
            java.util.regex.Pattern.compile("scripts/[a-z0-9][a-z0-9-]{0,62}/");
    private static final java.util.regex.Pattern PYTHON_MODULE_RE =
            java.util.regex.Pattern.compile("[A-Za-z_][A-Za-z0-9_]{0,63}");

    /** Error code: python s3Prefix does not match {@code ^scripts/[a-z0-9][a-z0-9-]{0,62}/$}. */
    public static final String CONDITION_PYTHON_PREFIX = "CONDITION_PYTHON_PREFIX";
    /** Error code: python module does not match {@code ^[A-Za-z_][A-Za-z0-9_]{0,63}$}. */
    public static final String CONDITION_PYTHON_MODULE = "CONDITION_PYTHON_MODULE";

    /** Error code when a signal ID is not in the catalog (completely unknown). */
    public static final String CONDITION_SIGNAL_UNKNOWN    = "CONDITION_SIGNAL_UNKNOWN";
    /** Error code when a signal ID is in the catalog but not in the manifest. */
    public static final String CONDITION_SIGNAL_UNDECODABLE = "CONDITION_SIGNAL_UNDECODABLE";

    // ── Token kinds ───────────────────────────────────────────────────────────

    private static final int T_NUMBER = 1;
    private static final int T_STRING = 2;  // 'name'
    private static final int T_NAME   = 3;
    private static final int T_AND    = 4;
    private static final int T_OR     = 5;
    private static final int T_NOT    = 6;
    private static final int T_CMP    = 7;
    private static final int T_PLUS   = 8;
    private static final int T_MINUS  = 9;
    private static final int T_STAR   = 10;
    private static final int T_SLASH  = 11;
    private static final int T_LPAREN = 12;
    private static final int T_RPAREN = 13;
    private static final int T_COMMA  = 14;
    private static final int T_EOF    = 15;

    // ── Token ─────────────────────────────────────────────────────────────────

    private static final class Tok {
        final int    kind;
        final String value;
        Tok(int kind, String value) { this.kind = kind; this.value = value; }
    }

    // ── Public entry point ────────────────────────────────────────────────────

    private ConditionParser() {}

    /**
     * Parse a FWE condition expression.
     *
     * @param expr              the raw {@code conditionExpression} string
     * @param manifestSignalIds signal IDs the manifest can decode; when non-empty any
     *                          absent signal is refused (CONDITION_SIGNAL_UNDECODABLE)
     * @param stringSignalIds   signal IDs whose type is STRING; any such signal is refused
     *                          (CONDITION_SIGNAL_STRING)
     * @return a {@link ConditionAst}; call {@link ConditionAst#isError()} to check
     */
    public static ConditionAst parse(String expr,
                                     Set<Integer> manifestSignalIds,
                                     Set<Integer> stringSignalIds) {
        return parse(expr, manifestSignalIds, stringSignalIds, Collections.emptySet());
    }

    /**
     * Parse a FWE condition expression with catalog awareness.
     *
     * @param expr              the raw {@code conditionExpression} string
     * @param manifestSignalIds signal IDs the manifest can decode; absent signal is
     *                          refused with CONDITION_SIGNAL_UNDECODABLE when non-empty
     * @param stringSignalIds   signal IDs whose type is STRING
     * @param catalogSignalIds  all known signal IDs; absent signal is refused with
     *                          CONDITION_SIGNAL_UNKNOWN when non-empty (checked before
     *                          the manifest check)
     * @return a {@link ConditionAst}; call {@link ConditionAst#isError()} to check
     */
    public static ConditionAst parse(String expr,
                                     Set<Integer> manifestSignalIds,
                                     Set<Integer> stringSignalIds,
                                     Set<Integer> catalogSignalIds) {
        // ── 0. Length guard ────────────────────────────────────────────────────
        if (expr == null || expr.trim().isEmpty()) {
            return ConditionAst.error("CONDITION_MISSING", "conditionExpression is empty");
        }
        if (expr.length() > MAX_EXPR_LEN) {
            return ConditionAst.error("CONDITION_TOO_LONG",
                    "conditionExpression exceeds " + MAX_EXPR_LEN + " characters");
        }

        // ── 1. Tokenize ────────────────────────────────────────────────────────
        List<Tok> tokens;
        try {
            tokens = tokenize(expr);
        } catch (ParseException e) {
            return ConditionAst.error(e.code, e.message);
        }

        // ── 2. Parse ───────────────────────────────────────────────────────────
        Parser parser = new Parser(tokens,
                manifestSignalIds == null ? Collections.emptySet() : manifestSignalIds,
                stringSignalIds   == null ? Collections.emptySet() : stringSignalIds,
                catalogSignalIds  == null ? Collections.emptySet() : catalogSignalIds);
        Object tree;
        try {
            tree = parser.parseExpr();
        } catch (ParseException e) {
            return ConditionAst.error(e.code, e.message);
        }

        // ── 3. Root must be boolean ────────────────────────────────────────────
        if (!"bool".equals(typeOf(tree))) {
            return ConditionAst.error("CONDITION_TYPE",
                    "conditionExpression: the whole expression must be boolean");
        }

        // ── 4. Type-check ──────────────────────────────────────────────────────
        try {
            typeCheck(tree);
        } catch (ParseException e) {
            return ConditionAst.error(e.code, e.message);
        }

        // ── 5. Collect signals and windows ────────────────────────────────────
        Set<Integer>              sigIds     = new HashSet<>();
        Map<Integer, Set<Integer>> winPeriods = new LinkedHashMap<>();
        collectSignals(tree, sigIds, winPeriods);

        // ── 6. At least one signal ─────────────────────────────────────────────
        if (sigIds.isEmpty()) {
            return ConditionAst.error("CONDITION_NO_SIGNAL",
                    "conditionExpression: at least one signal() is required");
        }

        // ── 7. Constant zero divisor ───────────────────────────────────────────
        try {
            checkZeroDiv(tree);
        } catch (ParseException e) {
            return ConditionAst.error(e.code, e.message);
        }

        // ── 8. Window period conflict ──────────────────────────────────────────
        for (Map.Entry<Integer, Set<Integer>> e : winPeriods.entrySet()) {
            if (e.getValue().size() > 1) {
                return ConditionAst.error("WINDOW_PERIOD_CONFLICT",
                        "conditionExpression: signal " + e.getKey()
                                + " used with multiple window periods");
            }
        }

        // ── 9. Built depth (already checked during building; retrieve from map) ──
        int depth = parser.depthOf(tree);

        return ConditionAst.ok(tree, depth, sigIds, winPeriods);
    }

    // ── ParseException ────────────────────────────────────────────────────────

    private static final class ParseException extends Exception {
        final String code;
        final String message;
        ParseException(String code)                  { super(code); this.code = code; this.message = code; }
        ParseException(String code, String message)  { super(message); this.code = code; this.message = message; }
    }

    // =========================================================================
    // Tokenizer
    // =========================================================================

    private static List<Tok> tokenize(String text) throws ParseException {
        List<Tok> tokens = new ArrayList<>();
        int i = 0;
        int n = text.length();

        while (i < n) {
            char c = text.charAt(i);

            // Skip ASCII whitespace (including vertical tab \u000b accepted like stage 1)
            if (c == ' ' || c == '\t' || c == '\n' || c == '\r' || c == '\f' || c == '\u000b') {
                i++;
                continue;
            }

            // Non-ASCII
            if ((int) c > 127) {
                throw new ParseException("CONDITION_SYNTAX",
                        "conditionExpression: non-ASCII character in expression");
            }

            // CMP operators (try two-char first)
            if (c == '>' || c == '<' || c == '=' || c == '!') {
                if (c == '!') {
                    if (i + 1 < n && text.charAt(i + 1) == '=') {
                        tokens.add(new Tok(T_CMP, "!="));
                        i += 2;
                    } else {
                        tokens.add(new Tok(T_NOT, "!"));
                        i++;
                    }
                } else if (c == '=') {
                    if (i + 1 < n && text.charAt(i + 1) == '=') {
                        tokens.add(new Tok(T_CMP, "=="));
                        i += 2;
                    } else {
                        throw new ParseException("CONDITION_SYNTAX");
                    }
                } else { // > or <
                    if (i + 1 < n && text.charAt(i + 1) == '=') {
                        tokens.add(new Tok(T_CMP, c == '>' ? ">=" : "<="));
                        i += 2;
                    } else {
                        tokens.add(new Tok(T_CMP, String.valueOf(c)));
                        i++;
                    }
                }
                continue;
            }

            // && operator
            if (c == '&') {
                if (i + 1 < n && text.charAt(i + 1) == '&') {
                    tokens.add(new Tok(T_AND, "&&"));
                    i += 2;
                } else {
                    throw new ParseException("CONDITION_SYNTAX");
                }
                continue;
            }

            // || operator
            if (c == '|') {
                if (i + 1 < n && text.charAt(i + 1) == '|') {
                    tokens.add(new Tok(T_OR, "||"));
                    i += 2;
                } else {
                    throw new ParseException("CONDITION_SYNTAX");
                }
                continue;
            }

            // Negative number: '-' immediately (no space) followed by digit
            if (c == '-') {
                if (i + 1 < n && text.charAt(i + 1) >= '0' && text.charAt(i + 1) <= '9') {
                    int end = i + 1;
                    while (end < n && text.charAt(end) >= '0' && text.charAt(end) <= '9') end++;
                    // "5." is not valid per grammar; require at least one digit after '.'
                    if (end < n && text.charAt(end) == '.'
                            && end + 1 < n && text.charAt(end + 1) >= '0' && text.charAt(end + 1) <= '9') {
                        end++; // consume '.'
                        while (end < n && text.charAt(end) >= '0' && text.charAt(end) <= '9') end++;
                    }
                    tokens.add(new Tok(T_NUMBER, text.substring(i, end)));
                    i = end;
                } else {
                    tokens.add(new Tok(T_MINUS, "-"));
                    i++;
                }
                continue;
            }

            // Single-char operators
            if (c == '+') { tokens.add(new Tok(T_PLUS,   "+")); i++; continue; }
            if (c == '*') { tokens.add(new Tok(T_STAR,   "*")); i++; continue; }
            if (c == '/') { tokens.add(new Tok(T_SLASH,  "/")); i++; continue; }
            if (c == '(') { tokens.add(new Tok(T_LPAREN, "(")); i++; continue; }
            if (c == ')') { tokens.add(new Tok(T_RPAREN, ")")); i++; continue; }
            if (c == ',') { tokens.add(new Tok(T_COMMA,  ",")); i++; continue; }

            // String literal: 'name'
            if (c == '\'') {
                int end = i + 1;
                while (end < n && text.charAt(end) != '\'') end++;
                if (end >= n) throw new ParseException("CONDITION_SYNTAX");
                String inner = text.substring(i + 1, end);
                // Printable ASCII only here; the [A-Za-z0-9_.-]{1,64} rule is applied after
                // tokenizing to every string except the python prefix/module slots.
                for (int k = 0; k < inner.length(); k++) {
                    char sc = inner.charAt(k);
                    if (sc < 0x20 || sc > 0x7e) throw new ParseException("CONDITION_SYNTAX");
                }
                tokens.add(new Tok(T_STRING, inner));
                i = end + 1;
                continue;
            }

            // Positive number: ASCII digit
            if (c >= '0' && c <= '9') {
                int end = i;
                while (end < n && text.charAt(end) >= '0' && text.charAt(end) <= '9') end++;
                // "5." is not valid per grammar; require at least one digit after '.'
                if (end < n && text.charAt(end) == '.'
                        && end + 1 < n && text.charAt(end + 1) >= '0' && text.charAt(end + 1) <= '9') {
                    end++; // consume '.'
                    while (end < n && text.charAt(end) >= '0' && text.charAt(end) <= '9') end++;
                }
                tokens.add(new Tok(T_NUMBER, text.substring(i, end)));
                i = end;
                continue;
            }

            // Identifier/keyword: ASCII letter or underscore only
            if ((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || c == '_') {
                int end = i;
                char ch;
                while (end < n && ((ch = text.charAt(end)) >= 'A' && ch <= 'Z'
                        || ch >= 'a' && ch <= 'z'
                        || ch >= '0' && ch <= '9'
                        || ch == '_')) end++;
                String name = text.substring(i, end);
                if ("AND".equals(name)) {
                    tokens.add(new Tok(T_AND, name));
                } else if ("OR".equals(name)) {
                    tokens.add(new Tok(T_OR, name));
                } else if ("NOT".equals(name)) {
                    tokens.add(new Tok(T_NOT, name));
                } else {
                    tokens.add(new Tok(T_NAME, name));
                }
                i = end;
                continue;
            }

            throw new ParseException("CONDITION_SYNTAX");
        }

        tokens.add(new Tok(T_EOF, ""));
        checkStringTokens(tokens);
        return tokens;
    }

    /**
     * Refuses string literals that break the {@code [A-Za-z0-9_.-]{1,64}} rule, except in the
     * s3Prefix and module slots of {@code custom_function('python', ...)}, whose own rules
     * (CONDITION_PYTHON_PREFIX / _MODULE) decide.  Same slot rule as condition_grammar.py.
     */
    private static void checkStringTokens(List<Tok> tokens) throws ParseException {
        Set<Integer> free = new HashSet<>();
        for (int i = 0; i + 4 < tokens.size(); i++) {
            if (tokens.get(i).kind == T_NAME && CUSTOM_FUNC.equals(tokens.get(i).value)
                    && tokens.get(i + 1).kind == T_LPAREN
                    && tokens.get(i + 2).kind == T_STRING && PYTHON_ALIAS.equals(tokens.get(i + 2).value)
                    && tokens.get(i + 3).kind == T_COMMA) {
                free.add(i + 4); // s3Prefix
                if (i + 6 < tokens.size()
                        && tokens.get(i + 4).kind == T_STRING && tokens.get(i + 5).kind == T_COMMA) {
                    free.add(i + 6); // module
                }
            }
        }
        for (int i = 0; i < tokens.size(); i++) {
            Tok t = tokens.get(i);
            if (t.kind == T_STRING && !free.contains(i) && !isValidStringLiteral(t.value)) {
                throw new ParseException("CONDITION_SYNTAX");
            }
        }
    }

    /** Validates string-literal content: ASCII [A-Za-z0-9_.-]{1,64} */
    private static boolean isValidStringLiteral(String s) {
        if (s.isEmpty() || s.length() > 64) return false;
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if (!((c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z')
                    || (c >= '0' && c <= '9') || c == '_' || c == '.' || c == '-')) return false;
        }
        return true;
    }

    // =========================================================================
    // Recursive-descent parser
    // =========================================================================

    private static final class Parser {
        private final List<Tok>    tokens;
        private int                pos;
        private final Set<Integer> manifest;
        private final Set<Integer> strings;
        private final Set<Integer> catalog;
        private int                nesting;

        /**
         * Maps each node Map (by identity) to its built depth.  Set at
         * construction time so that the post-parse step can retrieve the
         * root's depth without calling the recursive treeDepth().
         */
        private final java.util.IdentityHashMap<Object, Integer> nodeDepths =
                new java.util.IdentityHashMap<>();

        Parser(List<Tok> tokens, Set<Integer> manifest, Set<Integer> strings,
               Set<Integer> catalog) {
            this.tokens   = tokens;
            this.manifest = manifest;
            this.strings  = strings;
            this.catalog  = catalog;
            this.nesting  = 0;
        }

        // ── Helpers ───────────────────────────────────────────────────────────

        private Tok cur()     { return tokens.get(pos); }
        private Tok consume() { return tokens.get(pos++); }

        private Tok expect(int kind) throws ParseException {
            Tok t = cur();
            if (t.kind != kind) throw new ParseException("CONDITION_SYNTAX");
            return consume();
        }

        private void enterNesting() throws ParseException {
            nesting++;
            if (nesting > MAX_NESTING) throw new ParseException("CONDITION_NESTING",
                    "conditionExpression: exceeds " + MAX_NESTING + " levels of nesting");
        }

        private void leaveNesting() { nesting--; }

        /**
         * Returns the depth of a node.  Looks up in {@code nodeDepths} first
         * (all nodes built by this parser are stored there); falls back to
         * {@link ConditionParser#treeDepth} only for nodes not in the map (in
         * practice, never: every surviving node was stored during building, and
         * any deep subtree was refused before it could be stored).
         */
        int depthOf(Object n) {
            Integer d = nodeDepths.get(n);
            return d != null ? d : treeDepth(n);
        }

        /** Balanced depth of a child list (same split as {@link ConditionParser#balancedDepth}). */
        private int balancedChildDepths(List<Object> children, int from, int to) {
            int n = to - from;
            if (n == 1) return depthOf(children.get(from));
            int half = (n + 1) / 2;
            return 1 + Math.max(
                    balancedChildDepths(children, from, from + half),
                    balancedChildDepths(children, from + half, to));
        }

        // ── Productions ───────────────────────────────────────────────────────

        Object parseExpr() throws ParseException {
            Object node = parseOr();
            if (cur().kind != T_EOF) throw new ParseException("CONDITION_SYNTAX");
            return node;
        }

        Object parseOr() throws ParseException {
            List<Object> children = new ArrayList<>();
            flattenOr(children, parseAnd());
            while (cur().kind == T_OR) {
                consume();
                flattenOr(children, parseAnd());
            }
            if (children.size() == 1) return children.get(0);
            // Per-child check: refuse if any direct child is already too deep.
            int maxChild = children.stream().mapToInt(this::depthOf).max().orElse(0);
            if (1 + maxChild > MAX_DEPTH) throw new ParseException("CONDITION_DEPTH",
                    "conditionExpression: tree depth " + (1 + maxChild)
                            + " exceeds the " + MAX_DEPTH + "-level limit (F1)");
            int balancedD = balancedChildDepths(children, 0, children.size());
            // Full balanced-depth check only when this OR list can no longer grow:
            // at nesting level 0 it won't be absorbed by a sibling OR via flattening.
            if (nesting == 0 && balancedD > MAX_DEPTH) throw new ParseException(
                    "CONDITION_DEPTH",
                    "conditionExpression: tree depth " + balancedD
                            + " exceeds the " + MAX_DEPTH + "-level limit (F1)");
            Map<String, Object> m = new LinkedHashMap<>();
            m.put("or", children);
            nodeDepths.put(m, balancedD);
            return m;
        }

        @SuppressWarnings("unchecked")
        private void flattenOr(List<Object> out, Object node) {
            if (node instanceof Map && ((Map<?, ?>) node).containsKey("or")) {
                out.addAll((List<Object>) ((Map<?, ?>) node).get("or"));
            } else {
                out.add(node);
            }
        }

        Object parseAnd() throws ParseException {
            List<Object> children = new ArrayList<>();
            flattenAnd(children, parseNot());
            while (cur().kind == T_AND) {
                consume();
                flattenAnd(children, parseNot());
            }
            if (children.size() == 1) return children.get(0);
            // Per-child check: refuse if any direct child is already too deep.
            int maxChild = children.stream().mapToInt(this::depthOf).max().orElse(0);
            if (1 + maxChild > MAX_DEPTH) throw new ParseException("CONDITION_DEPTH",
                    "conditionExpression: tree depth " + (1 + maxChild)
                            + " exceeds the " + MAX_DEPTH + "-level limit (F1)");
            int balancedD = balancedChildDepths(children, 0, children.size());
            // Full balanced-depth check only when this AND list can no longer grow:
            // at nesting level 0 it won't be absorbed by a sibling AND via flattening.
            if (nesting == 0 && balancedD > MAX_DEPTH) throw new ParseException(
                    "CONDITION_DEPTH",
                    "conditionExpression: tree depth " + balancedD
                            + " exceeds the " + MAX_DEPTH + "-level limit (F1)");
            Map<String, Object> m = new LinkedHashMap<>();
            m.put("and", children);
            nodeDepths.put(m, balancedD);
            return m;
        }

        @SuppressWarnings("unchecked")
        private void flattenAnd(List<Object> out, Object node) {
            if (node instanceof Map && ((Map<?, ?>) node).containsKey("and")) {
                out.addAll((List<Object>) ((Map<?, ?>) node).get("and"));
            } else {
                out.add(node);
            }
        }

        Object parseNot() throws ParseException {
            // Iterative NOT chain — prevents stack overflow on long NOT sequences.
            // The depth of each NOT node is checked immediately on construction;
            // the first NOT that would push the total depth above MAX_DEPTH is refused.
            int notCount = 0;
            while (cur().kind == T_NOT) {
                consume();
                notCount++;
                if (notCount > MAX_DEPTH) {
                    // Belt-and-suspenders: depthOf(inner) >= 1, so depth = notCount+1 > MAX_DEPTH
                    throw new ParseException("CONDITION_DEPTH",
                            "conditionExpression: NOT chain depth " + notCount
                                    + " exceeds the " + MAX_DEPTH + "-level limit");
                }
            }
            Object inner = parseCmp();
            for (int i = 0; i < notCount; i++) {
                int d = 1 + depthOf(inner);
                if (d > MAX_DEPTH) throw new ParseException("CONDITION_DEPTH",
                        "conditionExpression: tree depth " + d
                                + " exceeds the " + MAX_DEPTH + "-level limit (F1)");
                Map<String, Object> m = new LinkedHashMap<>();
                m.put("not", inner);
                nodeDepths.put(m, d);
                inner = m;
            }
            return inner;
        }

        Object parseCmp() throws ParseException {
            Object left = parseSum();
            if (cur().kind == T_CMP) {
                String op = consume().value;
                Object right = parseSum();
                if (cur().kind == T_CMP) throw new ParseException("CONDITION_SYNTAX");
                int d = 1 + Math.max(depthOf(left), depthOf(right));
                if (d > MAX_DEPTH) throw new ParseException("CONDITION_DEPTH",
                        "conditionExpression: tree depth " + d
                                + " exceeds the " + MAX_DEPTH + "-level limit (F1)");
                Map<String, Object> m = new LinkedHashMap<>();
                m.put("cmp",   op);
                m.put("left",  left);
                m.put("right", right);
                nodeDepths.put(m, d);
                return m;
            }
            return left; // bare; type checker catches non-boolean root
        }

        Object parseSum() throws ParseException {
            Object left = parseTerm();
            while (cur().kind == T_PLUS || cur().kind == T_MINUS) {
                String op = consume().value;
                Object right = parseTerm();
                int d = 1 + Math.max(depthOf(left), depthOf(right));
                if (d > MAX_DEPTH) throw new ParseException("CONDITION_DEPTH",
                        "conditionExpression: tree depth " + d
                                + " exceeds the " + MAX_DEPTH + "-level limit (F1)");
                Map<String, Object> m = new LinkedHashMap<>();
                m.put("arith", op);
                m.put("left",  left);
                m.put("right", right);
                nodeDepths.put(m, d);
                left = m;
            }
            return left;
        }

        Object parseTerm() throws ParseException {
            Object left = parseFactor();
            while (cur().kind == T_STAR || cur().kind == T_SLASH) {
                String op = consume().value;
                Object right = parseFactor();
                int d = 1 + Math.max(depthOf(left), depthOf(right));
                if (d > MAX_DEPTH) throw new ParseException("CONDITION_DEPTH",
                        "conditionExpression: tree depth " + d
                                + " exceeds the " + MAX_DEPTH + "-level limit (F1)");
                Map<String, Object> m = new LinkedHashMap<>();
                m.put("arith", op);
                m.put("left",  left);
                m.put("right", right);
                nodeDepths.put(m, d);
                left = m;
            }
            return left;
        }

        Object parseFactor() throws ParseException {
            Tok t = cur();

            if (t.kind == T_NUMBER) {
                consume();
                double v;
                try {
                    v = Double.parseDouble(t.value);
                } catch (NumberFormatException e) {
                    throw new ParseException("CONDITION_VALUE_RANGE");
                }
                if (!Double.isFinite(v)) throw new ParseException("CONDITION_VALUE_RANGE");
                Map<String, Object> m = new LinkedHashMap<>();
                m.put("const", v);
                nodeDepths.put(m, 1);
                return m;
            }

            if (t.kind == T_STRING) {
                // String outside mret — parser allows; type-check rejects
                consume();
                Map<String, Object> m = new LinkedHashMap<>();
                m.put("name_literal", t.value);
                nodeDepths.put(m, 1);
                return m;
            }

            if (t.kind == T_LPAREN) {
                consume();
                enterNesting();
                Object node = parseOr();
                leaveNesting();
                expect(T_RPAREN);
                // depth already stored in nodeDepths by parseOr/parseAnd/etc.
                return node;
            }

            if (t.kind == T_NAME) {
                String name = t.value;
                if ("signal".equals(name))       return parseSignal();
                if (WINDOW_NAMES.contains(name)) return parseWindow(name);
                if (MATH_FUNCS.contains(name))   return parseNfunc(name);
                if (BFUNC_NAME.equals(name))     return parseMret();
                if (CUSTOM_FUNC.equals(name))    return parseCustomFunc();
                // Unknown identifier — check if it looks like a function call
                int next = pos + 1;
                if (next < tokens.size() && tokens.get(next).kind == T_LPAREN) {
                    consume(); // consume the name
                    throw new ParseException("CONDITION_FUNCTION_UNSUPPORTED",
                            "conditionExpression: unknown function " + name);
                }
                throw new ParseException("CONDITION_SYNTAX",
                        "conditionExpression: unexpected identifier " + name);
            }

            throw new ParseException("CONDITION_SYNTAX");
        }

        // ── Leaf parsers ──────────────────────────────────────────────────────

        private Object parseSignal() throws ParseException {
            consume(); // 'signal'
            expect(T_LPAREN);
            Tok t = expect(T_NUMBER);
            // signal IDs must be plain integers (no sign, no decimal)
            if (t.value.indexOf('-') >= 0 || t.value.indexOf('.') >= 0) {
                throw new ParseException("CONDITION_SYNTAX");
            }
            int sigId;
            try {
                long l = Long.parseLong(t.value);
                if (l < 1 || l > SIGNAL_ID_MAX) throw new ParseException("SIGNAL_ID_RANGE",
                        "conditionExpression: signal ID " + t.value + " out of range");
                sigId = (int) l;
            } catch (NumberFormatException e) {
                throw new ParseException("SIGNAL_ID_RANGE",
                        "conditionExpression: signal ID " + t.value + " out of range");
            }
            if (strings.contains(sigId)) throw new ParseException("CONDITION_SIGNAL_STRING",
                    "conditionExpression: signal " + sigId + " is a STRING signal");
            if (!catalog.isEmpty() && !catalog.contains(sigId))
                throw new ParseException(CONDITION_SIGNAL_UNKNOWN,
                        "conditionExpression: signal " + sigId + " is not in the signal catalog");
            if (!manifest.isEmpty() && !manifest.contains(sigId))
                throw new ParseException(CONDITION_SIGNAL_UNDECODABLE,
                        "conditionExpression: signal " + sigId + " is not in the manifest");
            expect(T_RPAREN);
            Map<String, Object> m = new LinkedHashMap<>();
            m.put("signal", sigId);
            nodeDepths.put(m, 1);
            return m;
        }

        private Object parseWindow(String name) throws ParseException {
            consume(); // name token
            enterNesting();
            expect(T_LPAREN);
            // First arg: signal(...)
            if (cur().kind != T_NAME || !"signal".equals(cur().value)) {
                throw new ParseException("CONDITION_SYNTAX");
            }
            Object sigNode = parseSignal();
            expect(T_COMMA);
            // Second arg: integer period
            Tok pt = expect(T_NUMBER);
            if (pt.value.indexOf('.') >= 0 || pt.value.indexOf('-') >= 0) {
                throw new ParseException("CONDITION_SYNTAX");
            }
            int period;
            try {
                period = Integer.parseInt(pt.value);
            } catch (NumberFormatException e) {
                throw new ParseException("CONDITION_VALUE_RANGE");
            }
            if (period < WINDOW_MIN_MS || period > WINDOW_MAX_MS) {
                throw new ParseException("CONDITION_VALUE_RANGE");
            }
            expect(T_RPAREN);
            leaveNesting();
            @SuppressWarnings("unchecked")
            int sid = (int) ((Map<String, Object>) sigNode).get("signal");
            Map<String, Object> m = new LinkedHashMap<>();
            m.put("window",   name.toUpperCase(java.util.Locale.ROOT));
            m.put("signal",   sid);
            m.put("periodMs", period);
            nodeDepths.put(m, 1); // window functions are leaves in FWE's depth count
            return m;
        }

        private Object parseNfunc(String name) throws ParseException {
            consume(); // name token
            enterNesting();
            expect(T_LPAREN);
            List<Object> args = nfuncArgs(name);
            expect(T_RPAREN);
            leaveNesting();
            int maxArgDepth = 0;
            for (Object a : args) { int ad = depthOf(a); if (ad > maxArgDepth) maxArgDepth = ad; }
            int d = 1 + maxArgDepth;
            if (d > MAX_DEPTH) throw new ParseException("CONDITION_DEPTH",
                    "conditionExpression: tree depth " + d
                            + " exceeds the " + MAX_DEPTH + "-level limit (F1)");
            Map<String, Object> m = new LinkedHashMap<>();
            m.put("fn",   name);
            m.put("args", args);
            nodeDepths.put(m, d);
            return m;
        }

        private List<Object> nfuncArgs(String name) throws ParseException {
            if (cur().kind == T_RPAREN) throw new ParseException("CONDITION_ARITY");

            if (MATH_UNARY.contains(name)) {
                // exactly 1 arg
                List<Object> args = new ArrayList<>();
                args.add(parseSum());
                if (cur().kind == T_COMMA) throw new ParseException("CONDITION_ARITY");
                return args;
            }

            if (MATH_BINARY.contains(name)) {
                // exactly 2 args
                List<Object> args = new ArrayList<>();
                args.add(parseSum());
                if (cur().kind != T_COMMA) throw new ParseException("CONDITION_ARITY");
                consume();
                args.add(parseSum());
                if (cur().kind == T_COMMA) throw new ParseException("CONDITION_ARITY");
                return args;
            }

            // min, max: 2 or more
            List<Object> args = new ArrayList<>();
            args.add(parseSum());
            while (cur().kind == T_COMMA) {
                consume();
                args.add(parseSum());
            }
            if (args.size() < 2) throw new ParseException("CONDITION_ARITY");
            return args;
        }

        private Object parseMret() throws ParseException {
            consume(); // BFUNC_NAME
            enterNesting();
            expect(T_LPAREN);

            if (cur().kind == T_RPAREN) throw new ParseException("CONDITION_ARITY");

            List<Object> pairs = new ArrayList<>();
            Set<String>  seen  = new HashSet<>();
            int          maxCondDepth = 0;

            while (true) {
                if (cur().kind != T_STRING) throw new ParseException(
                        pairs.isEmpty() ? "CONDITION_SYNTAX" : "CONDITION_ARITY");
                String tname = consume().value;
                if (!seen.add(tname)) throw new ParseException("CONDITION_TRIGGER_DUPLICATE");
                if (cur().kind != T_COMMA) throw new ParseException("CONDITION_ARITY");
                consume();
                Object cond = parseOr();
                int cd = depthOf(cond);
                if (cd > maxCondDepth) maxCondDepth = cd;
                List<Object> pair = new ArrayList<>();
                pair.add(tname);
                pair.add(cond);
                pairs.add(pair);
                if (cur().kind != T_COMMA) break;
                consume();
            }

            expect(T_RPAREN);
            leaveNesting();
            int d = 1 + maxCondDepth;
            if (d > MAX_DEPTH) throw new ParseException("CONDITION_DEPTH",
                    "conditionExpression: tree depth " + d
                            + " exceeds the " + MAX_DEPTH + "-level limit (F1)");
            Map<String, Object> m = new LinkedHashMap<>();
            m.put("mret", pairs);
            nodeDepths.put(m, d);
            return m;
        }

        private Object parseCustomFunc() throws ParseException {
            consume(); // 'custom_function'
            enterNesting();
            expect(T_LPAREN);

            if (cur().kind != T_STRING) throw new ParseException("CONDITION_SYNTAX");
            String alias = consume().value;

            if (PYTHON_ALIAS.equals(alias)) return parsePythonArgs();

            String realName = CUSTOM_ALIASES.get(alias);
            if (realName == null) throw new ParseException("CONDITION_FUNCTION_UNSUPPORTED");

            expect(T_COMMA);

            if (BFUNC_NAME.equals(realName)) {
                // Parse MRET args (past 'custom_function(' and alias ',')
                List<Object> pairs = new ArrayList<>();
                Set<String>  seen  = new HashSet<>();
                int          maxCondDepth = 0;
                while (true) {
                    if (cur().kind != T_STRING) throw new ParseException(
                            pairs.isEmpty() ? "CONDITION_SYNTAX" : "CONDITION_ARITY");
                    String tname = consume().value;
                    if (!seen.add(tname)) throw new ParseException("CONDITION_TRIGGER_DUPLICATE");
                    if (cur().kind != T_COMMA) throw new ParseException("CONDITION_ARITY");
                    consume();
                    Object cond = parseOr();
                    int cd = depthOf(cond);
                    if (cd > maxCondDepth) maxCondDepth = cd;
                    List<Object> pair = new ArrayList<>();
                    pair.add(tname);
                    pair.add(cond);
                    pairs.add(pair);
                    if (cur().kind != T_COMMA) break;
                    consume();
                }
                expect(T_RPAREN);
                leaveNesting();
                int d = 1 + maxCondDepth;
                if (d > MAX_DEPTH) throw new ParseException("CONDITION_DEPTH",
                        "conditionExpression: tree depth " + d
                                + " exceeds the " + MAX_DEPTH + "-level limit (F1)");
                Map<String, Object> m = new LinkedHashMap<>();
                m.put("mret", pairs);
                nodeDepths.put(m, d);
                return m;
            }

            // Math function
            List<Object> args = nfuncArgs(realName);
            expect(T_RPAREN);
            leaveNesting();
            int maxArgDepth = 0;
            for (Object a : args) { int ad = depthOf(a); if (ad > maxArgDepth) maxArgDepth = ad; }
            int d = 1 + maxArgDepth;
            if (d > MAX_DEPTH) throw new ParseException("CONDITION_DEPTH",
                    "conditionExpression: tree depth " + d
                            + " exceeds the " + MAX_DEPTH + "-level limit (F1)");
            Map<String, Object> m = new LinkedHashMap<>();
            m.put("fn",   realName);
            m.put("args", args);
            nodeDepths.put(m, d);
            return m;
        }

        /**
         * Parses {@code , '<s3Prefix>', '<module>' [, arg]{0,8} )} after {@code custom_function('python'}
         * (spec p481 D3).  Node: {@code {"python": {"s3Prefix", "module", "args"}}}.
         */
        private Object parsePythonArgs() throws ParseException {
            if (cur().kind != T_COMMA) throw new ParseException("CONDITION_ARITY");
            consume();
            if (cur().kind != T_STRING) throw new ParseException("CONDITION_ARITY",
                    "conditionExpression: custom_function('python', ...) needs a string s3Prefix");
            String prefix = consume().value;
            if (cur().kind != T_COMMA) throw new ParseException("CONDITION_ARITY",
                    "conditionExpression: custom_function('python', ...) needs a module");
            consume();
            if (cur().kind != T_STRING) throw new ParseException("CONDITION_ARITY",
                    "conditionExpression: custom_function('python', ...) needs a string module");
            String module = consume().value;
            // Same order as condition_grammar.py (spec D3): arity, then prefix, then module. The args are
            // counted before they are parsed, so a 9th argument is CONDITION_ARITY rather than whatever
            // error an earlier argument would raise.
            if (countTopLevelArgs() > PYTHON_MAX_ARGS) throw new ParseException("CONDITION_ARITY",
                    "conditionExpression: custom_function('python', ...) takes at most "
                            + PYTHON_MAX_ARGS + " arguments");
            if (!PYTHON_PREFIX_RE.matcher(prefix).matches()) throw new ParseException(
                    CONDITION_PYTHON_PREFIX,
                    "conditionExpression: python s3Prefix must match scripts/<name>/ "
                            + "([a-z0-9][a-z0-9-]{0,62}, trailing '/')");
            if (!PYTHON_MODULE_RE.matcher(module).matches()) throw new ParseException(
                    CONDITION_PYTHON_MODULE,
                    "conditionExpression: python module must match [A-Za-z_][A-Za-z0-9_]{0,63}");
            List<Object> args = new ArrayList<>();
            int maxArgDepth = 0;
            while (cur().kind == T_COMMA) {
                consume();
                Object a = parseOr();
                int ad = depthOf(a);
                if (ad > maxArgDepth) maxArgDepth = ad;
                args.add(a);
            }
            expect(T_RPAREN);
            leaveNesting();
            int d = 1 + Math.max(1, maxArgDepth);
            if (d > MAX_DEPTH) throw new ParseException("CONDITION_DEPTH",
                    "conditionExpression: tree depth " + d
                            + " exceeds the " + MAX_DEPTH + "-level limit (F1)");
            Map<String, Object> inner = new LinkedHashMap<>();
            inner.put("s3Prefix", prefix);
            inner.put("module",   module);
            inner.put("args",     args);
            Map<String, Object> m = new LinkedHashMap<>();
            m.put("python", inner);
            nodeDepths.put(m, d);
            return m;
        }

        /** Number of {@code , arg} groups from {@code pos} to the closing paren at this level. */
        private int countTopLevelArgs() {
            int depth = 0;
            int count = 0;
            for (int i = pos; i < tokens.size(); i++) {
                int k = tokens.get(i).kind;
                if (k == T_EOF) break;
                if (k == T_LPAREN) depth++;
                else if (k == T_RPAREN) { if (depth == 0) break; depth--; }
                else if (k == T_COMMA && depth == 0) count++;
            }
            return count;
        }
    }

    // =========================================================================
    // Type system
    // =========================================================================

    /**
     * Returns {@code "bool"}, {@code "num"}, or {@code "str"} for a parse-tree node.
     */
    @SuppressWarnings("unchecked")
    private static String typeOf(Object node) {
        if (!(node instanceof Map)) return "num";
        Map<?, ?> m = (Map<?, ?>) node;
        if (m.containsKey("and") || m.containsKey("or") ||
                m.containsKey("not") || m.containsKey("cmp") || m.containsKey("mret")
                || m.containsKey("python"))
            return "bool";
        if (m.containsKey("signal") || m.containsKey("const") ||
                m.containsKey("arith") || m.containsKey("fn") || m.containsKey("window"))
            return "num";
        if (m.containsKey("name_literal"))
            return "str";
        return "num";
    }

    @SuppressWarnings("unchecked")
    private static void typeCheck(Object node) throws ParseException {
        if (!(node instanceof Map)) return;
        Map<String, Object> m = (Map<String, Object>) node;

        if (m.containsKey("and") || m.containsKey("or")) {
            String op = m.containsKey("and") ? "and" : "or";
            for (Object child : (List<?>) m.get(op)) {
                if (!"bool".equals(typeOf(child))) throw new ParseException("CONDITION_TYPE");
                typeCheck(child);
            }
        } else if (m.containsKey("not")) {
            Object child = m.get("not");
            if (!"bool".equals(typeOf(child))) throw new ParseException("CONDITION_TYPE");
            typeCheck(child);
        } else if (m.containsKey("cmp")) {
            for (String side : new String[]{"left", "right"}) {
                String t = typeOf(m.get(side));
                if ("bool".equals(t) || "str".equals(t)) throw new ParseException("CONDITION_TYPE");
                typeCheck(m.get(side));
            }
        } else if (m.containsKey("arith")) {
            for (String side : new String[]{"left", "right"}) {
                if (!"num".equals(typeOf(m.get(side)))) throw new ParseException("CONDITION_TYPE");
                typeCheck(m.get(side));
            }
        } else if (m.containsKey("fn")) {
            for (Object arg : (List<?>) m.get("args")) {
                if (!"num".equals(typeOf(arg))) throw new ParseException("CONDITION_TYPE");
                typeCheck(arg);
            }
        } else if (m.containsKey("mret")) {
            for (Object pairObj : (List<?>) m.get("mret")) {
                List<?> pair = (List<?>) pairObj;
                Object cond = pair.get(1);
                if (!"bool".equals(typeOf(cond))) throw new ParseException("CONDITION_TYPE");
                typeCheck(cond);
            }
        } else if (m.containsKey("python")) {
            for (Object arg : pythonArgs(m)) {
                String t = typeOf(arg);
                if (!"num".equals(t) && !"bool".equals(t)) throw new ParseException("CONDITION_TYPE",
                        "conditionExpression: custom_function('python', ...) arguments must be numeric or boolean");
                typeCheck(arg);
            }
        }
    }

    /** The args list of a python node {@code {"python": {"s3Prefix", "module", "args"}}}. */
    @SuppressWarnings("unchecked")
    static List<Object> pythonArgs(Map<?, ?> m) {
        return (List<Object>) ((Map<String, Object>) m.get("python")).get("args");
    }

    // =========================================================================
    // Signal/window collection
    // =========================================================================

    @SuppressWarnings("unchecked")
    private static void collectSignals(Object node,
                                       Set<Integer> sigIds,
                                       Map<Integer, Set<Integer>> winPeriods) {
        if (!(node instanceof Map)) return;
        Map<String, Object> m = (Map<String, Object>) node;

        if (m.containsKey("and") || m.containsKey("or")) {
            String key = m.containsKey("and") ? "and" : "or";
            for (Object child : (List<?>) m.get(key)) collectSignals(child, sigIds, winPeriods);
        } else if (m.containsKey("not")) {
            collectSignals(m.get("not"), sigIds, winPeriods);
        } else if (m.containsKey("cmp")) {
            collectSignals(m.get("left"),  sigIds, winPeriods);
            collectSignals(m.get("right"), sigIds, winPeriods);
        } else if (m.containsKey("arith")) {
            collectSignals(m.get("left"),  sigIds, winPeriods);
            collectSignals(m.get("right"), sigIds, winPeriods);
        } else if (m.containsKey("fn")) {
            for (Object a : (List<?>) m.get("args")) collectSignals(a, sigIds, winPeriods);
        } else if (m.containsKey("mret")) {
            for (Object pairObj : (List<?>) m.get("mret")) {
                collectSignals(((List<?>) pairObj).get(1), sigIds, winPeriods);
            }
        } else if (m.containsKey("python")) {
            for (Object a : pythonArgs(m)) collectSignals(a, sigIds, winPeriods);
        } else if (m.containsKey("window")) {
            int sid     = (Integer) m.get("signal");
            int period  = (Integer) m.get("periodMs");
            sigIds.add(sid);
            winPeriods.computeIfAbsent(sid, k -> new HashSet<>()).add(period);
        } else if (m.containsKey("signal")) {
            sigIds.add((Integer) m.get("signal"));
        }
    }

    // =========================================================================
    // Zero-divisor check
    // =========================================================================

    @SuppressWarnings("unchecked")
    private static void checkZeroDiv(Object node) throws ParseException {
        if (!(node instanceof Map)) return;
        Map<String, Object> m = (Map<String, Object>) node;

        if (m.containsKey("arith")) {
            if ("/".equals(m.get("arith"))) {
                Object right = m.get("right");
                if (right instanceof Map) {
                    Map<?, ?> rm = (Map<?, ?>) right;
                    if (rm.containsKey("const") && ((double) rm.get("const")) == 0.0) {
                        throw new ParseException("CONDITION_CONST_ZERO_DIV");
                    }
                }
            }
            checkZeroDiv(m.get("left"));
            checkZeroDiv(m.get("right"));
        } else if (m.containsKey("and") || m.containsKey("or")) {
            String key = m.containsKey("and") ? "and" : "or";
            for (Object child : (List<?>) m.get(key)) checkZeroDiv(child);
        } else if (m.containsKey("not")) {
            checkZeroDiv(m.get("not"));
        } else if (m.containsKey("cmp")) {
            checkZeroDiv(m.get("left"));
            checkZeroDiv(m.get("right"));
        } else if (m.containsKey("fn")) {
            for (Object a : (List<?>) m.get("args")) checkZeroDiv(a);
        } else if (m.containsKey("mret")) {
            for (Object pairObj : (List<?>) m.get("mret")) {
                checkZeroDiv(((List<?>) pairObj).get(1));
            }
        } else if (m.containsKey("python")) {
            for (Object a : pythonArgs(m)) checkZeroDiv(a);
        }
    }

    // =========================================================================
    // Built depth (balanced-binary rule per spec D3)
    // =========================================================================

    @SuppressWarnings("unchecked")
    static int treeDepth(Object node) {
        if (!(node instanceof Map)) return 0;
        Map<String, Object> m = (Map<String, Object>) node;

        if (m.containsKey("and") || m.containsKey("or")) {
            String key = m.containsKey("and") ? "and" : "or";
            List<Object> children = (List<Object>) m.get(key);
            return balancedDepth(children);
        }
        if (m.containsKey("not")) {
            return 1 + treeDepth(m.get("not"));
        }
        if (m.containsKey("cmp")) {
            return 1 + Math.max(treeDepth(m.get("left")), treeDepth(m.get("right")));
        }
        if (m.containsKey("arith")) {
            return 1 + Math.max(treeDepth(m.get("left")), treeDepth(m.get("right")));
        }
        if (m.containsKey("fn")) {
            List<Object> args = (List<Object>) m.get("args");
            if (args == null || args.isEmpty()) return 1;
            return 1 + args.stream().mapToInt(ConditionParser::treeDepth).max().orElse(0);
        }
        if (m.containsKey("mret")) {
            List<Object> pairs = (List<Object>) m.get("mret");
            if (pairs == null || pairs.isEmpty()) return 1;
            return 1 + pairs.stream()
                    .mapToInt(p -> treeDepth(((List<?>) p).get(1)))
                    .max().orElse(0);
        }
        if (m.containsKey("python")) {
            // 1 + max(1, arg depths): FWE counts the call as one level above its leaf params
            return 1 + Math.max(1, pythonArgs(m).stream()
                    .mapToInt(ConditionParser::treeDepth).max().orElse(0));
        }
        // Leaf: signal, const, window, name_literal
        return 1;
    }

    private static int balancedDepth(List<Object> children) {
        int n = children.size();
        if (n == 0) return 0;
        if (n == 1) return treeDepth(children.get(0));
        int half = (n + 1) / 2; // ceil(n/2)
        return 1 + Math.max(
                balancedDepth(children.subList(0, half)),
                balancedDepth(children.subList(half, n)));
    }

    // =========================================================================
    // Utility
    // =========================================================================

    private static Set<String> setOf(String... values) {
        Set<String> s = new HashSet<>(Arrays.asList(values));
        return Collections.unmodifiableSet(s);
    }
}
