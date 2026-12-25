// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.cms.telemetry.ConditionAst;
import com.fasterxml.jackson.databind.JsonNode;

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
    /** Stage 2a: the form's condition must stay TRUE for {@link Form#holdMs} of car time ({@link HoldTracker}). */
    public static final String RULE_TYPE_HOLD = "hold";
    /**
     * Stage 2b: the car's last reading had the form's condition TRUE, then nothing from the car for
     * {@link Form#absenceMs} ({@link AbsenceTracker}). Single condition, no {@code forms[]} or {@code any_of}.
     */
    public static final String RULE_TYPE_ABSENCE = "absence";

    public static final String POWERTRAIN_ICE = "ICE";
    public static final String POWERTRAIN_HYBRID = "HYBRID";
    public static final String POWERTRAIN_EV = "EV";
    /** What {@code requires_engine: true} on a row without {@code powertrains} loads as. */
    public static final List<String> ENGINE_POWERTRAINS = List.of(POWERTRAIN_ICE, POWERTRAIN_HYBRID);

    public final String eventId;
    public final int ruleVersion;
    public final String alertCode;
    public final String severityHint;
    /** {@link #RULE_TYPE_CONDITION}, {@link #RULE_TYPE_HOLD} or {@link #RULE_TYPE_ABSENCE}. */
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
    /**
     * Stage 2 powertrain gate (D5): any of {@code ICE}, {@code HYBRID}, {@code EV}; empty = all powertrains.
     * {@code requires_engine: true} on a row without {@code powertrains} loads as {@link #ENGINE_POWERTRAINS}.
     */
    public final List<String> powertrains;
    /** Group key template (D4), e.g. {@code tire:{label}}; null when the row has no {@code alert_group}. */
    public final String alertGroup;
    /** {@code outside_known_places} (default false): only open the episode outside a known place. */
    public final boolean outsideKnownPlaces;
    /** {@code car_form} (2b): stored as written, never compiled in 2a. Null when absent. */
    public final JsonNode carForm;
    /**
     * {@code once_per_onset_of} (2b, security g6 c1 W1): a {@code bool} input signal ID; the rows of one
     * {@code alert_group} that name it notify once per onset of that latch ({@link OnsetTracker}). -1 when absent.
     * The enabled rows sharing an onset key must agree on {@code severity_hint} and {@code clear.max_open_ms}
     * (security g6 c2 W1): otherwise the key's suppression is off (the field is kept so its tracker still updates and
     * resets, security g6 c3 W1) and every enabled row of the key is counted in
     * {@code EventRulesRefused} ({@link RuleSource.Snapshot#checkOnsets}).
     */
    public final int oncePerOnsetOf;

    /** Stage 1 constructor: {@code requiresEngine} maps to {@link #ENGINE_POWERTRAINS}; no stage 2 fields. */
    public EventRule(String eventId, int ruleVersion, String alertCode, String severityHint, String ruleType,
                     List<Form> forms, boolean requiresEngine, boolean enabled) {
        this(eventId, ruleVersion, alertCode, severityHint, ruleType, forms, requiresEngine, enabled,
                requiresEngine ? ENGINE_POWERTRAINS : List.of(), null, false, null);
    }

    public EventRule(String eventId, int ruleVersion, String alertCode, String severityHint, String ruleType,
                     List<Form> forms, boolean requiresEngine, boolean enabled, List<String> powertrains,
                     String alertGroup, boolean outsideKnownPlaces, JsonNode carForm) {
        this(eventId, ruleVersion, alertCode, severityHint, ruleType, forms, requiresEngine, enabled, powertrains,
                alertGroup, outsideKnownPlaces, carForm, -1);
    }

    public EventRule(String eventId, int ruleVersion, String alertCode, String severityHint, String ruleType,
                     List<Form> forms, boolean requiresEngine, boolean enabled, List<String> powertrains,
                     String alertGroup, boolean outsideKnownPlaces, JsonNode carForm, int oncePerOnsetOf) {
        this.oncePerOnsetOf = oncePerOnsetOf;
        this.eventId = eventId;
        this.ruleVersion = ruleVersion;
        this.alertCode = alertCode;
        this.severityHint = severityHint;
        this.ruleType = ruleType;
        this.forms = List.copyOf(forms);
        this.requiresEngine = requiresEngine;
        this.enabled = enabled;
        this.powertrains = List.copyOf(powertrains);
        this.alertGroup = alertGroup;
        this.outsideKnownPlaces = outsideKnownPlaces;
        this.carForm = carForm;
    }

    /** One alternative definition of the event (spec D12). */
    public static final class Form {
        public final String name;
        /** Labelled terms; any TRUE term matches. A single top-level {@code condition} is one term with label null. */
        public final List<Term> terms;
        public final Clear clear;
        public final List<Input> inputs;
        /** {@code hold_ms} of a {@code hold} rule's form (> 0); 0 for a {@code condition} rule. */
        public final long holdMs;
        /** {@code absence_ms} of an {@code absence} rule (1000..600000); 0 for any other rule type. */
        public final long absenceMs;

        public Form(String name, List<Term> terms, Clear clear, List<Input> inputs) {
            this(name, terms, clear, inputs, 0L, 0L);
        }

        public Form(String name, List<Term> terms, Clear clear, List<Input> inputs, long holdMs) {
            this(name, terms, clear, inputs, holdMs, 0L);
        }

        public Form(String name, List<Term> terms, Clear clear, List<Input> inputs, long holdMs, long absenceMs) {
            this.name = name;
            this.terms = List.copyOf(terms);
            this.clear = clear;
            this.inputs = List.copyOf(inputs);
            this.holdMs = holdMs;
            this.absenceMs = absenceMs;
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
