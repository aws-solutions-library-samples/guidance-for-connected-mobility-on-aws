// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.node.ObjectNode;
import org.junit.Test;

import java.util.List;
import java.util.Set;

import static org.junit.Assert.*;

/** Stage 2 row fields and the {@code hold} rule type in {@link EventRuleValidator} (arch doc § Stage 2). */
public class EventRuleValidatorStage2Test {

    private static final SignalCatalog CAT = TestCatalog.catalog();

    /** Single-condition row (engine overheat) turned into a hold row, no requires_engine. */
    private static ObjectNode holdRow() {
        ObjectNode r = TestCatalog.row(TestCatalog.EVT_OVERHEAT);
        r.remove("requires_engine");
        r.put("rule_type", "hold");
        r.put("hold_ms", 5000L);
        return r;
    }

    /** forms[] row (tire overheat) turned into a hold row with per-form hold_ms. */
    private static ObjectNode holdFormsRow() {
        ObjectNode r = TestCatalog.row(TestCatalog.EVT_TIRE_OVERHEAT);
        r.put("rule_type", "hold");
        ((ObjectNode) r.get("forms").get(0)).put("hold_ms", 180000L);
        ((ObjectNode) r.get("forms").get(1)).put("hold_ms", 1800000L);
        return r;
    }

    private static void assertRefused(ObjectNode row, String code) {
        EventRuleValidator.Result r = EventRuleValidator.validate(row, CAT);
        assertFalse("accepted", r.isOk());
        assertEquals(code, r.errorCode);
    }

    // ── hold accepted ─────────────────────────────────────────────────────────

    @Test
    public void holdRow_rowLevelHoldMs_acceptedAndRead() {
        EventRuleValidator.Result r = EventRuleValidator.validate(holdRow(), CAT);
        assertTrue(r.errorCode + " " + r.errorMessage, r.isOk());
        assertEquals("hold", r.rule.ruleType);
        assertEquals(5000L, r.rule.forms.get(0).holdMs);
    }

    @Test
    public void holdRow_formsLevelHoldMs_acceptedAndReadPerForm() {
        EventRuleValidator.Result r = EventRuleValidator.validate(holdFormsRow(), CAT);
        assertTrue(r.errorCode + " " + r.errorMessage, r.isOk());
        assertEquals(180000L, r.rule.forms.get(0).holdMs);
        assertEquals(1800000L, r.rule.forms.get(1).holdMs);
    }

    @Test
    public void conditionRow_holdMsIsZero() {
        EventRuleValidator.Result r = EventRuleValidator.validate(TestCatalog.row(TestCatalog.EVT_FAST_LEAK), CAT);
        assertTrue(r.isOk());
        assertEquals(0L, r.rule.forms.get(0).holdMs);
    }

    // ── EVENT_RULE_FIELD_INVALID ──────────────────────────────────────────────

    @Test
    public void holdRow_missingHoldMs_fieldInvalid() {
        ObjectNode r = holdRow();
        r.remove("hold_ms");
        assertRefused(r, "EVENT_RULE_FIELD_INVALID");
    }

    @Test
    public void holdRow_zeroHoldMs_fieldInvalid() {
        ObjectNode r = holdRow();
        r.put("hold_ms", 0L);
        assertRefused(r, "EVENT_RULE_FIELD_INVALID");
    }

    @Test
    public void holdRow_negativeHoldMs_fieldInvalid() {
        ObjectNode r = holdRow();
        r.put("hold_ms", -1L);
        assertRefused(r, "EVENT_RULE_FIELD_INVALID");
    }

    @Test
    public void holdFormsRow_oneFormMissingHoldMs_fieldInvalid() {
        ObjectNode r = holdFormsRow();
        ((ObjectNode) r.get("forms").get(1)).remove("hold_ms");
        assertRefused(r, "EVENT_RULE_FIELD_INVALID");
    }

    @Test
    public void holdFormsRow_rowLevelHoldMs_fieldInvalid() {
        ObjectNode r = holdFormsRow();
        r.put("hold_ms", 5000L);
        assertRefused(r, "EVENT_RULE_FIELD_INVALID");
    }

    @Test
    public void conditionRow_withHoldMs_fieldInvalid() {
        ObjectNode r = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        r.put("hold_ms", 5000L);
        assertRefused(r, "EVENT_RULE_FIELD_INVALID");
    }

    @Test
    public void conditionFormsRow_withFormHoldMs_fieldInvalid() {
        ObjectNode r = TestCatalog.row(TestCatalog.EVT_TIRE_OVERHEAT);
        ((ObjectNode) r.get("forms").get(0)).put("hold_ms", 5000L);
        assertRefused(r, "EVENT_RULE_FIELD_INVALID");
    }

    @Test
    public void requiresEngineAndPowertrains_fieldInvalid() {
        ObjectNode r = TestCatalog.row(TestCatalog.EVT_OVERHEAT); // has requires_engine: true
        r.putArray("powertrains").add("ICE");
        assertRefused(r, "EVENT_RULE_FIELD_INVALID");
    }

    @Test
    public void alertGroupLabel_onUnlabelledSingleCondition_fieldInvalid() {
        ObjectNode r = TestCatalog.row(TestCatalog.EVT_OVERHEAT);
        r.put("alert_group", "engine:{label}");
        assertRefused(r, "EVENT_RULE_FIELD_INVALID");
    }

    // ── powertrains ───────────────────────────────────────────────────────────

    @Test
    public void unknownPowertrain_refused() {
        ObjectNode r = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        r.putArray("powertrains").add("ICE").add("DIESEL");
        assertRefused(r, "EVENT_RULE_POWERTRAIN_UNKNOWN");
    }

    @Test
    public void requiresEngineTrue_loadsAsIceHybrid() {
        EventRuleValidator.Result r = EventRuleValidator.validate(TestCatalog.row(TestCatalog.EVT_OVERHEAT), CAT);
        assertTrue(r.isOk());
        assertEquals(List.of("ICE", "HYBRID"), r.rule.powertrains);
        assertTrue(r.rule.requiresEngine);
    }

    @Test
    public void powertrainsEv_kept() {
        ObjectNode r = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        r.putArray("powertrains").add("EV");
        EventRuleValidator.Result res = EventRuleValidator.validate(r, CAT);
        assertTrue(res.errorCode, res.isOk());
        assertEquals(List.of("EV"), res.rule.powertrains);
    }

    @Test
    public void noPowertrainsNoRequiresEngine_emptyMeansAll() {
        EventRuleValidator.Result r = EventRuleValidator.validate(TestCatalog.row(TestCatalog.EVT_FAST_LEAK), CAT);
        assertTrue(r.isOk());
        assertEquals(List.of(), r.rule.powertrains);
        assertFalse(r.rule.requiresEngine);
    }

    // ── alert code allowlist ──────────────────────────────────────────────────

    @Test
    public void unknownAlertCode_refusedWhenSetGiven() {
        ObjectNode r = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        r.put("alert_code", "EVT_MINTED_BY_AUTHOR");
        EventRuleValidator.Result res = EventRuleValidator.validate(r, CAT,
                Set.of("EVT_TIRE_FAST_LEAK", "EVT_ENGINE_OVERHEAT_FAST"));
        assertFalse(res.isOk());
        assertEquals("EVENT_RULE_ALERT_CODE_UNKNOWN", res.errorCode);
    }

    @Test
    public void knownAlertCode_acceptedWhenSetGiven() {
        EventRuleValidator.Result res = EventRuleValidator.validate(TestCatalog.row(TestCatalog.EVT_FAST_LEAK), CAT,
                Set.of("EVT_TIRE_FAST_LEAK"));
        assertTrue(res.errorCode, res.isOk());
    }

    @Test
    public void nullAlertCodeSet_skipsCheck() {
        ObjectNode r = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        r.put("alert_code", "EVT_ANYTHING");
        assertTrue(EventRuleValidator.validate(r, CAT, null).isOk());
        assertTrue(EventRuleValidator.validate(r, CAT).isOk());
    }

    // ── rule types still refused ──────────────────────────────────────────────

    @Test
    public void sequence_refusedTypeUnsupported() {
        ObjectNode r = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        r.put("rule_type", "sequence");
        assertRefused(r, "EVENT_RULE_TYPE_UNSUPPORTED");
    }

    @Test
    public void sequence_withAbsenceFields_stillRefusedTypeUnsupported() {
        ObjectNode r = absenceRow();
        r.put("rule_type", "sequence");
        assertRefused(r, "EVENT_RULE_TYPE_UNSUPPORTED");
    }

    // ── absence (2b, arch call p373) ──────────────────────────────────────────

    /** Single-condition row (engine overheat) turned into an absence row. */
    private static ObjectNode absenceRow() {
        ObjectNode r = TestCatalog.row(TestCatalog.EVT_OVERHEAT);
        r.put("rule_type", "absence");
        r.put("absence_ms", 30000L);
        return r;
    }

    @Test
    public void absenceRow_accepted_absenceMsRead() {
        EventRuleValidator.Result r = EventRuleValidator.validate(absenceRow(), CAT);
        assertTrue(r.errorCode + " " + r.errorMessage, r.isOk());
        assertEquals("absence", r.rule.ruleType);
        assertEquals(EventRule.RULE_TYPE_ABSENCE, r.rule.ruleType);
        assertEquals(1, r.rule.forms.size());
        assertEquals(30000L, r.rule.forms.get(0).absenceMs);
        assertEquals(0L, r.rule.forms.get(0).holdMs);
    }

    @Test
    public void absenceRow_literalBounds_accepted() {
        for (long v : new long[]{1000L, 600000L}) {
            ObjectNode r = absenceRow();
            r.put("absence_ms", v);
            EventRuleValidator.Result res = EventRuleValidator.validate(r, CAT);
            assertTrue("absence_ms=" + v + " " + res.errorCode, res.isOk());
            assertEquals(v, res.rule.forms.get(0).absenceMs);
        }
    }

    @Test
    public void absenceRow_outOfBounds_fieldInvalid() {
        for (long v : new long[]{999L, 600001L, 0L, -1L}) {
            ObjectNode r = absenceRow();
            r.put("absence_ms", v);
            assertRefused(r, "EVENT_RULE_FIELD_INVALID");
        }
    }

    @Test
    public void absenceRow_missingOrNonIntegralAbsenceMs_fieldInvalid() {
        ObjectNode r = absenceRow();
        r.remove("absence_ms");
        assertRefused(r, "EVENT_RULE_FIELD_INVALID");
        r.put("absence_ms", 30000.5);
        assertRefused(r, "EVENT_RULE_FIELD_INVALID");
        r.put("absence_ms", "30000");
        assertRefused(r, "EVENT_RULE_FIELD_INVALID");
    }

    @Test
    public void absenceRow_withHoldMs_fieldInvalid() {
        ObjectNode r = absenceRow();
        r.put("hold_ms", 5000L);
        assertRefused(r, "EVENT_RULE_FIELD_INVALID");
    }

    @Test
    public void absenceMs_onConditionRow_fieldInvalid() {
        ObjectNode r = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        r.put("absence_ms", 30000L);
        assertRefused(r, "EVENT_RULE_FIELD_INVALID");
    }

    @Test
    public void absenceMs_onHoldRow_fieldInvalid() {
        ObjectNode r = holdRow();
        r.put("absence_ms", 30000L);
        assertRefused(r, "EVENT_RULE_FIELD_INVALID");
    }

    @Test
    public void absenceMs_onHoldForm_fieldInvalid() {
        ObjectNode r = holdFormsRow();
        ((ObjectNode) r.get("forms").get(0)).put("absence_ms", 30000L);
        assertRefused(r, "EVENT_RULE_FIELD_INVALID");
    }

    @Test
    public void absenceRow_withForms_formsInvalid() {
        ObjectNode r = TestCatalog.row(TestCatalog.EVT_TIRE_OVERHEAT);
        r.put("rule_type", "absence");
        r.put("absence_ms", 30000L);
        assertRefused(r, "EVENT_RULE_FORMS_INVALID");
    }

    @Test
    public void absenceRow_withAnyOf_formsInvalid() {
        ObjectNode r = TestCatalog.row(TestCatalog.EVT_FAST_LEAK); // any_of row
        assertTrue(r.has("any_of"));
        r.put("rule_type", "absence");
        r.put("absence_ms", 30000L);
        assertRefused(r, "EVENT_RULE_FORMS_INVALID");
    }

    @Test
    public void nonAbsenceRows_absenceMsIsZero() {
        assertEquals(0L, EventRuleValidator.validate(holdRow(), CAT).rule.forms.get(0).absenceMs);
        assertEquals(0L, EventRuleValidator.validate(TestCatalog.row(TestCatalog.EVT_FAST_LEAK), CAT)
                .rule.forms.get(0).absenceMs);
    }

    // ── stored fields read back ───────────────────────────────────────────────

    @Test
    public void alertGroup_outsideKnownPlaces_carForm_readBack() {
        ObjectNode r = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        r.put("alert_group", "tire:{label}");
        r.put("outside_known_places", true);
        ObjectNode carForm = r.putObject("car_form");
        carForm.put("expression", "x");
        EventRuleValidator.Result res = EventRuleValidator.validate(r, CAT);
        assertTrue(res.errorCode + " " + res.errorMessage, res.isOk());
        assertEquals("tire:{label}", res.rule.alertGroup);
        assertTrue(res.rule.outsideKnownPlaces);
        assertNotNull(res.rule.carForm);
        assertEquals("x", res.rule.carForm.path("expression").asText());
    }

    @Test
    public void stage2FieldsAbsent_defaults() {
        EventRuleValidator.Result res = EventRuleValidator.validate(TestCatalog.row(TestCatalog.EVT_FAST_LEAK), CAT);
        assertTrue(res.isOk());
        assertNull(res.rule.alertGroup);
        assertFalse(res.rule.outsideKnownPlaces);
        assertNull(res.rule.carForm);
    }

    @Test
    public void alertGroupLabel_onLabelledFormsRow_accepted() {
        ObjectNode r = TestCatalog.row(TestCatalog.EVT_TIRE_OVERHEAT);
        r.put("alert_group", "tire:{label}");
        assertTrue(EventRuleValidator.validate(r, CAT).isOk());
    }

    @Test
    public void alertGroupWithoutLabel_onSingleCondition_accepted() {
        ObjectNode r = TestCatalog.row(TestCatalog.EVT_OVERHEAT);
        r.put("alert_group", "engine_temp");
        EventRuleValidator.Result res = EventRuleValidator.validate(r, CAT);
        assertTrue(res.errorCode, res.isOk());
        assertEquals("engine_temp", res.rule.alertGroup);
    }

    // ── boolean inputs (prompt 199: ignition 60, hazards 139 have no catalog unit) ──────────────────────────

    private static ObjectNode boolInputRow(int sigId, String unit, double min, double max) {
        ObjectNode r = TestCatalog.row(TestCatalog.EVT_FAST_LEAK);
        r.remove("any_of");
        r.put("condition", "signal(" + sigId + ") == 1");
        com.fasterxml.jackson.databind.node.ArrayNode inputs = r.withArray("inputs");
        inputs.removeAll();
        ObjectNode inp = inputs.addObject();
        inp.put("signal_id", sigId); inp.put("unit", unit);
        inp.put("max_interval_ms", 32000); inp.put("valid_min", min); inp.put("valid_max", max);
        ((ObjectNode) r.get("clear")).put("condition", "signal(" + sigId + ") == 0");
        return r;
    }

    @Test
    public void boolInput_unitBool_onBoolAndUnitlessCatalog_accepted() {
        for (int sigId : new int[]{TestCatalog.UNITLESS_SIGNAL, TestCatalog.BOOL_SIGNAL}) {
            EventRuleValidator.Result r = EventRuleValidator.validate(boolInputRow(sigId, "bool", 0, 1), CAT);
            assertTrue("sigId=" + sigId + " " + r.errorCode + " " + r.errorMessage, r.isOk());
        }
    }

    @Test
    public void boolInput_rangeAboveOne_refusedUnitMismatch() {
        assertRefused(boolInputRow(TestCatalog.BOOL_SIGNAL, "bool", 0, 2), "EVENT_RULE_UNIT_MISMATCH");
        assertRefused(boolInputRow(TestCatalog.BOOL_SIGNAL, "bool", -1, 1), "EVENT_RULE_UNIT_MISMATCH");
    }

    @Test
    public void boolUnit_onMeasuredCatalogSignal_refusedUnitMismatch() {
        // 196 is a PSI tire pressure: "bool" doesn't match a measured unit
        assertRefused(boolInputRow(196, "bool", 0, 1), "EVENT_RULE_UNIT_MISMATCH");
    }

    @Test
    public void boolInput_otherRuleUnit_stillUnitMissing() {
        assertRefused(boolInputRow(TestCatalog.BOOL_SIGNAL, "count", 0, 1), "EVENT_RULE_UNIT_MISSING");
    }

    // ── once_per_onset_of latch bounds (fix B14, security g6 c5 W1) ────────────

    /** The crash_stopped fixture row ({@code once_per_onset_of: 1407}) with its 1407 input bounded as given. */
    private static ObjectNode crashStoppedLatch(double min, double max) throws Exception {
        for (ObjectNode r : CriticalEventEngineOnsetTest.crashRows()) {
            if (!r.path("event_id").asText().equals("critical_event.crash_stopped")) continue;
            for (com.fasterxml.jackson.databind.JsonNode i : r.path("inputs"))
                if (i.path("signal_id").asInt() == 1407) ((ObjectNode) i).put("valid_min", min).put("valid_max", max);
            return r;
        }
        throw new AssertionError("no crash_stopped row");
    }

    private static EventRuleValidator.Result validateCrash(ObjectNode row) {
        return EventRuleValidator.validate(row, CriticalEventEngineOnsetTest.catalog());
    }

    private static void assertLatchRefused(double min, double max) throws Exception {
        EventRuleValidator.Result r = validateCrash(crashStoppedLatch(min, max));
        assertFalse("[" + min + ", " + max + "] accepted", r.isOk());
        assertEquals(EventRuleValidator.EVENT_RULE_FIELD_INVALID, r.errorCode);
        assertTrue(r.errorMessage, r.errorMessage.contains("valid_min <= 0 and valid_max >= 1"));
    }

    @Test
    public void oncePerOnsetLatch_boundsOneOne_refused() throws Exception {
        assertLatchRefused(1, 1);
    }

    @Test
    public void oncePerOnsetLatch_boundsZeroZero_refused() throws Exception {
        assertLatchRefused(0, 0);
    }

    @Test
    public void oncePerOnsetLatch_boundsZeroOne_accepted() throws Exception {
        EventRuleValidator.Result r = validateCrash(crashStoppedLatch(0, 1));
        assertTrue(r.errorCode + " " + r.errorMessage, r.isOk());
        assertEquals(1407, r.rule.oncePerOnsetOf);
    }

    /** No {@code once_per_onset_of}: the same narrowed bool input is accepted (the check is only on the latch). */
    @Test
    public void oncePerOnsetLatch_fieldAbsent_narrowBoundsAccepted() throws Exception {
        ObjectNode row = crashStoppedLatch(1, 1);
        row.remove("once_per_onset_of");
        EventRuleValidator.Result r = validateCrash(row);
        assertTrue(r.errorCode + " " + r.errorMessage, r.isOk());
    }

    /** Absent latch bounds are refused earlier, by the input check ({@code valid_min} is required). */
    @Test
    public void oncePerOnsetLatch_boundsAbsent_refusedAsMissing() throws Exception {
        ObjectNode row = crashStoppedLatch(0, 1);
        for (com.fasterxml.jackson.databind.JsonNode i : row.path("inputs"))
            if (i.path("signal_id").asInt() == 1407) ((ObjectNode) i).remove(List.of("valid_min", "valid_max"));
        assertEquals(EventRuleValidator.EVENT_RULE_FIELD_MISSING, validateCrash(row).errorCode);
    }
}
