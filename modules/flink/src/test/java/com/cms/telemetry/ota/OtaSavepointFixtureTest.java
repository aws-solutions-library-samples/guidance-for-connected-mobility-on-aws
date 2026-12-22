// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

import java.io.ByteArrayOutputStream;
import java.io.DataOutputStream;
import java.io.File;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.util.Arrays;
import java.util.List;

import org.apache.flink.runtime.checkpoint.OperatorSubtaskState;
import org.apache.flink.streaming.util.AbstractStreamOperatorTestHarness;
import org.apache.flink.streaming.util.OperatorSnapshotUtil;
import org.junit.Rule;
import org.junit.Test;
import org.junit.rules.TemporaryFolder;

import com.cms.telemetry.ota.SavepointScenarios.Scenario;

/**
 * Restores each committed OTA savepoint fixture (spec R-C2, R4; T5.4j) into a fresh harness and checks the restored
 * operator: every state descriptor holds the snapshotted values, each value re-serializes to the bytes the fixture
 * stored (a codec write changed without a version bump fails), and the probe inputs produce exactly what the
 * never-snapshotted operator produces for them. A missing fixture fails.
 */
public class OtaSavepointFixtureTest {

    @Rule
    public TemporaryFolder tmp = new TemporaryFolder();

    private static Scenario scenario(String uid) {
        for (Scenario s : SavepointScenarios.ALL) {
            if (s.uid.equals(uid)) {
                return s;
            }
        }
        throw new AssertionError("no scenario " + uid);
    }

    private static void check(String uid) throws Exception {
        Scenario s = scenario(uid);
        assertTrue("savepoint fixture missing: " + s.file() + " (regenerate per its README)", s.file().isFile());
        byte[] fixture = SavepointScenarios.read(s.file());

        OperatorSubtaskState state = OperatorSnapshotUtil.readStateHandle(s.file().getPath());
        AbstractStreamOperatorTestHarness<?> restored = s.restored(state);
        try {
            s.assertRestored(restored, fixture);
            AbstractStreamOperatorTestHarness<?> live = s.driven();
            List<String> expected;
            try {
                expected = s.probe(live);
            } finally {
                live.close();
            }
            assertEquals("restored " + uid + " behaves as the snapshotted operator", expected, s.probe(restored));
        } finally {
            restored.close();
        }
    }

    @Test
    public void everyFixtureIsAnOperatorUidOfItsJob() {
        for (Scenario s : SavepointScenarios.ALL) {
            assertTrue(s.uid, OtaSyncProcessor.OPERATOR_UIDS.contains(s.uid)
                    || OtaStatusProcessor.OPERATOR_UIDS.contains(s.uid));
        }
        assertEquals(4, SavepointScenarios.ALL.size());
    }

    @Test
    public void syncWaveAdmissionRestores() throws Exception {
        check("ota-sync-wave-admission");
    }

    @Test
    public void restoredWaveAdmissionReoffersWithoutReadmittingAndKeepsTheHaltedWaveClosed() throws Exception {
        Scenario s = scenario("ota-sync-wave-admission");
        assertTrue("savepoint fixture missing: " + s.file(), s.file().isFile());
        AbstractStreamOperatorTestHarness<?> h = s.restored(OperatorSnapshotUtil.readStateHandle(s.file().getPath()));
        try {
            List<String> out = s.probe(h);
            assertTrue(out.get(0), out.get(0).startsWith("V1 again: [publish "));
            assertTrue(out.get(1), out.get(1).startsWith("V3: [publish "));
            assertEquals("V5: []", out.get(2));
            assertFalse("a replayed halt sends no new holdVins HOLD", out.get(3).contains(
                    OtaSyncRecords.thingNameFor(SavepointScenarios.V5)));
            WaveAdmission w1 = SavepointScenarios.value(h, SavepointScenarios.CID + "#1",
                    OtaSyncWaveFunction.ADMISSION);
            assertEquals("V1 re-offered, not admitted twice", Arrays.asList(SavepointScenarios.V1,
                    SavepointScenarios.V2, SavepointScenarios.V3), new java.util.ArrayList<>(w1.admitted().keySet()));
            assertEquals(Long.valueOf(SavepointScenarios.NOW), w1.admittedAt(SavepointScenarios.V1));
        } finally {
            h.close();
        }
    }

    @Test
    public void statusWaveHealthRestores() throws Exception {
        check("ota-status-wave-health");
    }

    @Test
    public void restoredHaltedWaveStaysHaltedWhenItsTimerFires() throws Exception {
        Scenario s = scenario("ota-status-wave-health");
        assertTrue("savepoint fixture missing: " + s.file(), s.file().isFile());
        AbstractStreamOperatorTestHarness<?> h = s.restored(OperatorSnapshotUtil.readStateHandle(s.file().getPath()));
        try {
            List<String> out = s.probe(h);
            assertEquals("halted wave re-arms, cancelled campaign stops", "tick: [] timers=1", out.get(0));
            assertEquals("next " + (SavepointScenarios.NOW + 2 * SavepointScenarios.SLIDE_MS) + " / null",
                    out.get(1));
        } finally {
            h.close();
        }
    }

    @Test
    public void syncVinStageRestores() throws Exception {
        check("ota-sync-vin-stage");
    }

    @Test
    public void restoredVinStageStillSeesTheRunningCampaignAndItsCachedCarState() throws Exception {
        Scenario s = scenario("ota-sync-vin-stage");
        assertTrue("savepoint fixture missing: " + s.file(), s.file().isFile());
        AbstractStreamOperatorTestHarness<?> h = s.restored(OperatorSnapshotUtil.readStateHandle(s.file().getPath()));
        try {
            List<String> out = s.probe(h);
            assertEquals("V1 checkin: [candidate " + SavepointScenarios.V1 + " " + SavepointScenarios.CID
                    + " 1 false 0]", out.get(0));
            assertEquals("V9 checkin: []", out.get(1));
        } finally {
            h.close();
        }
    }

    @Test
    public void statusVehicleStatusRestores() throws Exception {
        check("ota-status-vehicle-status");
    }

    @Test
    public void restoredVehicleStatusForwardsCriticalEventsToEveryKnownWave() throws Exception {
        Scenario s = scenario("ota-status-vehicle-status");
        assertTrue("savepoint fixture missing: " + s.file(), s.file().isFile());
        AbstractStreamOperatorTestHarness<?> h = s.restored(OperatorSnapshotUtil.readStateHandle(s.file().getPath()));
        try {
            List<String> out = s.probe(h);
            assertTrue(out.get(0), out.get(0).contains("wave " + SavepointScenarios.CID + " 1 ")
                    && out.get(0).contains("wave " + SavepointScenarios.CID2 + " 2 "));
            assertEquals("stale statuses: []", out.get(1));
        } finally {
            h.close();
        }
    }

    // ------------------------------------------------------------ unknown format version

    @Test
    public void restoringAStateWhoseCodecFormatVersionIsUnknownFails() throws Exception {
        Scenario s = scenario("ota-sync-wave-admission");
        assertTrue("savepoint fixture missing: " + s.file(), s.file().isFile());
        byte[] bytes = Files.readAllBytes(s.file().toPath());
        byte[] v1 = codecSnapshot("ota.WaveAdmission", 1);
        int at = SavepointScenarios.indexOf(bytes, v1);
        assertTrue("the fixture names codec ota.WaveAdmission v1", at >= 0);
        byte[] v2 = codecSnapshot("ota.WaveAdmission", 2);
        System.arraycopy(v2, 0, bytes, at, v2.length);
        File patched = tmp.newFile("v2.snapshot");
        Files.write(patched.toPath(), bytes);

        AbstractStreamOperatorTestHarness<?> h = s.harness();
        try {
            h.setup();
            h.initializeState(OperatorSnapshotUtil.readStateHandle(patched.getPath()));
            h.open();
            SavepointScenarios.value(h, SavepointScenarios.CID + "#1", OtaSyncWaveFunction.ADMISSION);
            fail("a v2 ota.WaveAdmission snapshot restored into a v1 build");
        } catch (Exception expected) {
            String chain = causes(expected);
            assertTrue(chain, chain.contains("unknown format version 2 of OTA codec ota.WaveAdmission"));
        } finally {
            h.close();
        }
    }

    private static byte[] codecSnapshot(String id, int version) throws Exception {
        ByteArrayOutputStream b = new ByteArrayOutputStream();
        DataOutputStream out = new DataOutputStream(b);
        out.writeUTF(id);
        out.writeInt(version);
        out.flush();
        assertEquals(2 + id.getBytes(StandardCharsets.UTF_8).length + 4, b.size());
        return b.toByteArray();
    }

    private static String causes(Throwable t) {
        StringBuilder sb = new StringBuilder();
        for (Throwable c = t; c != null; c = c.getCause()) {
            sb.append(c.getClass().getSimpleName()).append(": ").append(c.getMessage()).append(" <- ");
        }
        return sb.toString();
    }
}
