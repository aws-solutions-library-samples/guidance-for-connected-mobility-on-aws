// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import org.junit.Test;

import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;

import static com.cms.telemetry.criticalevents.geofence.FenceFixtures.*;
import static org.junit.Assert.*;

/**
 * Tests for {@link FenceState} and the side bookkeeping in {@link FenceEvaluator} (spec D4; T2.2 → T3.2).
 *
 * <p>Mutations these catch:
 * <ol>
 *   <li>"hysteresis 1 reading" (T3.2's named mutation) → {@link #oneReadingJumpDoesNothing}</li>
 *   <li>"accept older store-and-forward readings" → {@link #storeAndForwardOlderReadingIgnored}</li>
 *   <li>"open an episode on a learned side" → {@link #silentLearnOpensNoEpisode}</li>
 *   <li>"keep state on a version change" → {@link #versionChangeClosesOpenEpisodesAndResets}</li>
 * </ol>
 */
public class FenceStateTest {

    private static final FenceState.Side IN = FenceState.Side.INSIDE;
    private static final FenceState.Side OUT = FenceState.Side.OUTSIDE;

    private static FenceState learnedOutside() {
        FenceState st = FenceState.unknown(1L);
        st.observe(0L, OUT);
        assertEquals(FenceState.Transition.LEARNED, st.observe(15_000L, OUT));
        return st;
    }

    @Test
    public void constants() {
        assertEquals(2, FenceState.HYSTERESIS_READINGS);
        assertEquals(1_000L, FenceState.MIN_READING_SPACING_MS);
    }

    @Test
    public void newStateIsUnknown() {
        FenceState st = FenceState.unknown(7L);
        assertEquals(FenceState.Side.UNKNOWN, st.getSide());
        assertEquals(7L, st.getFenceVersion());
        assertNull(st.getPendingSide());
        assertEquals(0, st.getPendingCount());
        assertEquals(Long.MIN_VALUE, st.getLastReadingCarMs());
        assertEquals(Set.of(), st.getOpenEventIds());
    }

    @Test
    public void noArgConstructorForFlinkPojo() {
        assertNotNull(new FenceState());
    }

    // ── hysteresis ────────────────────────────────────────────────────────────

    @Test
    public void twoReadingHysteresisChangesSideOnSecondReading() {
        FenceState st = learnedOutside();

        assertEquals(FenceState.Transition.NONE, st.observe(30_000L, IN));
        assertEquals(OUT, st.getSide());
        assertEquals(IN, st.getPendingSide());
        assertEquals(1, st.getPendingCount());

        assertEquals(FenceState.Transition.ENTERED, st.observe(45_000L, IN));
        assertEquals(IN, st.getSide());
        assertEquals(45_000L, st.getSideSinceCarMs());
        assertNull(st.getPendingSide());
        assertEquals(0, st.getPendingCount());

        st.observe(60_000L, OUT);
        assertEquals(FenceState.Transition.EXITED, st.observe(75_000L, OUT));
        assertEquals(OUT, st.getSide());
        assertEquals(75_000L, st.getSideSinceCarMs());
    }

    @Test
    public void oneReadingJumpDoesNothing() {
        FenceState st = learnedOutside();
        assertEquals(FenceState.Transition.NONE, st.observe(30_000L, IN));
        assertEquals(FenceState.Transition.NONE, st.observe(45_000L, OUT));
        assertEquals("a reading on the current side resets pending", 0, st.getPendingCount());
        assertNull(st.getPendingSide());
        assertEquals(FenceState.Transition.NONE, st.observe(60_000L, OUT));
        assertEquals(FenceState.Transition.NONE, st.observe(75_000L, IN));
        assertEquals(OUT, st.getSide());
        assertEquals(15_000L, st.getSideSinceCarMs());
    }

    @Test
    public void oneReadingJumpThroughEvaluatorOpensNothing() {
        FenceEvaluator ev = new FenceEvaluator();
        Map<String, FenceState> states = new HashMap<>();
        List<FenceRow> fences = List.of(circleRow("gf-n01", "Depot", 1L,
                List.of(enterRule(), exitRule()), null));
        ev.evaluate(out(0L), states, fences);
        ev.evaluate(out(15_000L), states, fences);
        assertEquals(List.of(), ev.evaluate(in(30_000L), states, fences));
        assertEquals(List.of(), ev.evaluate(out(45_000L), states, fences));
        assertEquals(List.of(), ev.evaluate(in(60_000L), states, fences));
        assertEquals(List.of(), ev.evaluate(out(75_000L), states, fences));
        assertEquals(OUT, states.get("gf-n01").getSide());
    }

    // ── which readings count ──────────────────────────────────────────────────

    @Test
    public void validLocationBounds() {
        assertTrue(FenceEvaluator.validLocation(90.0, 180.0));
        assertTrue(FenceEvaluator.validLocation(-90.0, -180.0));
        assertTrue(FenceEvaluator.validLocation(0.0, 0.0));
        assertFalse(FenceEvaluator.validLocation(90.0001, 0.0));
        assertFalse(FenceEvaluator.validLocation(0.0, 180.0001));
        assertFalse(FenceEvaluator.validLocation(0.0, -180.0001));
        assertFalse(FenceEvaluator.validLocation(Double.NaN, 0.0));
        assertFalse(FenceEvaluator.validLocation(0.0, Double.POSITIVE_INFINITY));
        assertFalse(FenceEvaluator.validLocation(null, 0.0));
        assertFalse(FenceEvaluator.validLocation(0.0, null));
    }

    @Test
    public void invalidLocationIgnoredNotCountedNotReset() {
        FenceEvaluator ev = new FenceEvaluator();
        Map<String, FenceState> states = new HashMap<>();
        List<FenceRow> fences = List.of(circleRow("gf-n01", "Depot", 1L, List.of(enterRule()), null));
        ev.evaluate(out(0L), states, fences);
        ev.evaluate(out(15_000L), states, fences);
        assertEquals(List.of(), ev.evaluate(in(30_000L), states, fences));

        assertEquals(List.of(), ev.evaluate(new FenceReading("V1", 45_000L, Double.NaN, IN_LNG), states, fences));
        assertEquals(List.of(), ev.evaluate(new FenceReading("V1", 46_000L, 91.0, IN_LNG), states, fences));
        assertEquals(List.of(), ev.evaluate(new FenceReading("V1", 47_000L, IN_LAT, 181.0), states, fences));
        assertEquals(List.of(), ev.evaluate(new FenceReading("V1", 48_000L, null, null), states, fences));
        FenceState st = states.get("gf-n01");
        assertEquals("invalid readings neither count nor reset", 1, st.getPendingCount());
        assertEquals(30_000L, st.getLastReadingCarMs());

        List<FenceAction> acts = ev.evaluate(in(60_000L), states, fences);
        assertEquals(1, acts.size());
        assertEquals(FenceAction.Kind.OPEN, acts.get(0).kind);
        assertEquals(60_000L, acts.get(0).carTimeMs);
    }

    @Test
    public void storeAndForwardOlderReadingIgnored() {
        FenceState st = FenceState.unknown(1L);
        st.observe(100_000L, OUT);
        st.observe(115_000L, OUT);   // LEARNED OUTSIDE
        assertEquals(FenceState.Transition.NONE, st.observe(130_000L, IN));
        assertEquals(1, st.getPendingCount());

        assertEquals(FenceState.Transition.NONE, st.observe(120_000L, IN));
        assertEquals("older reading not counted", 1, st.getPendingCount());
        assertEquals(130_000L, st.getLastReadingCarMs());

        assertEquals(FenceState.Transition.NONE, st.observe(125_000L, OUT));
        assertEquals("older reading does not reset pending either", 1, st.getPendingCount());

        assertEquals(FenceState.Transition.ENTERED, st.observe(145_000L, IN));
    }

    @Test
    public void readingsUnder1sApartIgnored() {
        FenceState st = learnedOutside();
        st.observe(30_000L, IN);
        assertEquals(FenceState.Transition.NONE, st.observe(30_000L, IN));    // duplicate
        assertEquals(FenceState.Transition.NONE, st.observe(30_999L, IN));    // 999 ms
        assertEquals(1, st.getPendingCount());
        assertEquals(FenceState.Transition.ENTERED, st.observe(31_000L, IN)); // exactly 1 s
    }

    // ── cold start ────────────────────────────────────────────────────────────

    @Test
    public void coldStartFromOpenMarkers() {
        FenceState enter = FenceState.fromOpenMarker("critical_event.geofence_enter", 3L);
        assertEquals(IN, enter.getSide());
        assertEquals(3L, enter.getFenceVersion());
        assertEquals(Set.of("critical_event.geofence_enter"), enter.getOpenEventIds());

        FenceState dwell = FenceState.fromOpenMarker("critical_event.geofence_dwell", 3L);
        assertEquals(IN, dwell.getSide());
        assertEquals(Set.of("critical_event.geofence_dwell"), dwell.getOpenEventIds());

        FenceState exit = FenceState.fromOpenMarker("critical_event.geofence_exit", 3L);
        assertEquals(OUT, exit.getSide());
        assertEquals(Set.of("critical_event.geofence_exit"), exit.getOpenEventIds());
    }

    @Test
    public void coldStartInsideMarkerExitsOnTwoOutsideReadings() {
        FenceState st = FenceState.fromOpenMarker("critical_event.geofence_enter", 1L);
        assertEquals(FenceState.Transition.NONE, st.observe(0L, OUT));
        assertEquals(FenceState.Transition.EXITED, st.observe(15_000L, OUT));
    }

    @Test
    public void silentLearnOpensNoEpisode() {
        FenceState st = FenceState.unknown(1L);
        assertEquals(FenceState.Transition.NONE, st.observe(0L, IN));
        assertEquals(FenceState.Transition.LEARNED, st.observe(15_000L, IN));
        assertEquals(IN, st.getSide());

        FenceEvaluator ev = new FenceEvaluator();
        Map<String, FenceState> states = new HashMap<>();
        List<FenceRow> fences = List.of(circleRow("gf-n01", "Depot", 1L,
                List.of(enterRule(), exitRule()), null));
        assertEquals(List.of(), ev.evaluate(in(0L), states, fences));
        assertEquals("no episode for a side learned at cold start", List.of(), ev.evaluate(in(15_000L), states, fences));
        assertEquals(IN, states.get("gf-n01").getSide());
        assertEquals(Set.of(), states.get("gf-n01").getOpenEventIds());
    }

    @Test
    public void unknownLearnsFromLastTwoAgreeingReadings() {
        FenceState st = FenceState.unknown(1L);
        st.observe(0L, IN);
        assertEquals(FenceState.Transition.NONE, st.observe(15_000L, OUT));
        assertEquals(FenceState.Side.UNKNOWN, st.getSide());
        assertEquals(FenceState.Transition.LEARNED, st.observe(30_000L, OUT));
        assertEquals(OUT, st.getSide());
    }

    // ── fence changes ─────────────────────────────────────────────────────────

    @Test
    public void versionChangeClosesOpenEpisodesAndResets() {
        FenceEvaluator ev = new FenceEvaluator();
        Map<String, FenceState> states = new HashMap<>();
        List<FenceRow> v1 = List.of(circleRow("gf-n01", "Depot", 1L, List.of(enterRule()), null));
        ev.evaluate(out(0L), states, v1);
        ev.evaluate(out(15_000L), states, v1);
        ev.evaluate(in(30_000L), states, v1);
        assertEquals(1, ev.evaluate(in(45_000L), states, v1).size());   // OPEN geofence_enter
        assertEquals(Set.of("critical_event.geofence_enter"), states.get("gf-n01").getOpenEventIds());

        List<FenceRow> v2 = List.of(circleRow("gf-n01", "Depot", 2L, List.of(enterRule()), null));
        List<FenceAction> acts = ev.evaluate(in(60_000L), states, v2);

        assertEquals(1, acts.size());
        FenceAction close = acts.get(0);
        assertEquals(FenceAction.Kind.CLOSE, close.kind);
        assertEquals("critical_event.geofence_enter", close.eventId);
        assertEquals("critical_event.geofence_enter@gf-n01", close.subject());
        assertEquals("CLOSED_FENCE_CHANGED", close.closeStatus);
        assertEquals(60_000L, close.carTimeMs);

        FenceState st = states.get("gf-n01");
        assertEquals(FenceState.Side.UNKNOWN, st.getSide());
        assertEquals(2L, st.getFenceVersion());
        assertEquals(Set.of(), st.getOpenEventIds());
        assertEquals("the reading is observed by the reset state", 1, st.getPendingCount());

        assertEquals("new version's side is learned silently", List.of(), ev.evaluate(in(75_000L), states, v2));
        assertEquals(IN, states.get("gf-n01").getSide());
    }

    @Test
    public void deletedFenceClosesOpenEpisodesAndDropsState() {
        FenceEvaluator ev = new FenceEvaluator();
        Map<String, FenceState> states = new HashMap<>();
        states.put("gf-n09", FenceState.fromOpenMarker("critical_event.geofence_exit", 4L));

        List<FenceAction> acts = ev.evaluate(in(0L), states, List.of());

        assertEquals(1, acts.size());
        assertEquals(FenceAction.Kind.CLOSE, acts.get(0).kind);
        assertEquals("critical_event.geofence_exit@gf-n09", acts.get(0).subject());
        assertEquals("CLOSED_FENCE_CHANGED", acts.get(0).closeStatus);
        assertFalse(states.containsKey("gf-n09"));
    }

    @Test
    public void markOpenAndClosed() {
        FenceState st = FenceState.unknown(1L);
        st.markOpen("critical_event.geofence_exit");
        assertEquals(Set.of("critical_event.geofence_exit"), st.getOpenEventIds());
        st.markClosed("critical_event.geofence_exit");
        assertEquals(Set.of(), st.getOpenEventIds());
    }
}
