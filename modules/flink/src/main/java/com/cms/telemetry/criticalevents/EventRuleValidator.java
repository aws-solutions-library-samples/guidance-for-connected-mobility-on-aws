// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.cms.telemetry.ConditionAst;
import com.cms.telemetry.ConditionParser;
import com.fasterxml.jackson.databind.JsonNode;

import java.util.*;

/**
 * Parses and validates one {@code cms-{stage}-critical-event-rules} row (spec D2, D12, S1). Pure; implemented by T2.1.
 *
 * <p>Row JSON (DynamoDB item already converted to plain JSON by {@link EventRuleSource}), snake_case:
 * {@code event_id}, {@code kind} ("event"), {@code rule_version} (int), {@code alert_code}, {@code severity_hint},
 * {@code rule_type} ("condition" only in stage 1), {@code enabled} (bool), {@code requires_engine} (optional bool,
 * default false; the fuel gate as today, see {@link EventRule#requiresEngine}), and
 * either {@code forms[]} or the top-level {@code condition} | {@code any_of[]} ({@code {label, condition}}),
 * {@code clear} ({@code condition}, {@code hold_ms}, {@code max_open_ms}) and {@code inputs[]} ({@code signal_id},
 * {@code unit}, {@code max_interval_ms}, {@code valid_min}, {@code valid_max}). Each {@code forms[]} entry has a
 * unique {@code name} and its own {@code condition} | {@code any_of[]}, {@code clear} and {@code inputs[]}.
 *
 * <p>Checks, in this order (first failure wins):
 * <ol>
 *   <li>catalog empty → {@link #EVENT_RULE_CATALOG_EMPTY} for every row (ConditionParser skips its ID check on an
 *       empty ID set, {@code ConditionParser.java:128-131}, so this is the fail-closed guard);</li>
 *   <li>top-level required fields: {@code event_id}, {@code rule_version}, {@code alert_code} (non-blank),
 *       {@code severity_hint}, {@code enabled} → {@link #EVENT_RULE_FIELD_MISSING}; {@code kind != "event"} →
 *       {@link #EVENT_RULE_KIND_INVALID}; {@code rule_type != "condition"} →
 *       {@link #EVENT_RULE_TYPE_UNSUPPORTED}; (note: form-block required fields — inputs, any_of/condition, clear
 *       — are checked inside {@code validateFormBlock}, after kind and rule_type);</li>
 *   <li>forms shape: {@code forms[]} together with any top-level {@code condition}/{@code any_of}/{@code clear}/
 *       {@code inputs}, an empty {@code forms[]}, a repeated or blank {@code name}, or both {@code condition} and
 *       {@code any_of} in one form → {@link #EVENT_RULE_FORMS_INVALID};</li>
 *   <li>each condition (terms and clear) parsed with {@code ConditionParser.parse(text, Set.of(), Set.of(),
 *       catalog.ids())}; a parse error returns the parser's code (e.g. {@code CONDITION_SIGNAL_UNKNOWN});</li>
 *   <li>a tree node the engine doesn't evaluate ({@code mret} / {@code MULTI_RISING_EDGE_TRIGGER},
 *       {@code name_literal}) → {@link #EVENT_RULE_NODE_UNSUPPORTED};</li>
 *   <li>every signal ID used in terms or clear must be in the form's {@code inputs[]} →
 *       {@link #EVENT_RULE_INPUT_UNDECLARED};</li>
 *   <li>units: catalog unit of each input missing ({@link UnitNotation#normalise} null) →
 *       {@link #EVENT_RULE_UNIT_MISSING}; rule unit normalised differs from catalog unit normalised →
 *       {@link #EVENT_RULE_UNIT_MISMATCH}. A rule unit that is itself missing is a mismatch.</li>
 * </ol>
 * Form-block required-field checks inside steps 2–7 (inputs, any_of, clear): an empty {@code any_of: []}, a
 * {@code hold_ms} or {@code max_open_ms} ≤ 0, a {@code max_interval_ms} ≤ 0, a {@code valid_min > valid_max}, or
 * duplicate term labels all return {@link #EVENT_RULE_FIELD_MISSING}. Javadoc order matches code order: form-block
 * checks run after kind/rule_type. Inside a {@code forms[]} row any failure of steps 4-7 returns
 * {@link #EVENT_RULE_FORMS_INVALID} with {@link Result#detailCode} set to the step's own code and the message
 * naming the form.
 */
public final class EventRuleValidator {
    public static final String EVENT_RULE_CATALOG_EMPTY    = "EVENT_RULE_CATALOG_EMPTY";
    public static final String EVENT_RULE_FIELD_MISSING    = "EVENT_RULE_FIELD_MISSING";
    public static final String EVENT_RULE_KIND_INVALID     = "EVENT_RULE_KIND_INVALID";
    public static final String EVENT_RULE_TYPE_UNSUPPORTED = "EVENT_RULE_TYPE_UNSUPPORTED";
    public static final String EVENT_RULE_FORMS_INVALID    = "EVENT_RULE_FORMS_INVALID";
    public static final String EVENT_RULE_NODE_UNSUPPORTED = "EVENT_RULE_NODE_UNSUPPORTED";
    public static final String EVENT_RULE_INPUT_UNDECLARED = "EVENT_RULE_INPUT_UNDECLARED";
    public static final String EVENT_RULE_UNIT_MISSING     = "EVENT_RULE_UNIT_MISSING";
    public static final String EVENT_RULE_UNIT_MISMATCH    = "EVENT_RULE_UNIT_MISMATCH";

    private EventRuleValidator() {}

    public static Result validate(JsonNode row, SignalCatalog catalog) {
        // Step 1: fail-closed on empty catalog
        if (catalog.isEmpty()) {
            String id = row.path("event_id").isTextual() ? row.path("event_id").asText() : null;
            return Result.error(id, EVENT_RULE_CATALOG_EMPTY, null, "Signal catalog is empty");
        }

        // Step 2: required top-level fields
        if (!row.path("event_id").isTextual() || row.path("event_id").asText().isEmpty())
            return Result.error(null, EVENT_RULE_FIELD_MISSING, null, "missing event_id");
        String eventId = row.get("event_id").asText();

        if (!row.path("rule_version").isIntegralNumber())
            return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "missing rule_version");
        int ruleVersion = row.get("rule_version").asInt();

        if (!row.path("alert_code").isTextual())
            return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "missing alert_code");
        String alertCode = row.get("alert_code").asText();
        if (alertCode.isEmpty())
            return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "alert_code is blank");

        if (!row.path("severity_hint").isTextual())
            return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "missing severity_hint");
        String severityHint = row.get("severity_hint").asText();

        if (!row.path("enabled").isBoolean())
            return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "missing enabled");
        boolean enabled = row.get("enabled").asBoolean();

        if (!row.path("kind").isTextual())
            return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "missing kind");
        if (!"event".equals(row.get("kind").asText()))
            return Result.error(eventId, EVENT_RULE_KIND_INVALID, null, "kind must be 'event'");

        if (!row.path("rule_type").isTextual())
            return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "missing rule_type");
        String ruleType = row.get("rule_type").asText();
        if (!EventRule.RULE_TYPE_CONDITION.equals(ruleType))
            return Result.error(eventId, EVENT_RULE_TYPE_UNSUPPORTED, null, "rule_type not supported: " + ruleType);

        boolean requiresEngine = false;
        if (row.has("requires_engine")) {
            if (!row.get("requires_engine").isBoolean())
                return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "requires_engine must be boolean");
            requiresEngine = row.get("requires_engine").asBoolean();
        }

        // Step 3: forms shape
        boolean hasForms = row.has("forms");
        List<EventRule.Form> forms = new ArrayList<>();

        if (hasForms) {
            if (row.has("condition") || row.has("any_of") || row.has("clear") || row.has("inputs"))
                return Result.error(eventId, EVENT_RULE_FORMS_INVALID, null,
                        "forms[] cannot coexist with top-level condition/any_of/clear/inputs");

            JsonNode formsNode = row.get("forms");
            if (!formsNode.isArray() || formsNode.size() == 0)
                return Result.error(eventId, EVENT_RULE_FORMS_INVALID, null, "forms[] must be non-empty");

            Set<String> seenNames = new LinkedHashSet<>();
            for (JsonNode fn : formsNode) {
                if (!fn.path("name").isTextual() || fn.get("name").asText().isEmpty())
                    return Result.error(eventId, EVENT_RULE_FORMS_INVALID, null, "form name blank or missing");
                if (!seenNames.add(fn.get("name").asText()))
                    return Result.error(eventId, EVENT_RULE_FORMS_INVALID, null,
                            "duplicate form name: " + fn.get("name").asText());
                if (fn.has("condition") && fn.has("any_of"))
                    return Result.error(eventId, EVENT_RULE_FORMS_INVALID, null,
                            "form '" + fn.get("name").asText() + "' has both condition and any_of");
            }

            for (JsonNode fn : formsNode) {
                String formName = fn.get("name").asText();
                Result fr = validateFormBlock(eventId, formName, fn, catalog);
                if (!fr.isOk())
                    return Result.error(eventId, EVENT_RULE_FORMS_INVALID, fr.errorCode,
                            "form '" + formName + "': " + fr.errorMessage);
                forms.add(fr.rule.forms.get(0));
            }
        } else {
            if (row.has("condition") && row.has("any_of"))
                return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "both condition and any_of present");
            Result fr = validateFormBlock(eventId, EventRule.DEFAULT_FORM, row, catalog);
            if (!fr.isOk()) return fr;
            forms = fr.rule.forms;
        }

        return Result.ok(new EventRule(eventId, ruleVersion, alertCode, severityHint,
                ruleType, forms, requiresEngine, enabled));
    }

    // ── form-block validation (steps 2-inputs + 4-7) ─────────────────────────

    private static Result validateFormBlock(String eventId, String formName,
                                             JsonNode node, SignalCatalog catalog) {
        // Parse inputs[]
        JsonNode inputsNode = node.path("inputs");
        if (!inputsNode.isArray())
            return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "missing inputs[]");

        List<EventRule.Input> inputs = new ArrayList<>();
        Set<Integer> declaredIds = new HashSet<>();
        for (JsonNode inp : inputsNode) {
            if (!inp.path("signal_id").isIntegralNumber())
                return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "input missing signal_id");
            if (!inp.has("unit"))
                return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "input missing unit");
            if (!inp.path("max_interval_ms").isNumber())
                return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "input missing max_interval_ms");
            if (!inp.path("valid_min").isNumber())
                return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "input missing valid_min");
            if (!inp.path("valid_max").isNumber())
                return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "input missing valid_max");
            int sid = inp.get("signal_id").asInt();
            String unit = inp.get("unit").asText();
            long maxIntervalMs = inp.get("max_interval_ms").asLong();
            if (maxIntervalMs <= 0)
                return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "input max_interval_ms must be > 0");
            double vmin = inp.get("valid_min").asDouble();
            double vmax = inp.get("valid_max").asDouble();
            if (vmin > vmax)
                return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null,
                        "input valid_min > valid_max for signal " + sid);
            inputs.add(new EventRule.Input(sid, unit, maxIntervalMs, vmin, vmax));
            declaredIds.add(sid);
        }

        // Build term list
        List<String[]> termEntries = new ArrayList<>(); // [label (may be null), condText]
        if (node.has("any_of") && node.get("any_of").isArray()) {
            if (node.get("any_of").size() == 0)
                return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "any_of is empty");
            for (JsonNode term : node.get("any_of")) {
                if (!term.path("condition").isTextual())
                    return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "term missing condition");
                String lbl = term.path("label").isTextual() ? term.get("label").asText() : null;
                termEntries.add(new String[]{lbl, term.get("condition").asText()});
            }
        } else if (node.has("condition")) {
            termEntries.add(new String[]{null, node.get("condition").asText()});
        } else {
            return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "missing condition or any_of");
        }

        // Parse clear
        JsonNode clearNode = node.path("clear");
        if (!clearNode.isObject())
            return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "missing clear");
        if (!clearNode.path("condition").isTextual())
            return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "clear missing condition");
        if (!clearNode.path("hold_ms").isNumber())
            return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "clear missing hold_ms");
        if (!clearNode.path("max_open_ms").isNumber())
            return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "clear missing max_open_ms");
        String clearCondText = clearNode.get("condition").asText();
        long holdMs = clearNode.get("hold_ms").asLong();
        long maxOpenMs = clearNode.get("max_open_ms").asLong();
        if (holdMs <= 0)
            return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "clear hold_ms must be > 0");
        if (maxOpenMs <= 0)
            return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null, "clear max_open_ms must be > 0");

        // Step 4: parse conditions
        List<ConditionAst> termAsts = new ArrayList<>(termEntries.size());
        // Check for duplicate non-null labels before parsing
        {
            Set<String> seenLabels = new HashSet<>();
            for (String[] e : termEntries) {
                if (e[0] != null && !seenLabels.add(e[0]))
                    return Result.error(eventId, EVENT_RULE_FIELD_MISSING, null,
                            "duplicate term label: " + e[0]);
            }
        }
        for (String[] e : termEntries) {
            ConditionAst ast = ConditionParser.parse(e[1], Set.of(), Set.of(), catalog.ids());
            if (ast.isError()) return Result.error(eventId, ast.errorCode(), null, ast.errorMessage());
            termAsts.add(ast);
        }
        ConditionAst clearAst = ConditionParser.parse(clearCondText, Set.of(), Set.of(), catalog.ids());
        if (clearAst.isError()) return Result.error(eventId, clearAst.errorCode(), null, clearAst.errorMessage());

        // Step 5: unsupported nodes
        for (ConditionAst ast : termAsts) {
            String bad = findUnsupportedNode(ast.tree());
            if (bad != null) return Result.error(eventId, EVENT_RULE_NODE_UNSUPPORTED, null, "unsupported node: " + bad);
        }
        {
            String bad = findUnsupportedNode(clearAst.tree());
            if (bad != null) return Result.error(eventId, EVENT_RULE_NODE_UNSUPPORTED, null, "unsupported node: " + bad);
        }

        // Step 6: undeclared inputs
        Set<Integer> usedIds = new HashSet<>();
        for (ConditionAst ast : termAsts) usedIds.addAll(ast.signalIds());
        usedIds.addAll(clearAst.signalIds());
        for (int usedId : usedIds) {
            if (!declaredIds.contains(usedId))
                return Result.error(eventId, EVENT_RULE_INPUT_UNDECLARED, null, "signal " + usedId + " not in inputs");
        }

        // Step 7: unit checks
        for (EventRule.Input inp : inputs) {
            String normalCatalog = UnitNotation.normalise(catalog.unitOf(inp.signalId));
            if (normalCatalog == null)
                return Result.error(eventId, EVENT_RULE_UNIT_MISSING, null,
                        "signal " + inp.signalId + " has no measurable unit in catalog");
            String normalRule = UnitNotation.normalise(inp.unit);
            if (normalRule == null || !normalCatalog.equals(normalRule))
                return Result.error(eventId, EVENT_RULE_UNIT_MISMATCH, null,
                        "unit mismatch for signal " + inp.signalId + ": rule=" + inp.unit
                                + " catalog=" + catalog.unitOf(inp.signalId));
        }

        // Build the form
        List<EventRule.Term> terms = new ArrayList<>(termEntries.size());
        for (int i = 0; i < termEntries.size(); i++)
            terms.add(new EventRule.Term(termEntries.get(i)[0], termEntries.get(i)[1], termAsts.get(i)));
        EventRule.Clear clear = new EventRule.Clear(clearCondText, clearAst, holdMs, maxOpenMs);
        EventRule.Form form = new EventRule.Form(formName, terms, clear, inputs);

        // Wrap in a stub EventRule so the caller can extract the form
        EventRule stub = new EventRule(eventId, 0, "", "", "", List.of(form), false, false);
        return Result.ok(stub);
    }

    @SuppressWarnings("unchecked")
    private static String findUnsupportedNode(Object tree) {
        if (!(tree instanceof Map)) return null;
        Map<String, Object> m = (Map<String, Object>) tree;
        if (m.containsKey("mret")) return "mret";
        if (m.containsKey("name_literal")) return "name_literal";
        for (Object v : m.values()) {
            if (v instanceof Map) {
                String bad = findUnsupportedNode(v);
                if (bad != null) return bad;
            } else if (v instanceof List) {
                for (Object item : (List<?>) v) {
                    if (item instanceof Map) {
                        String bad = findUnsupportedNode(item);
                        if (bad != null) return bad;
                    } else if (item instanceof List) {
                        for (Object sub : (List<?>) item) {
                            if (sub instanceof Map) {
                                String bad = findUnsupportedNode(sub);
                                if (bad != null) return bad;
                            }
                        }
                    }
                }
            }
        }
        return null;
    }

    /** Either a rule or an error. {@link #eventId} is set whenever the row carried a readable {@code event_id}. */
    public static final class Result {
        public final EventRule rule;
        public final String eventId;
        public final String errorCode;
        public final String detailCode;
        public final String errorMessage;

        private Result(EventRule rule, String eventId, String errorCode, String detailCode, String errorMessage) {
            this.rule = rule;
            this.eventId = eventId;
            this.errorCode = errorCode;
            this.detailCode = detailCode;
            this.errorMessage = errorMessage;
        }

        public static Result ok(EventRule rule) {
            return new Result(rule, rule.eventId, null, null, null);
        }

        public static Result error(String eventId, String code, String detailCode, String message) {
            return new Result(null, eventId, code, detailCode, message);
        }

        public boolean isOk() {
            return rule != null;
        }
    }
}
