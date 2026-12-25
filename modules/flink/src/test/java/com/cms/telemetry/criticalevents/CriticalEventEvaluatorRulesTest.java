// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.junit.Test;

import java.util.ArrayList;
import java.util.List;

import static org.junit.Assert.*;

/**
 * Red-phase tests for EventRuleValidator (and UnitNotation) against stage 1 rules and
 * deliberately invalid rows. Every test fails with UnsupportedOperationException: stub: T2.1
 * until T2.1 is implemented.
 */
public class CriticalEventEvaluatorRulesTest {

    // ── Stage 1 rules validate ────────────────────────────────────────────────

    @Test
    public void stage1_allThreeRowsValidate() {
        SignalCatalog cat = TestCatalog.catalog();
        for (com.fasterxml.jackson.databind.JsonNode row : TestCatalog.stage1Rows()) {
            EventRuleValidator.Result r = EventRuleValidator.validate(row, cat);
            assertTrue("refused: " + row.path("event_id").asText() + " " + r.errorCode, r.isOk());
        }
    }

    @Test
    public void stage1_fastLeak_has4LabelledTerms_FL_FR_RL_RR() {
        SignalCatalog cat = TestCatalog.catalog();
        EventRuleValidator.Result r = EventRuleValidator.validate(
                TestCatalog.row(TestCatalog.EVT_FAST_LEAK), cat);
        assertTrue(r.isOk());
        assertEquals(1, r.rule.forms.size());
        EventRule.Form form = r.rule.forms.get(0);
        assertEquals(EventRule.DEFAULT_FORM, form.name);
        assertEquals(4, form.terms.size());
        assertEquals("FL", form.terms.get(0).label);
        assertEquals("FR", form.terms.get(1).label);
        assertEquals("RL", form.terms.get(2).label);
        assertEquals("RR", form.terms.get(3).label);
    }

    @Test
    public void stage1_tireOverheat_formsOrder_perWheel_then_carWide() {
        SignalCatalog cat = TestCatalog.catalog();
        EventRuleValidator.Result r = EventRuleValidator.validate(
                TestCatalog.row(TestCatalog.EVT_TIRE_OVERHEAT), cat);
        assertTrue(r.isOk());
        List<EventRule.Form> forms = r.rule.forms;
        assertEquals(2, forms.size());
        assertEquals("per_wheel", forms.get(0).name);
        assertEquals("car_wide", forms.get(1).name);
    }

    @Test
    public void stage1_overheat_and_fastLeak_formIsDefault() {
        SignalCatalog cat = TestCatalog.catalog();
        for (String id : List.of(TestCatalog.EVT_FAST_LEAK, TestCatalog.EVT_OVERHEAT)) {
            EventRuleValidator.Result r = EventRuleValidator.validate(TestCatalog.row(id), cat);
            assertTrue(r.isOk());
            assertEquals(1, r.rule.forms.size());
            assertEquals(EventRule.DEFAULT_FORM, r.rule.forms.get(0).name);
        }
    }

    // ── Empty catalog → EVENT_RULE_CATALOG_EMPTY ──────────────────────────────

    @Test
    public void emptyCatalog_refusesEveryRow() {
        SignalCatalog empty = SignalCatalog.of(List.of());
        for (com.fasterxml.jackson.databind.JsonNode row : TestCatalog.stage1Rows()) {
            EventRuleValidator.Result r = EventRuleValidator.validate(row, empty);
            assertFalse(r.isOk());
            assertEquals("EVENT_RULE_CATALOG_EMPTY", r.errorCode);
        }
    }

    // ── Unknown signal ID → CONDITION_SIGNAL_UNKNOWN ─────────────────────────

    @Test
    public void unknownSignalId_conditionSignalUnknown() {
        SignalCatalog cat = TestCatalog.catalog();
        // must-pass: original fast-leak row validates
        assertTrue(EventRuleValidator.validate(TestCatalog.row(TestCatalog.EVT_FAST_LEAK), cat).isOk());

        // bad row: condition references signal ID 9999 not in catalog
        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        bad.putObject("any_of"); // replace any_of with a single unknown signal
        ((ObjectNode) bad).remove("any_of");
        bad.put("condition", "signal(9999) > 10");
        // also add input declaration for 9999 so we don't hit INPUT_UNDECLARED first
        ArrayNode inputs = bad.withArray("inputs");
        inputs.removeAll();
        ObjectNode inp = inputs.addObject();
        inp.put("signal_id", 9999); inp.put("unit", "PSI");
        inp.put("max_interval_ms", 30000); inp.put("valid_min", 1); inp.put("valid_max", 80);

        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertEquals("CONDITION_SIGNAL_UNKNOWN", r.errorCode);
    }

    // ── Unit checks ───────────────────────────────────────────────────────────

    @Test
    public void units_psiRule_on_kpaInput_mismatch() {
        // signal 900 has unit "kPa"; rule specifies "PSI" → MISMATCH
        SignalCatalog cat = TestCatalog.catalog();
        // must-pass: fast-leak row (PSI on PSI) validates
        assertTrue(EventRuleValidator.validate(TestCatalog.row(TestCatalog.EVT_FAST_LEAK), cat).isOk());

        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        bad.put("condition", "signal(900) > 10");
        ((ObjectNode) bad).remove("any_of");
        ArrayNode inputs = bad.withArray("inputs");
        inputs.removeAll();
        ObjectNode inp = inputs.addObject();
        inp.put("signal_id", 900); inp.put("unit", "PSI"); // rule unit PSI, catalog unit kPa
        inp.put("max_interval_ms", 30000); inp.put("valid_min", 0); inp.put("valid_max", 1000);
        // fix clear to reference only 900 so INPUT_UNDECLARED doesn't fire before UNIT_MISMATCH
        ((ObjectNode) bad.get("clear")).put("condition", "signal(900) > 10");

        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertEquals("EVENT_RULE_UNIT_MISMATCH", r.errorCode);
    }

    @Test
    public void units_psiRule_on_unitlessOrBool_missing() {
        SignalCatalog cat = TestCatalog.catalog();

        // signal 901 (unit="") and 902 (unit="bool") → catalog unit is "no unit" → EVENT_RULE_UNIT_MISSING
        for (int sigId : new int[]{901, 902}) {
            ObjectNode bad = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
            bad.put("condition", "signal(" + sigId + ") > 10");
            ((ObjectNode) bad).remove("any_of");
            ArrayNode inputs = bad.withArray("inputs");
            inputs.removeAll();
            ObjectNode inp = inputs.addObject();
            inp.put("signal_id", sigId); inp.put("unit", "PSI");
            inp.put("max_interval_ms", 30000); inp.put("valid_min", 0); inp.put("valid_max", 1000);
            // fix clear to reference only sigId so INPUT_UNDECLARED doesn't fire before UNIT_MISSING
            ((ObjectNode) bad.get("clear")).put("condition", "signal(" + sigId + ") > 10");
            EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
            assertFalse("sigId=" + sigId, r.isOk());
            assertEquals("EVENT_RULE_UNIT_MISSING", r.errorCode);
        }
    }

    @Test
    public void units_emptyRuleUnit_on_psiInput_mismatch() {
        // Rule unit "" on a PSI signal → rule unit normalises to null → mismatch
        SignalCatalog cat = TestCatalog.catalog();
        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        ((ObjectNode) bad).remove("any_of");
        bad.put("condition", "signal(196) > 10");
        ArrayNode inputs = bad.withArray("inputs");
        inputs.removeAll();
        ObjectNode inp = inputs.addObject();
        inp.put("signal_id", 196); inp.put("unit", ""); // rule unit empty, catalog PSI
        inp.put("max_interval_ms", 30000); inp.put("valid_min", 1); inp.put("valid_max", 80);
        // fix clear to reference only 196 so INPUT_UNDECLARED doesn't fire before UNIT_MISMATCH
        ((ObjectNode) bad.get("clear")).put("condition", "signal(196) >= 28");

        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertEquals("EVENT_RULE_UNIT_MISMATCH", r.errorCode);
    }

    @Test
    public void units_absentRuleUnit_fieldMissing() {
        // An input object with no "unit" key → EVENT_RULE_FIELD_MISSING (step 2: missing required field)
        SignalCatalog cat = TestCatalog.catalog();
        assertTrue(EventRuleValidator.validate(TestCatalog.row(TestCatalog.EVT_FAST_LEAK), cat).isOk());

        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        ((ObjectNode) bad).remove("any_of");
        bad.put("condition", "signal(196) > 28");
        ((ObjectNode) bad.get("clear")).put("condition", "signal(196) >= 28");
        ArrayNode inputs = bad.withArray("inputs");
        inputs.removeAll();
        ObjectNode inp = inputs.addObject();
        inp.put("signal_id", 196); // no "unit" key
        inp.put("max_interval_ms", 30000); inp.put("valid_min", 1); inp.put("valid_max", 80);

        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertEquals("EVENT_RULE_FIELD_MISSING", r.errorCode);
    }

    @Test
    public void units_catalogUnitNull_unitMissing() {
        // A catalog Entry with unit=null → EVENT_RULE_UNIT_MISSING even when rule specifies a unit
        List<SignalCatalog.Entry> entries = new ArrayList<>(TestCatalog.entries());
        entries.removeIf(e -> e.id == TestCatalog.P_FL);
        entries.add(new SignalCatalog.Entry(TestCatalog.P_FL, "tire_pressure_fl",
                List.of(), null, null, "Vehicle.Test.NullUnit"));
        SignalCatalog cat = SignalCatalog.of(entries);

        // must-pass control: same row validates against standard catalog
        assertTrue(EventRuleValidator.validate(TestCatalog.row(TestCatalog.EVT_FAST_LEAK),
                TestCatalog.catalog()).isOk());

        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        ((ObjectNode) bad).remove("any_of");
        bad.put("condition", "signal(196) > 28");
        ((ObjectNode) bad.get("clear")).put("condition", "signal(196) >= 28");
        ArrayNode inputs = bad.withArray("inputs");
        inputs.removeAll();
        ObjectNode inp = inputs.addObject();
        inp.put("signal_id", 196); inp.put("unit", "PSI");
        inp.put("max_interval_ms", 30000); inp.put("valid_min", 1); inp.put("valid_max", 80);

        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertEquals("EVENT_RULE_UNIT_MISSING", r.errorCode);
    }

    // ── UnitNotation ──────────────────────────────────────────────────────────

    @Test
    public void unitNotation_percentAndPercentSame() {
        // "%" and "percent" normalise to the same token
        assertEquals(UnitNotation.normalise("%"), UnitNotation.normalise("percent"));
        assertTrue(UnitNotation.sameUnit("%", "percent"));
        assertTrue(UnitNotation.sameUnit("percent", "%"));
    }

    @Test
    public void unitNotation_PSI_and_kPa_differ() {
        // PSI and kPa are both "themselves" → different tokens
        assertNotEquals(UnitNotation.normalise("PSI"), UnitNotation.normalise("kPa"));
        assertFalse(UnitNotation.sameUnit("PSI", "kPa"));
    }

    @Test
    public void unitNotation_degC_normalisesToCelsius() {
        assertEquals("Celsius", UnitNotation.normalise("°C"));
        assertTrue(UnitNotation.sameUnit("°C", "Celsius"));
    }

    @Test
    public void unitNotation_noUnit_cases() {
        // count, level, enum, "", null, whitespace → normalise to null
        assertNull(UnitNotation.normalise("count"));
        assertNull(UnitNotation.normalise("level"));
        assertNull(UnitNotation.normalise("enum"));
        assertNull(UnitNotation.normalise("bool"));
        assertNull(UnitNotation.normalise(""));
        assertNull(UnitNotation.normalise(null));
        assertNull(UnitNotation.normalise("  "));
        // sameUnit with any null → false
        assertFalse(UnitNotation.sameUnit("PSI", "count"));
        assertFalse(UnitNotation.sameUnit("count", "level"));
    }

    // ── rule_type unsupported ─────────────────────────────────────────────────

    @Test
    public void ruleType_sequence_unsupported() {
        SignalCatalog cat = TestCatalog.catalog();
        // must-pass: original row validates
        assertTrue(EventRuleValidator.validate(TestCatalog.row(TestCatalog.EVT_FAST_LEAK), cat).isOk());

        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        bad.put("rule_type", "sequence");
        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertEquals("EVENT_RULE_TYPE_UNSUPPORTED", r.errorCode);
    }

    // ── forms shape validation ────────────────────────────────────────────────

    @Test
    public void forms_plus_topLevelCondition_invalid() {
        SignalCatalog cat = TestCatalog.catalog();
        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_TIRE_OVERHEAT); // has forms[]
        bad.put("condition", "signal(196) > 10"); // also set top-level condition
        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertEquals("EVENT_RULE_FORMS_INVALID", r.errorCode);
    }

    @Test
    public void forms_repeatedName_invalid() {
        SignalCatalog cat = TestCatalog.catalog();
        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_TIRE_OVERHEAT); // forms: per_wheel, car_wide
        // rename second form to "per_wheel" (duplicate)
        ((ObjectNode) bad.withArray("forms").get(1)).put("name", "per_wheel");
        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertEquals("EVENT_RULE_FORMS_INVALID", r.errorCode);
    }

    @Test
    public void forms_emptyForms_invalid() {
        SignalCatalog cat = TestCatalog.catalog();
        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_TIRE_OVERHEAT);
        bad.withArray("forms").removeAll(); // empty forms[]
        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertEquals("EVENT_RULE_FORMS_INVALID", r.errorCode);
    }

    @Test
    public void forms_formInputUnitMismatch_formsInvalidWithDetailCode() {
        // A form whose input has a kPa signal but PSI rule unit →
        // outer code = EVENT_RULE_FORMS_INVALID, detailCode = EVENT_RULE_UNIT_MISMATCH
        SignalCatalog cat = TestCatalog.catalog();
        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_TIRE_OVERHEAT);
        // modify per_wheel form's first input to reference signal 900 (kPa) with rule unit PSI
        ArrayNode perWheelInputs = (ArrayNode) bad.withArray("forms").get(0).withArray("inputs");
        ((ObjectNode) perWheelInputs.get(0)).put("signal_id", 900);
        ((ObjectNode) perWheelInputs.get(0)).put("unit", "PSI");
        // fix the FL term condition and clear to reference 900 instead of 197 (original signal now gone
        // from inputs; without this fix INPUT_UNDECLARED fires before UNIT_MISMATCH)
        ((ObjectNode) bad.withArray("forms").get(0).withArray("any_of").get(0))
            .put("condition", "last_window_avg(signal(900), 60000) - prev_last_window_avg(signal(900), 60000) >= 10"
                + " AND last_window_avg(signal(900), 60000) >= 160"
                + " AND prev_last_window_avg(signal(196), 60000) - last_window_avg(signal(196), 60000) >= 1");
        ((ObjectNode) bad.withArray("forms").get(0).get("clear"))
            .put("condition", "signal(900) < 140 AND signal(200) < 140 AND signal(203) < 140 AND signal(206) < 140");
        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertEquals("EVENT_RULE_FORMS_INVALID", r.errorCode);
        assertEquals("EVENT_RULE_UNIT_MISMATCH", r.detailCode);
    }

    // ── INPUT_UNDECLARED ──────────────────────────────────────────────────────

    @Test
    public void conditionSignal_notInInputs_undeclared() {
        SignalCatalog cat = TestCatalog.catalog();
        // must-pass
        assertTrue(EventRuleValidator.validate(TestCatalog.row(TestCatalog.EVT_FAST_LEAK), cat).isOk());

        // remove first input from inputs[] so signal 196 is used in condition but not declared
        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        ArrayNode inputs = bad.withArray("inputs");
        inputs.remove(0); // remove P_FL input
        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertEquals("EVENT_RULE_INPUT_UNDECLARED", r.errorCode);
    }

    // ── NODE_UNSUPPORTED ──────────────────────────────────────────────────────

    @Test
    public void mret_condition_nodeUnsupported() {
        SignalCatalog cat = TestCatalog.catalog();
        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        ((ObjectNode) bad).remove("any_of");
        // A well-formed rising-edge expression (ConditionTreeBuilderTest shape) on two declared inputs, so the
        // parser accepts it and only the node check can refuse it.
        bad.put("condition", "multi_rising_edge_trigger('A', signal(196) > 0, 'B', signal(199) > 0)");
        assertFalse("control: the parser accepts the expression",
                com.cms.telemetry.ConditionParser.parse(bad.get("condition").asText(), java.util.Set.of(),
                        java.util.Set.of(), cat.ids()).isError());
        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertEquals("EVENT_RULE_NODE_UNSUPPORTED", r.errorCode);
    }

    // p481 review c1 W3: the cloud evaluator can't run a car-side python script, in the onset or the clear.
    @Test
    public void python_condition_nodeUnsupported() {
        SignalCatalog cat = TestCatalog.catalog();
        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        ((ObjectNode) bad).remove("any_of");
        bad.put("condition", "custom_function('python', 'scripts/a/', 'm', signal(196) > 0)");
        assertFalse("control: the parser accepts the expression",
                com.cms.telemetry.ConditionParser.parse(bad.get("condition").asText(), java.util.Set.of(),
                        java.util.Set.of(), cat.ids()).isError());
        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertEquals("EVENT_RULE_NODE_UNSUPPORTED", r.errorCode);
        assertTrue(r.toString(), String.valueOf(r.errorMessage).contains("python"));
    }

    @Test
    public void python_clear_nodeUnsupported() {
        SignalCatalog cat = TestCatalog.catalog();
        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        ((ObjectNode) bad.get("clear")).put("condition",
                "custom_function('python', 'scripts/a/', 'm', signal(196) > 0)");
        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertEquals("EVENT_RULE_NODE_UNSUPPORTED", r.errorCode);
        assertTrue(r.toString(), String.valueOf(r.errorMessage).contains("python"));
    }

    // ── FIELD_MISSING ─────────────────────────────────────────────────────────

    @Test
    public void missingEventId_fieldMissing() {
        SignalCatalog cat = TestCatalog.catalog();
        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        bad.remove("event_id");
        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertEquals("EVENT_RULE_FIELD_MISSING", r.errorCode);
    }

    @Test
    public void missingRuleVersion_fieldMissing() {
        SignalCatalog cat = TestCatalog.catalog();
        // must-pass: with rule_version present
        assertTrue(EventRuleValidator.validate(TestCatalog.row(TestCatalog.EVT_FAST_LEAK), cat).isOk());

        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        bad.remove("rule_version");
        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertEquals("EVENT_RULE_FIELD_MISSING", r.errorCode);
    }

    // ── KIND_INVALID ──────────────────────────────────────────────────────────

    @Test
    public void kind_dtc_kindInvalid() {
        SignalCatalog cat = TestCatalog.catalog();
        // must-pass: kind="event" validates
        assertTrue(EventRuleValidator.validate(TestCatalog.row(TestCatalog.EVT_FAST_LEAK), cat).isOk());

        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        bad.put("kind", "dtc");
        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertEquals("EVENT_RULE_KIND_INVALID", r.errorCode);
    }

    // ── VSS path in condition refused ─────────────────────────────────────────

    @Test
    public void condition_vssPath_refusedWithConditionCode() {
        // signal(Vehicle.Chassis.Axle...) is a VSS path, not a numeric ID; ConditionParser must refuse it
        // → any CONDITION_* error code (exact code is parser-implementation detail)
        SignalCatalog cat = TestCatalog.catalog();
        assertTrue(EventRuleValidator.validate(TestCatalog.row(TestCatalog.EVT_FAST_LEAK), cat).isOk());

        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        ((ObjectNode) bad).remove("any_of");
        bad.put("condition", "signal(Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure) < 20");
        // inputs and clear are unchanged from the fast-leak row; only the condition uses a VSS path

        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertTrue("expected CONDITION_* code, got: " + r.errorCode, r.errorCode.startsWith("CONDITION_"));
    }

    // ── Validator hardening: empty any_of, numeric bounds, blank alert_code, ──
    // ── duplicate labels (G2 review suggestion, now required)               ──

    @Test
    public void emptyAnyOf_fieldMissing() {
        // Mutation caught: removing the any_of.size()==0 check accepts an always-silent rule
        SignalCatalog cat = TestCatalog.catalog();
        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        bad.withArray("any_of").removeAll(); // empty []
        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertEquals("EVENT_RULE_FIELD_MISSING", r.errorCode);
    }

    @Test
    public void clearHoldMs_zero_fieldMissing() {
        // Mutation caught: accepting hold_ms=0 silently disables the hold
        SignalCatalog cat = TestCatalog.catalog();
        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        ((ObjectNode) bad.get("clear")).put("hold_ms", 0);
        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertEquals("EVENT_RULE_FIELD_MISSING", r.errorCode);
    }

    @Test
    public void clearMaxOpenMs_zero_fieldMissing() {
        SignalCatalog cat = TestCatalog.catalog();
        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        ((ObjectNode) bad.get("clear")).put("max_open_ms", 0);
        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertEquals("EVENT_RULE_FIELD_MISSING", r.errorCode);
    }

    @Test
    public void maxIntervalMs_zero_fieldMissing() {
        // Mutation caught: max_interval_ms=0 is treated as "always stale" but passes silently
        SignalCatalog cat = TestCatalog.catalog();
        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        ((ObjectNode) bad.withArray("inputs").get(0)).put("max_interval_ms", 0);
        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertEquals("EVENT_RULE_FIELD_MISSING", r.errorCode);
    }

    @Test
    public void validMinGtValidMax_fieldMissing() {
        // Mutation caught: swapping min/max passes silently, inverts the valid range
        SignalCatalog cat = TestCatalog.catalog();
        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        ObjectNode inp = (ObjectNode) bad.withArray("inputs").get(0);
        inp.put("valid_min", 80);
        inp.put("valid_max", 1);
        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertEquals("EVENT_RULE_FIELD_MISSING", r.errorCode);
    }

    @Test
    public void blankAlertCode_fieldMissing() {
        // Mutation caught: accepting "" alert_code produces events with no routing code
        SignalCatalog cat = TestCatalog.catalog();
        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        bad.put("alert_code", "");
        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertEquals("EVENT_RULE_FIELD_MISSING", r.errorCode);
    }

    @Test
    public void duplicateTermLabel_fieldMissing() {
        // Mutation caught: removing the duplicate-label check allows silent label shadowing
        SignalCatalog cat = TestCatalog.catalog();
        // fast-leak has labels FL, FR, RL, RR; rename second term to "FL" → duplicate
        ObjectNode bad = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        ((ObjectNode) bad.withArray("any_of").get(1)).put("label", "FL");
        EventRuleValidator.Result r = EventRuleValidator.validate(bad, cat);
        assertFalse(r.isOk());
        assertEquals("EVENT_RULE_FIELD_MISSING", r.errorCode);
    }
}
