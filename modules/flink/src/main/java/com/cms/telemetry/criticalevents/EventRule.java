// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.cms.telemetry.ConditionAst;

import java.util.List;

/**
 * A validated event rule (spec D2, D10, D12). Built only by {@link EventRuleValidator#validate}. Plain data; the
 * fields are filled by the validator (T2.1).
 *
 * <p>A row without {@code forms[]} yields exactly one form named {@link #DEFAULT_FORM} from its top-level
 * {@code condition}/{@code any_of[]}, {@code clear} and {@code inputs[]}. A row with {@code forms[]} yields its forms
 * in the row's preference order.
 *
 * <p>Not serializable on purpose: rules are loaded on the task manager by {@link RuleSource} and are never put in
 * Flink state (state keys on {@code eventId} and {@code ruleVersion} only).
 */
public final class EventRule {

    public static final String DEFAULT_FORM = "default";
    public static final String RULE_TYPE_CONDITION = "condition";

    public final String eventId;
    public final int ruleVersion;
    public final String alertCode;
    public final String severityHint;
    public final String ruleType;
    /** Never empty. Preference order. */
    public final List<Form> forms;
    /**
     * {@code requires_engine}: the rule needs a combustion engine. Gate as {@code EventCatalogEvaluator} does today
     * ({@code requiresEngine}, {@code NO_ENGINE_FUEL_TYPES}): skipped on a car whose registry fuel type, trimmed and
     * lower-cased, is {@code electric}, {@code ev} or {@code bev}; a car whose fuel type is unknown runs it.
     */
    public final boolean requiresEngine;
    public final boolean enabled;

    public EventRule(String eventId, int ruleVersion, String alertCode, String severityHint, String ruleType,
                     List<Form> forms, boolean requiresEngine, boolean enabled) {
        this.eventId = eventId;
        this.ruleVersion = ruleVersion;
        this.alertCode = alertCode;
        this.severityHint = severityHint;
        this.ruleType = ruleType;
        this.forms = List.copyOf(forms);
        this.requiresEngine = requiresEngine;
        this.enabled = enabled;
    }

    /** One alternative definition of the event (spec D12). */
    public static final class Form {
        public final String name;
        /** Labelled terms; any TRUE term matches. A single top-level {@code condition} is one term with label null. */
        public final List<Term> terms;
        public final Clear clear;
        public final List<Input> inputs;

        public Form(String name, List<Term> terms, Clear clear, List<Input> inputs) {
            this.name = name;
            this.terms = List.copyOf(terms);
            this.clear = clear;
            this.inputs = List.copyOf(inputs);
        }
    }

    /** One {@code any_of[]} entry (or the single top-level condition). */
    public static final class Term {
        /** e.g. "FL"; null for a single top-level condition. Recorded as the episode's matched label. */
        public final String label;
        public final String conditionText;
        public final ConditionAst ast;

        public Term(String label, String conditionText, ConditionAst ast) {
            this.label = label;
            this.conditionText = conditionText;
            this.ast = ast;
        }
    }

    /** {@code clear}: the condition must hold for {@code holdMs} of car time; {@code maxOpenMs} expires the episode. */
    public static final class Clear {
        public final String conditionText;
        public final ConditionAst ast;
        public final long holdMs;
        public final long maxOpenMs;

        public Clear(String conditionText, ConditionAst ast, long holdMs, long maxOpenMs) {
            this.conditionText = conditionText;
            this.ast = ast;
            this.holdMs = holdMs;
            this.maxOpenMs = maxOpenMs;
        }
    }

    /**
     * One {@code inputs[]} entry. Every signal ID used in a form's terms or clear must be declared here
     * ({@code EVENT_RULE_INPUT_UNDECLARED} otherwise).
     */
    public static final class Input {
        public final int signalId;
        /** Unit the thresholds assume, CMS notation as written in the row. */
        public final String unit;
        public final long maxIntervalMs;
        public final double validMin;
        public final double validMax;

        public Input(int signalId, String unit, long maxIntervalMs, double validMin, double validMax) {
            this.signalId = signalId;
            this.unit = unit;
            this.maxIntervalMs = maxIntervalMs;
            this.validMin = validMin;
            this.validMax = validMax;
        }

        /** Inclusive on both bounds: {@code validMin <= v <= validMax}; NaN and infinities are invalid. */
        public boolean isValid(double v) {
            return !Double.isNaN(v) && !Double.isInfinite(v) && v >= validMin && v <= validMax;
        }
    }
}
