// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import org.apache.flink.api.common.ExecutionConfig;
import org.apache.flink.api.java.ClosureCleaner;
import org.apache.flink.util.InstantiationUtil;
import org.junit.Test;

import java.io.Serializable;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

import static com.cms.telemetry.criticalevents.geofence.FenceFixtures.*;
import static org.junit.Assert.*;

/**
 * Every new geofence class survives Flink's serializer path (tasks.md global constraint): the engine captures
 * {@link FenceSource} and {@link FenceEvaluator}; {@link FenceState} is keyed state; rows, rules, geometry and
 * actions travel inside them. Each is checked with {@link InstantiationUtil#serializeObject} round-trip and
 * {@link ClosureCleaner#clean} at {@code RECURSIVE} (the level {@code DataStream.process} uses).
 */
public class FenceSerializabilityTest {

    @SuppressWarnings("unchecked")
    private <T extends Serializable> T roundTrip(T obj) throws Exception {
        ClosureCleaner.clean(obj, ExecutionConfig.ClosureCleanerLevel.RECURSIVE, true);
        byte[] bytes = InstantiationUtil.serializeObject(obj);
        T back = InstantiationUtil.deserializeObject(bytes, getClass().getClassLoader());
        assertNotNull(back);
        return back;
    }

    private static FenceSource loadedSource() {
        FenceSourceTest.FakeScanner scanner = new FenceSourceTest.FakeScanner()
                .then(List.of(circleItem("gf-s1", "V1", "2026-12-01T00:00:00+00:00")));
        FenceSource src = new FenceSource("fences", scanner, bounds());
        src.open(0L);
        return src;
    }

    @Test
    public void fenceGeometryCircleAndPolygon() throws Exception {
        FenceGeometry c = roundTrip(FenceGeometry.circle(47.6062, -122.3321, 1.0));
        assertTrue(c.contains(47.6062, -122.3321));
        FenceGeometry p = roundTrip(FenceGeometry.polygon(List.of(
                new double[]{0, 0}, new double[]{0, 1}, new double[]{1, 1}, new double[]{1, 0})));
        assertTrue(p.contains(0.5, 0.5));
    }

    @Test
    public void activeHours() throws Exception {
        ActiveHours back = roundTrip(ActiveHours.parse(List.of("MON"), "20:00", "06:00"));
        assertEquals("20:00-06:00", back.label());
    }

    @Test
    public void fenceRuleAndBounds() throws Exception {
        FenceRule back = roundTrip(new FenceRule("dwell", Map.of("minutes", 30.0), null));
        assertEquals("critical_event.geofence_dwell", back.eventId());
        assertNotNull(roundTrip(bounds()));
    }

    @Test
    public void fenceRowWithZone() throws Exception {
        FenceRow back = roundTrip(circleRow("gf-n01", "Depot", 2L, List.of(enterRule()), LONDON));
        assertEquals("gf-n01", back.geofenceId);
        assertEquals(LONDON, back.timezone);
        assertEquals(2L, back.version);
    }

    @Test
    public void fenceRowParseResultAndRefusal() throws Exception {
        Map<String, software.amazon.awssdk.services.dynamodb.model.AttributeValue> item =
                circleItem("gf-x1", "V1", "2026-12-01T00:00:00+00:00");
        item.put("name", s("<bad>"));
        FenceRow.ParseResult res = roundTrip(FenceRow.parse(item, bounds()));
        assertNull(res.row);
        FenceRefusal r = roundTrip(res.refusals.get(0));
        assertEquals("gf-x1", r.geofenceId);
    }

    @Test
    public void fenceSourceLoadedAndItsSnapshot() throws Exception {
        FenceSource back = roundTrip(loadedSource());
        assertNotNull(back);
        FenceSource.Snapshot snap = roundTrip(loadedSource().current(0L));
        assertEquals(1, snap.size());
        assertNotNull(roundTrip(snap.lookup("V1", null)));
    }

    @Test
    public void fenceSourceBeforeOpen() throws Exception {
        assertNotNull(roundTrip(new FenceSource("fences", new FenceSourceTest.FakeScanner(), bounds())));
    }

    @Test
    public void fenceStateAfterObservations() throws Exception {
        FenceState st = FenceState.fromOpenMarker("critical_event.geofence_enter", 3L);
        st.observe(0L, FenceState.Side.OUTSIDE);
        FenceState back = roundTrip(st);
        assertEquals(FenceState.Side.INSIDE, back.getSide());
        assertEquals(1, back.getPendingCount());
        assertEquals(3L, back.getFenceVersion());
    }

    @Test
    public void fenceEvaluatorReadingAndAction() throws Exception {
        FenceEvaluator ev = roundTrip(new FenceEvaluator());
        FenceReading r = roundTrip(in(0L));
        Map<String, FenceState> states = new HashMap<>();
        List<FenceRow> f = List.of(circleRow("gf-n01", "Depot", 1L, List.of(enterRule()), null));
        ev.evaluate(out(0L), states, f);
        ev.evaluate(out(15_000L), states, f);
        ev.evaluate(in(30_000L), states, f);
        List<FenceAction> acts = ev.evaluate(in(45_000L), states, f);
        FenceAction a = roundTrip(acts.get(0));
        assertEquals("critical_event.geofence_enter@gf-n01", a.subject());
        assertNotNull(r);
    }
}
