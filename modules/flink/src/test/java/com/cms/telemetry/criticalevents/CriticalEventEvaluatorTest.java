// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.cms.telemetry.ConditionAst;
import com.cms.telemetry.ConditionParser;
import org.junit.Test;

import java.util.List;
import java.util.Set;

import static org.junit.Assert.*;

/**
 * Red-phase tests for WindowState, CarSignals, RecordReader, and CriticalEventEvaluator.
 * Every test fails with UnsupportedOperationException: stub: T2.1 until T2.1 is implemented.
 */
public class CriticalEventEvaluatorTest {

    // ── helpers ──────────────────────────────────────────────────────────────

    private static ConditionAst ast(String expr) {
        ConditionAst a = ConditionParser.parse(expr, Set.of(), Set.of());
        assertFalse("parse error " + expr + ": " + a.errorCode(), a.isError());
        return a;
    }

    // ── WindowState: alignment ────────────────────────────────────────────────

    @Test
    public void windowAlignment_firstReading_collectingStartsAtFloor() {
        // t=65000, P=60000 → collecting floor=60000; last=null (no closed window yet)
        WindowState w = new WindowState(60000L);
        w.add(65000L, 30.0);
        assertNull(w.last());
        assertNull(w.prevLast());
        // close [60000,120000): startMs must be the floor (60000), not the first reading's time (65000)
        w.add(100000L, 29.0);
        w.add(125000L, 29.0); // crosses 120000 → closes [60000,120000)
        assertNotNull(w.last());
        assertEquals(60000L, w.last().startMs);
    }

    @Test
    public void windowBoundary_oneCross_prevNullLastIsCollecting() {
        // two readings in [0,60000), one reading in [60000,120000)
        // → last ← [0,60000) collecting (2 readings → defined), prev ← null
        WindowState w = new WindowState(60000L);
        w.add(10000L, 32.0);
        w.add(50000L, 32.0);
        WindowState.AddResult r = w.add(65000L, 29.0);
        assertEquals(WindowState.AddResult.ADDED_AND_CLOSED, r);
        assertNotNull(w.last());
        assertNull(w.prevLast());
    }

    @Test
    public void windowBoundary_skipWhole_lastUndefined_prevIsCollecting() {
        // two readings in [0,60000); next reading at 130000 skips [60000,120000)
        // → last ← undefined, prev ← [0,60000) collecting (had 2 readings → defined)
        WindowState w = new WindowState(60000L);
        w.add(10000L, 32.0);
        w.add(50000L, 32.0);
        w.add(130000L, 29.0);
        assertNull(w.last());
        assertNotNull(w.prevLast());
    }

    @Test
    public void windowBoundary_twoWindowSkip_lastUndefined_prevDefinedWith2Readings() {
        // two readings in [0,60000); next at t=185000 skips [60000,120000) and [120000,180000)
        // last ← undefined (skipped windows both empty), prev ← [0,60000) had 2 readings → defined
        WindowState w = new WindowState(60000L);
        w.add(5000L, 32.0);
        w.add(45000L, 32.0); // second reading in [0,60000) → 2 readings → prev satisfies MIN_READINGS
        w.add(185000L, 29.0);
        assertNull(w.last());
        assertNotNull(w.prevLast());
    }

    @Test
    public void window1Reading_undefined() {
        // window closed with only 1 reading → MIN_READINGS_PER_WINDOW=2 → last=null
        WindowState w = new WindowState(60000L);
        w.add(5000L, 32.0);
        w.add(65000L, 30.0); // closes [0,60000) which has 1 reading
        assertNull(w.last());
    }

    @Test
    public void window2Readings_defined() {
        // window with 2 readings → defined
        WindowState w = new WindowState(60000L);
        w.add(5000L, 32.0);
        w.add(45000L, 28.0);
        w.add(65000L, 30.0); // closes [0,60000) with 2 readings
        WindowState.Stats s = w.last();
        assertNotNull(s);
        assertEquals(2, s.count);
        assertEquals(0L, s.startMs);
        assertEquals(60000L, s.endMs);
    }

    @Test
    public void windowLateReading_ignored() {
        // first reading at t=65000 → collecting starts at 60000
        // reading at t=50000 is before collecting start → LATE_IGNORED
        WindowState w = new WindowState(60000L);
        w.add(65000L, 30.0);
        WindowState.AddResult r = w.add(50000L, 32.0);
        assertEquals(WindowState.AddResult.LATE_IGNORED, r);
    }

    @Test
    public void windowStats_minMaxAvgCountReadings() {
        // three readings: 20, 30, 40; avg=30, min=20, max=40, count=3
        WindowState w = new WindowState(60000L);
        w.add(10000L, 20.0);
        w.add(30000L, 30.0);
        w.add(50000L, 40.0);
        w.add(65000L, 35.0); // closes [0,60000)
        WindowState.Stats s = w.last();
        assertNotNull(s);
        assertEquals(3, s.count);
        assertEquals(20.0, s.min, 0.001);
        assertEquals(40.0, s.max, 0.001);
        assertEquals(30.0, s.avg, 0.001);
        assertEquals(0L, s.startMs);
        assertEquals(60000L, s.endMs);
        assertEquals(3, s.readings.size());
    }

    // ── CarSignals ────────────────────────────────────────────────────────────

    @Test
    public void carSignals_latestKeptWhenLateReading() {
        // apply valid reading at t=60000 (latest=30); late reading at t=30000 → latest stays 30
        CarSignals cs = new CarSignals();
        cs.track(TestCatalog.P_FL, 60000L);
        cs.apply(TestCatalog.P_FL, 60000L, 30.0);
        CarSignals.Applied a = cs.apply(TestCatalog.P_FL, 30000L, 40.0); // late
        assertTrue(a.late);
        assertFalse(a.latestUpdated);
        assertEquals(30.0, cs.latest(TestCatalog.P_FL), 0.001);
    }

    @Test
    public void carSignals_medianIntervalMs_last20() {
        // 22 readings: first interval is a 1-hour outlier excluded from last 20;
        // last 20 intervals: 10 × 15 s and 10 × 25 s → sorted median = (15000+25000)/2 = 20000
        CarSignals cs = new CarSignals();
        cs.apply(TestCatalog.P_FL, 0L, 30.0);
        cs.apply(TestCatalog.P_FL, 3600000L, 30.0); // 1-hour gap — older than last 20, excluded
        long t = 3600000L;
        for (int i = 0; i < 10; i++) {
            t += 15000L; cs.apply(TestCatalog.P_FL, t, 30.0);
            t += 25000L; cs.apply(TestCatalog.P_FL, t, 30.0);
        }
        // last 20 intervals: 10×15000 + 10×25000; sorted[9]=15000, sorted[10]=25000 → median 20000
        assertEquals(20000L, cs.medianIntervalMs(TestCatalog.P_FL));
    }

    @Test
    public void carSignals_lastSeenCarMs() {
        CarSignals cs = new CarSignals();
        cs.apply(TestCatalog.P_FL, 1000L, 30.0);
        cs.apply(TestCatalog.P_FL, 2000L, 29.0);
        assertEquals(2000L, cs.lastSeenCarMs(TestCatalog.P_FL));
        assertEquals(-1L, cs.lastSeenCarMs(TestCatalog.P_FR)); // never seen
    }

    @Test
    public void carSignals_readingCount() {
        CarSignals cs = new CarSignals();
        cs.apply(TestCatalog.P_FL, 1000L, 30.0);
        cs.apply(TestCatalog.P_FL, 2000L, 29.0);
        assertEquals(2, cs.readingCount(TestCatalog.P_FL));
        assertEquals(0, cs.readingCount(TestCatalog.P_FR));
    }

    // ── Evaluation: arithmetic, comparisons, undefined ────────────────────────

    @Test
    public void evaluate_arithmeticAndComparison_true() {
        // signal(196) + 5.0 > 32.0 with latest=30 → 35 > 32 → TRUE
        ConditionAst a = ast("signal(196) + 5.0 > 32.0");
        CarSignals cs = new CarSignals();
        cs.apply(TestCatalog.P_FL, 1000L, 30.0);
        assertEquals(CriticalEventEvaluator.Truth.TRUE, CriticalEventEvaluator.evaluate(a, cs));
    }

    @Test
    public void evaluate_arithmeticAndComparison_false() {
        // signal(196) + 5.0 > 40.0 with latest=30 → 35 > 40 → FALSE
        ConditionAst a = ast("signal(196) + 5.0 > 40.0");
        CarSignals cs = new CarSignals();
        cs.apply(TestCatalog.P_FL, 1000L, 30.0);
        assertEquals(CriticalEventEvaluator.Truth.FALSE, CriticalEventEvaluator.evaluate(a, cs));
    }

    @Test
    public void evaluate_undefinedPropagatesAnd() {
        // signal(199) never set → 199 undefined → AND is UNDEFINED (no short-circuit)
        ConditionAst a = ast("signal(196) > 10 AND signal(199) > 10");
        CarSignals cs = new CarSignals();
        cs.apply(TestCatalog.P_FL, 1000L, 30.0); // set 196 only
        assertEquals(CriticalEventEvaluator.Truth.UNDEFINED, CriticalEventEvaluator.evaluate(a, cs));
    }

    @Test
    public void evaluate_undefinedPropagatesOr() {
        // FWE F4: no short-circuit; signal(199) undefined → OR is UNDEFINED
        ConditionAst a = ast("signal(196) > 10 OR signal(199) > 10");
        CarSignals cs = new CarSignals();
        cs.apply(TestCatalog.P_FL, 1000L, 30.0); // set 196 only
        assertEquals(CriticalEventEvaluator.Truth.UNDEFINED, CriticalEventEvaluator.evaluate(a, cs));
    }

    @Test
    public void evaluate_undefinedPropagatesNot() {
        // signal(199) never set → NOT signal(199) > 10 is UNDEFINED
        ConditionAst a = ast("NOT signal(199) > 10");
        CarSignals cs = new CarSignals();
        assertEquals(CriticalEventEvaluator.Truth.UNDEFINED, CriticalEventEvaluator.evaluate(a, cs));
    }

    @Test
    public void evaluate_equalsToleranceWithin() {
        // signal(196) == 10.0 with latest=10.0005 → |10.0005-10.0|=0.0005 < 0.001 → TRUE
        ConditionAst a = ast("signal(196) == 10.0");
        CarSignals cs = new CarSignals();
        cs.apply(TestCatalog.P_FL, 1000L, 10.0005);
        assertEquals(CriticalEventEvaluator.Truth.TRUE, CriticalEventEvaluator.evaluate(a, cs));
    }

    @Test
    public void evaluate_equalsToleranceOutside() {
        // signal(196) == 10.0 with latest=10.002 → |10.002-10.0|=0.002 > 0.001 → FALSE
        ConditionAst a = ast("signal(196) == 10.0");
        CarSignals cs = new CarSignals();
        cs.apply(TestCatalog.P_FL, 1000L, 10.002);
        assertEquals(CriticalEventEvaluator.Truth.FALSE, CriticalEventEvaluator.evaluate(a, cs));
    }

    @Test
    public void evaluate_divideByZero_undefined() {
        // signal(196) / signal(199) > 1 — 199==0 → divide-by-zero → UNDEFINED
        ConditionAst a = ast("signal(196) / signal(199) > 1");
        CarSignals cs = new CarSignals();
        cs.apply(TestCatalog.P_FL, 1000L, 30.0);
        cs.apply(TestCatalog.P_FR, 1000L, 0.0);
        assertEquals(CriticalEventEvaluator.Truth.UNDEFINED, CriticalEventEvaluator.evaluate(a, cs));
    }

    @Test
    public void evaluate_signalLatestValue() {
        // signal(196) > 28: latest=30 → TRUE; latest=25 → FALSE
        ConditionAst a = ast("signal(196) > 28");
        CarSignals csTrue = new CarSignals();
        csTrue.apply(TestCatalog.P_FL, 1000L, 30.0);
        assertEquals(CriticalEventEvaluator.Truth.TRUE, CriticalEventEvaluator.evaluate(a, csTrue));

        CarSignals csFalse = new CarSignals();
        csFalse.apply(TestCatalog.P_FL, 1000L, 25.0);
        assertEquals(CriticalEventEvaluator.Truth.FALSE, CriticalEventEvaluator.evaluate(a, csFalse));
    }

    @Test
    public void evaluate_windowFunctions_prevLastAvgMinusLastAvg() {
        // prev_last_window_avg(196,60000) - last_window_avg(196,60000) >= 3
        // prev=[0,60000) avg=32, last=[60000,120000) avg=29 → drop=3 >= 3 → TRUE
        ConditionAst a = ast("prev_last_window_avg(signal(196), 60000) - last_window_avg(signal(196), 60000) >= 3");
        CarSignals cs = new CarSignals();
        cs.track(TestCatalog.P_FL, 60000L);
        cs.apply(TestCatalog.P_FL, 10000L, 32.0);
        cs.apply(TestCatalog.P_FL, 50000L, 32.0);
        cs.apply(TestCatalog.P_FL, 70000L, 29.0);
        cs.apply(TestCatalog.P_FL, 110000L, 29.0);
        cs.apply(TestCatalog.P_FL, 125000L, 29.0); // closes [60000,120000)
        assertEquals(CriticalEventEvaluator.Truth.TRUE, CriticalEventEvaluator.evaluate(a, cs));
    }

    // ── Drop across a gap: car off 3 windows ──────────────────────────────────

    @Test
    public void dropAcrossGap_carOff3Windows_noMatch() {
        // After 3 skipped windows last is undefined → drop condition is UNDEFINED → not TRUE
        ConditionAst a = ast("prev_last_window_avg(signal(196), 60000) - last_window_avg(signal(196), 60000) >= 3");
        CarSignals cs = new CarSignals();
        cs.track(TestCatalog.P_FL, 60000L);
        cs.apply(TestCatalog.P_FL, 10000L, 32.0);
        cs.apply(TestCatalog.P_FL, 50000L, 32.0);
        // skip windows [60000,120000), [120000,180000), [180000,240000) — car off 3 windows
        cs.apply(TestCatalog.P_FL, 250000L, 29.0);
        cs.apply(TestCatalog.P_FL, 290000L, 29.0);
        cs.apply(TestCatalog.P_FL, 310000L, 29.0); // closes [240000,300000)
        // last=undefined after the skip; evaluate must NOT be TRUE
        assertNotEquals(CriticalEventEvaluator.Truth.TRUE, CriticalEventEvaluator.evaluate(a, cs));
    }

    // ── firstMatch ────────────────────────────────────────────────────────────

    @Test
    public void firstMatch_fastLeak_onlyFR_drops3Psi_labelIsFR() {
        // Form with 4 labelled terms (FL FR RL RR); only FR drops >= 3 PSI → label "FR"
        ConditionAst flAst = ast("prev_last_window_avg(signal(196), 60000) - last_window_avg(signal(196), 60000) >= 3");
        ConditionAst frAst = ast("prev_last_window_avg(signal(199), 60000) - last_window_avg(signal(199), 60000) >= 3");
        ConditionAst rlAst = ast("prev_last_window_avg(signal(202), 60000) - last_window_avg(signal(202), 60000) >= 3");
        ConditionAst rrAst = ast("prev_last_window_avg(signal(205), 60000) - last_window_avg(signal(205), 60000) >= 3");
        EventRule.Clear clr = new EventRule.Clear("signal(196) >= 28", ast("signal(196) >= 28"), 120000L, 86400000L);
        List<EventRule.Input> inputs = List.of(
            new EventRule.Input(TestCatalog.P_FL, "PSI", 30000L, 1, 80),
            new EventRule.Input(TestCatalog.P_FR, "PSI", 30000L, 1, 80),
            new EventRule.Input(TestCatalog.P_RL, "PSI", 30000L, 1, 80),
            new EventRule.Input(TestCatalog.P_RR, "PSI", 30000L, 1, 80)
        );
        EventRule.Form form = new EventRule.Form("default", List.of(
            new EventRule.Term("FL", "...", flAst),
            new EventRule.Term("FR", "...", frAst),
            new EventRule.Term("RL", "...", rlAst),
            new EventRule.Term("RR", "...", rrAst)
        ), clr, inputs);

        CarSignals cs = new CarSignals();
        cs.track(TestCatalog.P_FL, 60000L);
        cs.track(TestCatalog.P_FR, 60000L);
        cs.track(TestCatalog.P_RL, 60000L);
        cs.track(TestCatalog.P_RR, 60000L);
        // FL drops only 2.9 (prev=32, last=29.1)
        cs.apply(TestCatalog.P_FL, 10000L, 32.0); cs.apply(TestCatalog.P_FL, 50000L, 32.0);
        cs.apply(TestCatalog.P_FL, 70000L, 29.1); cs.apply(TestCatalog.P_FL, 110000L, 29.1);
        cs.apply(TestCatalog.P_FL, 125000L, 29.1);
        // FR drops 3.0 (prev=32, last=29.0)
        cs.apply(TestCatalog.P_FR, 10000L, 32.0); cs.apply(TestCatalog.P_FR, 50000L, 32.0);
        cs.apply(TestCatalog.P_FR, 70000L, 29.0); cs.apply(TestCatalog.P_FR, 110000L, 29.0);
        cs.apply(TestCatalog.P_FR, 125000L, 29.0);
        // RL, RR: no drop
        for (int i = 0; i < 5; i++) {
            cs.apply(TestCatalog.P_RL, 10000L + i * 25000L, 32.0);
            cs.apply(TestCatalog.P_RR, 10000L + i * 25000L, 32.0);
        }

        CriticalEventEvaluator.TermMatch m = CriticalEventEvaluator.firstMatch(form, cs);
        assertNotNull(m);
        assertEquals("FR", m.label);
    }

    /** Architect (T2.1b mutation 6 escaped): with FR and RR both dropping, the FIRST TRUE term in order wins. */
    @Test
    public void firstMatch_twoWheelsDrop_firstTermInOrderWins() {
        String[] labels = {"FL", "FR", "RL", "RR"};
        int[] ids = {TestCatalog.P_FL, TestCatalog.P_FR, TestCatalog.P_RL, TestCatalog.P_RR};
        java.util.List<EventRule.Term> terms = new java.util.ArrayList<>();
        java.util.List<EventRule.Input> inputs = new java.util.ArrayList<>();
        CarSignals cs = new CarSignals();
        for (int i = 0; i < 4; i++) {
            String c = "prev_last_window_avg(signal(" + ids[i] + "), 60000) - last_window_avg(signal(" + ids[i] + "), 60000) >= 3";
            terms.add(new EventRule.Term(labels[i], c, ast(c)));
            inputs.add(new EventRule.Input(ids[i], "PSI", 30000L, 1, 80));
            cs.track(ids[i], 60000L);
            boolean drops = labels[i].equals("FR") || labels[i].equals("RR");
            cs.apply(ids[i], 10000L, 32.0); cs.apply(ids[i], 50000L, 32.0);
            cs.apply(ids[i], 70000L, drops ? 25.0 : 32.0); cs.apply(ids[i], 110000L, drops ? 25.0 : 32.0);
            cs.apply(ids[i], 125000L, drops ? 25.0 : 32.0);
        }
        EventRule.Form form = new EventRule.Form("default", terms,
                new EventRule.Clear("signal(196) >= 28", ast("signal(196) >= 28"), 120000L, 86400000L), inputs);
        CriticalEventEvaluator.TermMatch m = CriticalEventEvaluator.firstMatch(form, cs);
        assertNotNull(m);
        assertEquals("FR", m.label);
        assertEquals(1, m.termIndex);
    }

    @Test
    public void firstMatch_fastLeak_2_9Psi_noMatch() {
        // FL drops only 2.9 PSI → below threshold → firstMatch returns null
        ConditionAst flAst = ast("prev_last_window_avg(signal(196), 60000) - last_window_avg(signal(196), 60000) >= 3");
        EventRule.Clear clr = new EventRule.Clear("signal(196) >= 28", ast("signal(196) >= 28"), 120000L, 86400000L);
        EventRule.Form form = new EventRule.Form("default",
            List.of(new EventRule.Term("FL", "...", flAst)),
            clr, List.of(new EventRule.Input(TestCatalog.P_FL, "PSI", 30000L, 1, 80)));

        CarSignals cs = new CarSignals();
        cs.track(TestCatalog.P_FL, 60000L);
        cs.apply(TestCatalog.P_FL, 10000L, 32.0); cs.apply(TestCatalog.P_FL, 50000L, 32.0);
        cs.apply(TestCatalog.P_FL, 70000L, 29.1); cs.apply(TestCatalog.P_FL, 110000L, 29.1);
        cs.apply(TestCatalog.P_FL, 125000L, 29.1);

        assertNull(CriticalEventEvaluator.firstMatch(form, cs));
    }

    // ── window: last becomes undefined after a skipped whole window ───────────

    @Test
    public void evaluate_window_lastBecomesUndefined_afterSkippedWindow() {
        // After a whole window is skipped, last_window must become undefined (not retain the prior value).
        // Mutation "skip keeps last defined" (WindowState: skip branch leaves last unchanged) would make
        // evaluate return TRUE here instead of UNDEFINED.
        ConditionAst a = ast("last_window_avg(signal(196), 60000) > 30");
        CarSignals cs = new CarSignals();
        cs.track(TestCatalog.P_FL, 60000L);
        // Fill [0,60000) with 2 readings and cross into [60000,120000): last becomes defined (avg=35)
        cs.apply(TestCatalog.P_FL, 10000L, 35.0);
        cs.apply(TestCatalog.P_FL, 50000L, 35.0);
        cs.apply(TestCatalog.P_FL, 65000L, 35.0); // closes [0,60000) → last=Stats(avg=35)
        assertEquals(CriticalEventEvaluator.Truth.TRUE, CriticalEventEvaluator.evaluate(a, cs));
        // Skip [120000,180000) entirely: next reading at 190000 → last → undefined
        cs.apply(TestCatalog.P_FL, 190000L, 35.0);
        assertEquals(CriticalEventEvaluator.Truth.UNDEFINED, CriticalEventEvaluator.evaluate(a, cs));
    }

    // ── WindowState: negative car time aligns down with Math.floorDiv ────────

    @Test
    public void windowAlignment_negativeCarTime_alignsDown() {
        // Math.floorDiv(-1, 60000) = -1 → windowStart = -60000
        // Truncation (-1 / 60000 = 0) would put both readings in [0, 60000), giving prevLast.startMs = 0.
        // Mutation caught: reverting to (carTimeMs / periodMs) → prevLast.startMs = 0, assertion fails.
        WindowState w = new WindowState(60000L);
        w.add(-1L, 32.0);       // window [-60000, 0) with floorDiv
        w.add(-30000L, 31.0);   // also in [-60000, 0) with floorDiv
        w.add(60001L, 29.0);    // skips [0, 60000) → prevLast holds [-60000, 0)
        WindowState.Stats prev = w.prevLast();
        assertNotNull(prev);
        assertEquals(-60000L, prev.startMs);
    }

    // ── trackForm ─────────────────────────────────────────────────────────────

    @Test
    public void trackForm_registersWindowsForTermsAndClear() {
        // term uses window(196, 60000); clear uses window(196, 30000)
        ConditionAst termAst = ast("last_window_avg(signal(196), 60000) > 30");
        ConditionAst clearAst = ast("last_window_avg(signal(196), 30000) < 20");
        EventRule.Form form = new EventRule.Form("default",
            List.of(new EventRule.Term(null, "...", termAst)),
            new EventRule.Clear("...", clearAst, 60000L, 86400000L),
            List.of(new EventRule.Input(TestCatalog.P_FL, "PSI", 30000L, 1, 80)));

        CarSignals cs = new CarSignals();
        CriticalEventEvaluator.trackForm(form, cs);
        // After trackForm, (P_FL, 60000) and (P_FL, 30000) must be tracked
        assertNotNull(cs.window(TestCatalog.P_FL, 60000L));
        assertNotNull(cs.window(TestCatalog.P_FL, 30000L));
    }

    // ── EventRule.Input.isValid ───────────────────────────────────────────────

    @Test
    public void input_isValid_pressureBounds() {
        // valid_min=1, valid_max=80: 0.99 → false, 1 → true, 80 → true, 80.01 → false, NaN → false
        EventRule.Input inp = new EventRule.Input(TestCatalog.P_FL, "PSI", 30000L, 1, 80);
        assertFalse(inp.isValid(0.99));
        assertTrue(inp.isValid(1.0));
        assertTrue(inp.isValid(80.0));
        assertFalse(inp.isValid(80.01));
        assertFalse(inp.isValid(Double.NaN));
    }

    @Test
    public void input_isValid_zero_psi_filtered() {
        // A 0 PSI reading is outside [1,80] → isValid=false
        // so a single 0 PSI dropout cannot make the FL term match (spec D12)
        EventRule.Input inp = new EventRule.Input(TestCatalog.P_FL, "PSI", 30000L, 1, 80);
        assertFalse(inp.isValid(0.0));
        assertFalse(inp.isValid(-1.0));
        // sanity: a valid reading is accepted
        assertTrue(inp.isValid(28.0));
    }

    // ── RecordReader ──────────────────────────────────────────────────────────

    /** Stage 2 decision 7: a JSON boolean reads as 1/0 for a {@code bool}-unit signal (MQTT ignitionOn: true). */
    @Test
    public void recordReader_booleanOnBoolUnitSignal_readsOneOrZero() throws Exception {
        SignalCatalog cat = TestCatalog.catalog();
        com.fasterxml.jackson.databind.ObjectMapper om = new com.fasterxml.jackson.databind.ObjectMapper();
        List<RecordReader.Reading> on = RecordReader.read(
                om.readTree("{\"vehicleId\":\"v1\",\"timestamp\":1000,\"bool_value\":true}"), cat,
                List.of(TestCatalog.BOOL_SIGNAL));
        assertEquals(1, on.size());
        assertEquals(1.0, on.get(0).value, 0.0);
        List<RecordReader.Reading> off = RecordReader.read(
                om.readTree("{\"vehicleId\":\"v1\",\"timestamp\":1000,\"bool_value\":false}"), cat,
                List.of(TestCatalog.BOOL_SIGNAL));
        assertEquals(1, off.size());
        assertEquals(0.0, off.get(0).value, 0.0);
    }

    /**
     * A boolean on a signal whose catalog unit is empty reads 1/0 (hazards 139 has unit ""; review g1-3 W2).
     * Mutation caught: reading booleans only for unit "bool" gives no reading here.
     */
    @Test
    public void recordReader_booleanOnEmptyUnitSignal_readsOneOrZero() throws Exception {
        SignalCatalog cat = TestCatalog.catalog();
        assertEquals("", cat.unitOf(TestCatalog.UNITLESS_SIGNAL));
        com.fasterxml.jackson.databind.ObjectMapper om = new com.fasterxml.jackson.databind.ObjectMapper();
        List<RecordReader.Reading> on = RecordReader.read(
                om.readTree("{\"vehicleId\":\"v1\",\"timestamp\":1000,\"unitless_value\":true}"), cat,
                List.of(TestCatalog.UNITLESS_SIGNAL));
        assertEquals(1, on.size());
        assertEquals(1.0, on.get(0).value, 0.0);
        List<RecordReader.Reading> off = RecordReader.read(
                om.readTree("{\"vehicleId\":\"v1\",\"timestamp\":1000,\"unitless_value\":false}"), cat,
                List.of(TestCatalog.UNITLESS_SIGNAL));
        assertEquals(1, off.size());
        assertEquals(0.0, off.get(0).value, 0.0);
    }

    /** A boolean on a non-bool signal still gives no reading (a flag never becomes a pressure of 1). */
    @Test
    public void recordReader_booleanOnNumericSignal_noReading() throws Exception {
        SignalCatalog cat = TestCatalog.catalog();
        List<RecordReader.Reading> rs = RecordReader.read(
                new com.fasterxml.jackson.databind.ObjectMapper().readTree(
                        "{\"vehicleId\":\"v1\",\"timestamp\":1000,\"tire_pressure_fl\":true}"),
                cat, List.of(TestCatalog.P_FL));
        assertTrue(rs.isEmpty());
    }

    @Test
    public void recordReader_jsonField_first() {
        // primary json_field "tire_pressure_fl" for P_FL is present → used
        Records rec = Records.sim("v1", 1000L).put("tire_pressure_fl", 32.0);
        SignalCatalog cat = TestCatalog.catalog();
        List<RecordReader.Reading> rs = RecordReader.read(rec.node(), cat, List.of(TestCatalog.P_FL));
        assertEquals(1, rs.size());
        assertEquals(TestCatalog.P_FL, rs.get(0).signalId);
        assertEquals("tire_pressure_fl", rs.get(0).field);
        assertEquals(32.0, rs.get(0).value, 0.001);
    }

    @Test
    public void recordReader_alternateJsonField_secondInOrder() {
        // primary absent; first alternate "tpmsFlPress" present
        Records rec = Records.fw("v1", 9000L).put("tpmsFlPress", 31.0, 1000L);
        SignalCatalog cat = TestCatalog.catalog();
        List<RecordReader.Reading> rs = RecordReader.read(rec.node(), cat, List.of(TestCatalog.P_FL));
        assertEquals(1, rs.size());
        assertEquals("tpmsFlPress", rs.get(0).field);
        assertEquals(31.0, rs.get(0).value, 0.001);
    }

    @Test
    public void recordReader_aliasField_resolved() {
        // P_FL_ALIAS (903) is an alias row for P_FL (196); reading P_FL resolves through alias json_field
        Records rec = Records.sim("v1", 1000L).put("tirePressureFrontLeftAlias", 30.5);
        SignalCatalog cat = TestCatalog.catalog();
        List<RecordReader.Reading> rs = RecordReader.read(rec.node(), cat, List.of(TestCatalog.P_FL));
        assertEquals(1, rs.size());
        assertEquals("tirePressureFrontLeftAlias", rs.get(0).field);
        assertEquals(30.5, rs.get(0).value, 0.001);
    }

    @Test
    public void recordReader_firstPresentWins() {
        // primary and first alternate both present → primary wins
        Records rec = Records.sim("v1", 1000L)
                .put("tire_pressure_fl", 32.0)
                .put("tpmsFlPress", 31.0);
        SignalCatalog cat = TestCatalog.catalog();
        List<RecordReader.Reading> rs = RecordReader.read(rec.node(), cat, List.of(TestCatalog.P_FL));
        assertEquals(1, rs.size());
        assertEquals("tire_pressure_fl", rs.get(0).field);
        assertEquals(32.0, rs.get(0).value, 0.001);
    }

    @Test
    public void recordReader_signalsMap_givesNoReading() {
        // value only in FW signals map (path-keyed) → engine never reads it → no reading
        Records rec = Records.fw("v1", 9000L)
                .putPath("Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure", 32.0);
        SignalCatalog cat = TestCatalog.catalog();
        List<RecordReader.Reading> rs = RecordReader.read(rec.node(), cat, List.of(TestCatalog.P_FL));
        assertTrue(rs.isEmpty());
    }

    @Test
    public void recordReader_carTime_signalTimesField() {
        // FW record: carTimeMs = signalTimes[field]; each reading carries its own signal time
        Records rec = Records.fw("v1", 9000L)
                .put("tire_pressure_fl", 32.0, 5000L)
                .put("tire_pressure_fr", 31.0, 7000L);
        SignalCatalog cat = TestCatalog.catalog();
        List<RecordReader.Reading> rs = RecordReader.read(rec.node(), cat,
                List.of(TestCatalog.P_FL, TestCatalog.P_FR));
        assertEquals(2, rs.size());
        RecordReader.Reading fl = rs.stream().filter(r -> r.signalId == TestCatalog.P_FL).findFirst().orElseThrow();
        RecordReader.Reading fr = rs.stream().filter(r -> r.signalId == TestCatalog.P_FR).findFirst().orElseThrow();
        assertEquals(5000L, fl.carTimeMs);
        assertEquals(7000L, fr.carTimeMs);
    }

    @Test
    public void recordReader_carTime_vehicleTimeElseTimestamp() {
        // sim record: no vehicleTime → recordCarTimeMs = timestamp
        Records sim = Records.sim("v1", 7000L).put("tire_pressure_fl", 32.0);
        assertEquals(7000L, RecordReader.recordCarTimeMs(sim.node()));

        // FW record: vehicleTime = largest sample time
        Records fw = Records.fw("v1", 9000L).put("tire_pressure_fl", 32.0, 5000L);
        assertEquals(5000L, RecordReader.recordCarTimeMs(fw.node()));
    }

    @Test
    public void recordReader_numericString_reads() {
        // json_field value is a numeric string → reads as double
        Records rec = Records.sim("v1", 1000L);
        rec.putRaw("tire_pressure_fl", "32.5");
        SignalCatalog cat = TestCatalog.catalog();
        List<RecordReader.Reading> rs = RecordReader.read(rec.node(), cat, List.of(TestCatalog.P_FL));
        assertEquals(1, rs.size());
        assertEquals(32.5, rs.get(0).value, 0.001);
    }

    @Test
    public void recordReader_boolNullNonNumericText_skipped() {
        SignalCatalog cat = TestCatalog.catalog();

        // boolean value → no reading
        Records boolRec = Records.sim("v1", 1000L);
        boolRec.node().put("tire_pressure_fl", true);
        assertTrue(RecordReader.read(boolRec.node(), cat, List.of(TestCatalog.P_FL)).isEmpty());

        // null value → no reading
        Records nullRec = Records.sim("v1", 1000L);
        nullRec.node().putNull("tire_pressure_fl");
        assertTrue(RecordReader.read(nullRec.node(), cat, List.of(TestCatalog.P_FL)).isEmpty());

        // non-numeric text → no reading
        Records textRec = Records.sim("v1", 1000L);
        textRec.putRaw("tire_pressure_fl", "HIGH");
        assertTrue(RecordReader.read(textRec.node(), cat, List.of(TestCatalog.P_FL)).isEmpty());
    }

    @Test
    public void recordReader_postVssRename_jsonFieldStillWorks() {
        // Spec V4: after a VSS rename, json_field stays stable
        // FW record with json_field present AND signals map carrying a new path → engine reads json_field
        Records rec = Records.fw("v1", 9000L).put("tire_pressure_fl", 32.0, 5000L);
        rec.putPath("Vehicle.NewPath.Tire.Pressure.Left.Front", 99.0); // signals map (new path, never read)
        SignalCatalog cat = TestCatalog.catalog();
        List<RecordReader.Reading> rs = RecordReader.read(rec.node(), cat, List.of(TestCatalog.P_FL));
        assertEquals(1, rs.size());
        assertEquals(32.0, rs.get(0).value, 0.001); // from json_field, not signals map
    }

    // ── RecordReader: alternate-order ─────────────────────────────────────────

    @Test
    public void recordReader_alternateJsonField_secondWhenFirstAbsent() {
        // primary "tire_pressure_fl" absent; first alternate "tpmsFlPress" absent; second "tiresFLPressure" present
        Records rec = Records.sim("v1", 1000L).put("tiresFLPressure", 31.5);
        SignalCatalog cat = TestCatalog.catalog();
        List<RecordReader.Reading> rs = RecordReader.read(rec.node(), cat, List.of(TestCatalog.P_FL));
        assertEquals(1, rs.size());
        assertEquals("tiresFLPressure", rs.get(0).field);
        assertEquals(31.5, rs.get(0).value, 0.001);
    }

    @Test
    public void recordReader_alternateBeatsAlias() {
        // first alternate "tpmsFlPress" and alias "tirePressureFrontLeftAlias" both present → alternate wins
        Records rec = Records.sim("v1", 1000L)
                .put("tpmsFlPress", 31.0)
                .put("tirePressureFrontLeftAlias", 30.5);
        SignalCatalog cat = TestCatalog.catalog();
        List<RecordReader.Reading> rs = RecordReader.read(rec.node(), cat, List.of(TestCatalog.P_FL));
        assertEquals(1, rs.size());
        assertEquals("tpmsFlPress", rs.get(0).field);
        assertEquals(31.0, rs.get(0).value, 0.001);
    }
}
