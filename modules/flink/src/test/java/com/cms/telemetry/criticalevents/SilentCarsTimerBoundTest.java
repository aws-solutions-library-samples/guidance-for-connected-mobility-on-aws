// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import org.junit.Test;

import java.util.List;

import static org.junit.Assert.*;

/**
 * Spec risk row "a car going silent must not leave timers forever" (T6.6b): 10 000 cars each send one TRUE reading
 * of an {@code absence} row and go silent. At most one absence timer per car, each fires once, and once the episodes
 * expire no timer is left.
 */
public class SilentCarsTimerBoundTest {

    private static final int CARS = 10_000;
    private static final long T0 = 1_700_000_000_000L;
    private static final long P0 = T0 + 500L;
    private static final String ABS = "critical_event.absence_fixture";

    @Test
    public void tenThousandSilentCars_oneTimerEach_allFireOnce_noneLeft() throws Exception {
        try (EngineHarness e = EngineHarness.start("silent-cars",
                EngineHarness.rules(List.of(CriticalEventEngineAbsenceTest.absenceRow())))) {
            for (int i = 0; i < CARS; i++) {
                e.feed(Records.sim("V-" + i, T0).put("coolant_temp", 260), P0);
            }
            assertEquals("one absence timer per car", CARS, e.h.numProcessingTimeTimers());
            assertEquals(0, e.store.calls.getOrDefault("open", 0).intValue());

            e.advanceTo(P0 + 30_000L);
            assertEquals("every car's timer fired once", CARS, e.store.calls.get("open").intValue());
            for (int i = 0; i < CARS; i += 997) {
                assertEquals("V-" + i, 1, e.store.notifiedCount("V-" + i, ABS));
            }
            assertEquals("only the episodes' expiry timers remain", CARS, e.h.numProcessingTimeTimers());

            // Past max_open_ms (12 h): every episode expires, no sweep is re-registered, no absence timer re-arms
            e.advanceTo(P0 + 30_000L + 43_200_000L + 2L);
            assertEquals(0, e.h.numProcessingTimeTimers());
            assertEquals("no second fire", CARS, e.store.calls.get("open").intValue());
            assertEquals(Episode.Status.EXPIRED, e.store.episodes("V-0", ABS).get(0).status);
        }
    }

    /**
     * Review C1: cars that keep reporting TRUE while another episode of the car is open (the {@code crash_stopped} +
     * {@code crash_silent} case). Each car holds a constant number of timers however many readings it sends, before
     * and after the replaced absence timers' times pass.
     */
    @Test
    public void talkingCarsWithOpenEpisode_timersStayConstant() throws Exception {
        int cars = 50;
        int readings = 300;
        com.fasterxml.jackson.databind.node.ObjectNode cond = CriticalEventEngineAbsenceTest.absenceRow();
        cond.put("event_id", "critical_event.condition_fixture").put("rule_type", "condition").remove("absence_ms");
        try (EngineHarness e = EngineHarness.start("talking-cars",
                EngineHarness.rules(List.of(CriticalEventEngineAbsenceTest.absenceRow(), cond)))) {
            for (int r = 0; r < readings; r++) {
                for (int i = 0; i < cars; i++) {
                    e.feed(Records.sim("V-" + i, T0 + r * 1_000L).put("coolant_temp", 260), P0 + r * 1_000L);
                }
            }
            assertEquals("per car: the condition expiry + one absence timer", 2 * cars, e.h.numProcessingTimeTimers());
            e.advanceTo(P0 + readings * 1_000L + 30_000L);
            assertEquals("per car: two expiry timers + one sweep", 3 * cars, e.h.numProcessingTimeTimers());
            e.advanceTo(P0 + 2L * CriticalEventEngine.EXPIRY_SWEEP_INTERVAL_MS + readings * 1_000L);
            assertEquals(0, e.h.numProcessingTimeTimers());
        }
    }

    /**
     * Geofencing T7.1 (spec D6 timer bound): 2 000 cars, each with a vehicle-scoped arrival fence (08:00-10:00 UTC
     * daily), report once outside before the window and go silent. One arrival timer per car; each fires once at the
     * deadline and opens one missed arrival; after that a car holds its episode's expiry timer and one arrival timer
     * (the clear at the next window's start), never more.
     */
    @Test
    public void silentCarsWithAnArrivalFence_oneArrivalTimerEach() throws Exception {
        int cars = 2_000;
        long mon0700 = 1_799_046_000_000L;   // 2027-01-04T07:00:00Z
        long mon1000 = mon0700 + 3 * 3_600_000L;
        String id = "silent-cars-arrival";
        java.util.List<java.util.Map<String, software.amazon.awssdk.services.dynamodb.model.AttributeValue>> fences =
                new java.util.ArrayList<>();
        for (int i = 0; i < cars; i++) {
            fences.add(CriticalEventEngineArrivalTest.arrivalFence("gf-a" + i, "V-" + i, "vehicle",
                    CriticalEventEngineArrivalTest.arrivalRule("08:00", "10:00", "120")));
        }
        InMemoryEpisodeStore store = InMemoryEpisodeStore.register(id);
        FixedRuleSource.set(id, TestCatalog.catalog(), List.of());
        CriticalEventEngineFenceTest.SwitchScanner.ROWS.put(id, fences);
        CriticalEventEngineFenceTest.SwitchScanner.RULES.put(id, CriticalEventEngineFenceTest.catalogRows(true, null));
        CriticalEventEngineFenceTest.SwitchScanner.FAIL.put(id, false);
        CriticalEventEngineFenceTest.SwitchScanner.RULE_SCANS.put(id, 0);
        com.cms.telemetry.criticalevents.geofence.FenceSource fs =
                com.cms.telemetry.criticalevents.geofence.FenceSource.reloadingBounds("fences",
                        new CriticalEventEngineFenceTest.SwitchScanner(id), "rules",
                com.cms.telemetry.criticalevents.geofence.FenceSource.DirectExecutor.INSTANCE);
        CriticalEventEngine engine = new CriticalEventEngine(FixedRuleSource.ref(id), InMemoryEpisodeStore.factory(id),
                vehicleId -> null, null, fs, null);
        org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness<String, String, String> h =
                new org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness<>(
                        new org.apache.flink.streaming.api.operators.KeyedProcessOperator<>(engine),
                        CriticalEventEngine.VEHICLE_ID, org.apache.flink.api.common.typeinfo.Types.STRING);
        h.open();
        try {
            for (int r = 0; r < 2; r++) {
                long t = mon0700 + r * 15_000L;
                h.setStateTtlProcessingTime(t + 500L);
                h.setProcessingTime(t + 500L);
                for (int i = 0; i < cars; i++) {
                    h.processElement(Records.sim("V-" + i, t).put("lat", 47.6242).put("lng", -122.3321).json(), t + 500L);
                }
            }
            assertEquals("one arrival timer per car", cars, h.numProcessingTimeTimers());
            h.setStateTtlProcessingTime(mon1000 + 1_000L);
            h.setProcessingTime(mon1000 + 1_000L);
            for (int i = 0; i < cars; i += 199) {
                assertEquals("V-" + i, 1,
                        store.episodes("V-" + i, "critical_event.geofence_missed_arrival@gf-a" + i).size());
            }
            assertEquals("per car: the episode's expiry + one arrival timer", 2 * cars, h.numProcessingTimeTimers());
        } finally {
            h.close();
        }
    }
}
