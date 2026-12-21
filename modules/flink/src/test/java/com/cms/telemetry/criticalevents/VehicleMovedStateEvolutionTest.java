// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import org.apache.flink.runtime.checkpoint.OperatorSubtaskState;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;
import org.apache.flink.streaming.util.OperatorSnapshotUtil;
import org.junit.After;
import org.junit.Test;

import java.io.File;
import java.util.List;

import static org.junit.Assert.*;

/**
 * Geofencing T7.2: the pre-T7.2 engine's {@code parked-anchor} bytes ({@link VehicleMovedStateV11Scenario#FIXTURE})
 * restore into {@code VehicleMovedState} with {@code lastReadingCarMs} added. The anchor and the hold in progress
 * survive (the tow opens on time, with the distance from the restored anchor), and the new field starts at 0, so the
 * first reading after the restore is taken. Mutant: lastReadingCarMs initialised to Long.MAX_VALUE (every restored
 * car's readings skipped) → fails.
 */
public class VehicleMovedStateEvolutionTest {

    private static final String MOVED = "critical_event.vehicle_moved";
    private KeyedOneInputStreamOperatorTestHarness<String, String, String> h;

    @After
    public void close() throws Exception {
        if (h != null) h.close();
    }

    @Test
    public void v11ParkedAnchorRestoresAndTheHoldContinues() throws Exception {
        File f = new File(VehicleMovedStateV11Scenario.FIXTURE);
        assertTrue("fixture missing: " + f.getAbsolutePath(), f.isFile());
        OperatorSubtaskState state = OperatorSnapshotUtil.readStateHandle(f.getPath());
        String id = "moved-v11-restore";
        InMemoryEpisodeStore store = VehicleMovedStateV11Scenario.register(id);
        h = VehicleMovedStateV11Scenario.harness(id);
        h.setup();
        h.initializeState(state);
        h.open();
        // the hold started at T0 + 15 s; readings at 45 s and 60 s keep it TRUE, 75 s completes it (60 s held)
        VehicleMovedStateV11Scenario.feed(h, 45_000, 3, 0.0, 20.0);
        VehicleMovedStateV11Scenario.feed(h, 60_000, 4, 0.0, 20.0);
        assertTrue(store.episodes(VehicleMovedStateV11Scenario.V, MOVED).isEmpty());
        VehicleMovedStateV11Scenario.feed(h, 75_000, 5, 0.0, 20.0);
        List<InMemoryEpisodeStore.Stored> eps = store.episodes(VehicleMovedStateV11Scenario.V, MOVED);
        assertEquals(1, eps.size());
        assertEquals(VehicleMovedStateV11Scenario.T0 + 75_000, eps.get(0).opened.openedAtCarMs);
        assertEquals("distance from the restored anchor (5 x 300 m)", 1500, eps.get(0).opened.attributes.get("distanceMovedM"));
        assertEquals(12.4, (Double) eps.get(0).opened.attributes.get("peakSpeedMph"), 0.0);
    }
}
