// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertArrayEquals;
import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

import java.io.IOException;
import java.math.BigDecimal;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicLong;

import org.apache.flink.api.common.ExecutionConfig;
import org.apache.flink.api.common.typeinfo.TypeInformation;
import org.apache.flink.api.common.typeutils.TypeSerializer;
import org.apache.flink.api.common.typeutils.TypeSerializerSnapshot;
import org.apache.flink.core.memory.DataInputDeserializer;
import org.apache.flink.core.memory.DataOutputSerializer;
import org.junit.Test;

import com.cms.telemetry.ota.OtaStatusProcessor.CampaignTableWriter;
import com.cms.telemetry.ota.OtaStatusProcessor.Effective;
import com.cms.telemetry.ota.OtaStatusProcessor.Thresholds;
import com.cms.telemetry.ota.OtaStatusProcessor.VinStatusStage;
import com.cms.telemetry.ota.OtaStatusProcessor.WaveHalted;
import com.cms.telemetry.ota.OtaStatusProcessor.WaveStage;
import com.cms.telemetry.ota.OtaStatusRecords.ControlOut;
import com.cms.telemetry.ota.OtaStatusRecords.StatusEvent;
import com.cms.telemetry.ota.OtaStatusRecords.TargetResult;
import com.cms.telemetry.ota.OtaStatusRecords.VinInput;
import com.cms.telemetry.ota.OtaStatusRecords.WaveInput;
import com.cms.telemetry.ota.OtaSyncProcessor.Signal;
import com.cms.telemetry.ota.OtaSyncRecords.Broadcast;
import com.cms.telemetry.ota.OtaSyncRecords.CampaignRow;
import com.cms.telemetry.ota.OtaSyncRecords.Candidate;
import com.cms.telemetry.ota.OtaSyncRecords.CarEvent;
import com.cms.telemetry.ota.OtaSyncRecords.Control;
import com.meridian.ota.v1.InstallRules;
import com.meridian.ota.v1.OtaState;

/**
 * R-C2 codecs: a populated instance (every field non-default) of each OTA state and record class writes, reads back
 * and writes the same bytes; a restored {@link WaveStage} / {@link WaveAdmission} behaves as the original; a snapshot
 * of an unknown format version fails the restore.
 */
public class OtaStateCodecRoundTripTest {

    private static final String TABLE = "cms-staging-ota-campaigns";
    private static final long T0 = 1_765_000_000_000L;
    private static final long WINDOW = 15 * 60_000L;
    private static final long SLIDE = 60_000L;

    private static ExecutionConfig noGenerics() {
        ExecutionConfig cfg = new ExecutionConfig();
        cfg.disableGenericTypes();
        return cfg;
    }

    private static <T> byte[] write(TypeSerializer<T> s, T v) throws IOException {
        DataOutputSerializer out = new DataOutputSerializer(256);
        s.serialize(v, out);
        return out.getCopyOfBuffer();
    }

    /** Writes {@code v}, reads it back (every byte consumed) and checks the read value writes the same bytes. */
    static <T> T roundTrip(TypeInformation<T> info, T v) throws IOException {
        TypeSerializer<T> s = info.createSerializer(noGenerics());
        assertTrue("codec-backed: " + info, s instanceof OtaTypes.CodecSerializer);
        byte[] first = write(s, v);
        T back;
        DataInputDeserializer in = new DataInputDeserializer(first);
        try {
            back = s.deserialize(in);
        } catch (IOException | RuntimeException e) {
            throw new AssertionError(info + ": the written form does not read back", e);
        }
        assertEquals(info + ": every written byte is read", 0, in.available());
        assertArrayEquals(info + ": reads back equal (same written form)", first, write(s, back));
        assertArrayEquals(info + ": copy() is equal", first, write(s, s.copy(v)));
        return back;
    }

    private static String vin(int i) {
        return String.format("MRDN%013d", i);
    }

    // ------------------------------------------------------------------ WaveStage

    /** Every WaveStage data field set to a non-default value. */
    static WaveStage populatedStage() {
        WaveStage w = new WaveStage("camp-9", 3, new Thresholds(0.25, 0.07, 900_001L, 60_001L, 1_800_001L, 4L, 2L,
                3_600_001L), new CampaignTableWriter(TABLE), OtaStatusWaveFunction.BufferedOutputs.INSTANCE);
        w.onAdmitted(vin(2));
        w.onAdmitted(vin(1)); // admission order differs from key order
        w.onCarState(vin(1), OtaState.OTA_STATE_INSTALLED, T0 + 5, T0 - 3);
        w.onCarState(vin(2), OtaState.OTA_STATE_DOWNLOADING, T0 + 7);
        w.onCriticalEvent(vin(1), T0 + 11, "k:ep-b");
        w.onCriticalEvent(vin(1), T0 + 13, "k:ep-a"); // insertion order differs from sorted order
        w.halted = true;
        w.stalled.add(vin(2));
        w.effective = new Effective(new BigDecimal("0.150000"), 9L, 3L, 120_000L, 0.04);
        w.readyDone = true;
        w.haltRecord = new WaveHalted("camp-9", 3, T0 + 17, "FAILURE_RATE", T0 + 19);
        w.haltHoldVins = new ArrayList<>(List.of(vin(2), vin(1)));
        w.haltConfirmed = true;
        w.reopenedAtMs = T0 + 23;
        return w;
    }

    @Test
    public void waveStageRoundTripsEveryField() throws Exception {
        WaveStage w = populatedStage();
        WaveStage back = roundTrip(TypeInformation.of(WaveStage.class), w);
        assertFalse("behaviour objects are not state", back.attached());
        assertEquals(List.of(vin(2), vin(1)), new ArrayList<>(back.admitted));
        assertEquals(OtaState.OTA_STATE_INSTALLED, back.state.get(vin(1)));
        assertEquals(Long.valueOf(T0 + 5), back.installedAtMs.get(vin(1)));
        assertEquals(List.of(T0 + 11, T0 + 13), back.criticalEvents.get(vin(1)));
        assertEquals(new BigDecimal("0.150000"), back.effective.maxFailureRate);
        assertEquals(Long.valueOf(9L), back.effective.maxCriticalEvents);
        assertEquals("FAILURE_RATE", back.haltRecord.reason);
        assertEquals(T0 + 17, back.haltRecord.decidedAtMs);
        assertEquals(T0 + 19, back.haltRecord.holdIssuedAtMs);
        assertEquals(List.of(vin(2), vin(1)), back.haltHoldVins);
        assertEquals(Long.valueOf(T0 - 3), back.installedAtCarMs.get(vin(1)));
        assertEquals(List.of("k:ep-b", "k:ep-a"), new ArrayList<>(back.criticalKeys.get(vin(1))));
        assertEquals(T0 + 23, back.reopenedAtMs);
        assertTrue(back.halted && back.readyDone && back.haltConfirmed);
        assertEquals(1_800_001L, back.thresholds.stallMs);
    }

    @Test
    public void waveStageWithNullOptionalsRoundTrips() throws Exception {
        WaveStage w = new WaveStage("camp-1", 1, new Thresholds(0.2, 0.05, WINDOW, SLIDE),
                new CampaignTableWriter(TABLE), OtaStatusWaveFunction.BufferedOutputs.INSTANCE);
        w.effective = new Effective(new BigDecimal("0.2"), null, 1L, 0L, 0.05);
        WaveStage back = roundTrip(TypeInformation.of(WaveStage.class), w);
        assertNull(back.effective.maxCriticalEvents);
        assertNull(back.haltRecord);
        assertNull(back.haltHoldVins);
    }

    @Test
    public void aStageReadFromStateRefusesToEvaluateBeforeAttach() throws Exception {
        WaveStage back = roundTrip(TypeInformation.of(WaveStage.class), populatedStage());
        try {
            back.evaluate(new FakeCampaignTable(new AtomicLong(T0)), T0, () -> T0);
            fail("evaluate before attach must throw");
        } catch (IllegalStateException expected) {
            assertTrue(expected.getMessage().contains("attach"));
        }
    }

    private static WaveStage haltingStage() {
        WaveStage w = new WaveStage("camp-1", 1, new Thresholds(0.2, 0.05, WINDOW, SLIDE),
                new CampaignTableWriter(TABLE), OtaStatusWaveFunction.BufferedOutputs.INSTANCE);
        for (int i = 0; i < 10; i++) { // OtaStatusGapsTest.cars(w, 10, 3, DOWNLOADING, T0)
            w.onAdmitted(vin(i));
            w.onCarState(vin(i), i < 3 ? OtaState.OTA_STATE_FAILED : OtaState.OTA_STATE_DOWNLOADING, T0 + i * 1_000L);
        }
        return w;
    }

    private static WaveStage restore(WaveStage w) throws IOException {
        WaveStage back = roundTrip(TypeInformation.of(WaveStage.class), w);
        back.attach(new CampaignTableWriter(TABLE), OtaStatusWaveFunction.BufferedOutputs.INSTANCE);
        return back;
    }

    @Test
    public void aRestoredStageEvaluatesAsTheOriginal() throws Exception {
        WaveStage original = haltingStage();
        WaveStage restored = restore(haltingStage());
        AtomicLong c1 = new AtomicLong(T0 + WINDOW);
        AtomicLong c2 = new AtomicLong(T0 + WINDOW);
        FakeCampaignTable d1 = new FakeCampaignTable(c1);
        FakeCampaignTable d2 = new FakeCampaignTable(c2);
        ControlOut a = OtaStatusWaveFunction.evaluate(original, d1, T0 + WINDOW, c1::get);
        ControlOut b = OtaStatusWaveFunction.evaluate(restored, d2, T0 + WINDOW, c2::get);
        assertNotNull(a);
        assertEquals(a.key, b.key);
        assertEquals("same halt and holdVins", a.json, b.json);
        assertEquals(d1.attempted.size(), d2.attempted.size());
    }

    @Test
    public void aStageRestoredAfterItsHaltRepublishesTheSameHalt() throws Exception {
        // OtaStatusGapsTest.aRestoredStageRepublishesTheSameHaltAndReplayIsIdempotent, through the Flink codec.
        AtomicLong clock = new AtomicLong(T0 + WINDOW);
        FakeCampaignTable ddb = new FakeCampaignTable(clock);
        WaveStage w = haltingStage();
        ControlOut first = OtaStatusWaveFunction.evaluate(w, ddb, T0 + WINDOW, clock::get);
        assertNotNull(first);
        WaveStage restored = restore(w);
        clock.addAndGet(3_600_000);
        ControlOut r1 = OtaStatusWaveFunction.evaluate(restored, ddb, T0 + WINDOW + SLIDE, clock::get);
        assertNotNull(r1);
        assertEquals("same holdIssuedAtMs and holdVins after restore", first.json, r1.json);
        assertEquals("no second halt write", 1, ddb.attempted.size());
        restored.confirmHaltPublished(OtaSyncRecords.parseControl(first.json).holdIssuedAtMs);
        WaveStage again = restore(restored);
        assertNull("confirmation survives a restore",
                OtaStatusWaveFunction.evaluate(again, ddb, T0 + WINDOW + 2 * SLIDE, clock::get));
    }

    // --------------------------------------------------------------- other state

    @Test
    public void vinStatusStageRoundTripsAndKeepsSeqDecisions() throws Exception {
        VinStatusStage s = new VinStatusStage();
        StatusEvent a = new StatusEvent(vin(1), "off-a", "camp-1", OtaState.OTA_STATE_DOWNLOADING, 5, 1, 1, "X");
        StatusEvent b = new StatusEvent(vin(1), "off-b", "camp-2", OtaState.OTA_STATE_DOWNLOADING, 7, 1, 1, "X");
        s.onStatus(a.toProto());
        s.onStatus(b.toProto());
        VinStatusStage back = roundTrip(TypeInformation.of(VinStatusStage.class), s);
        assertEquals(OtaStatusProcessor.SeqDecision.DROP_DUPLICATE, back.onStatus(a.toProto()));
        assertEquals(OtaStatusProcessor.SeqDecision.DROP_OUT_OF_ORDER, back.onStatus(
                new StatusEvent(vin(1), "off-b", "camp-2", OtaState.OTA_STATE_DOWNLOADING, 6, 1, 1, "X").toProto()));
    }

    @Test
    public void waveAdmissionRoundTripsEveryFieldAndDecidesAsTheOriginal() throws Exception {
        OtaWaveAdmissionTest.CountingMetrics m = new OtaWaveAdmissionTest.CountingMetrics();
        OtaMetrics prev = OtaSyncMetrics.bind(m);
        try {
            WaveAdmission w = new WaveAdmission("camp-1", 2, 3.5, 3, 4, OtaSyncMetrics.BOUND);
            w.onWaveOpened(T0, T0 + 1);
            w.offer(vin(2), T0 + 2);
            w.offer(vin(1), T0 + 3);
            w.halt(T0 + 2, T0 + 9, T0 + 10);
            w.onWaveOpened(T0 + 20, T0 + 21); // reopened: halted false again, open true, haltHoldIssuedAtMs set
            w.offer(vin(3), T0 + 22);         // tokens fractional, lastRefillMs moved
            WaveAdmission back = roundTrip(TypeInformation.of(WaveAdmission.class), w);
            assertEquals(List.of(vin(2), vin(1), vin(3)), new ArrayList<>(back.admitted().keySet()));
            assertEquals(w.tokens, back.tokens, 0.0);
            assertEquals(T0 + 9, back.haltHoldIssuedAtMs);
            for (long t = T0 + 23; t < T0 + 4_000; t += 250) {
                assertEquals("same decision at " + t, w.offer(vin((int) (t % 7)), t), back.offer(vin((int) (t % 7)), t));
            }
            assertEquals(w.cancel(), back.cancel());
            WaveAdmission cancelled = roundTrip(TypeInformation.of(WaveAdmission.class), back);
            assertTrue(cancelled.isCancelled());
        } finally {
            OtaSyncMetrics.restore(prev);
        }
    }

    @Test
    public void syncVinStateRoundTrips() throws Exception {
        HashSet<String> terminal = new HashSet<>(List.of("camp-b", "camp-a"));
        assertEquals(terminal, roundTrip(OtaTypes.stringSet(), terminal));
        Signal s = roundTrip(TypeInformation.of(Signal.class), new Signal(12.5, T0 + 3));
        assertEquals(12.5, s.value, 0.0);
        assertEquals(T0 + 3, s.carTimeMs);
    }

    // ------------------------------------------------------------ stream records

    static Control control() {
        return new Control(Control.WAVE_HALTED, "camp-1", 4, T0 + 1, T0 + 2, T0 + 3, "c2lnbmVk",
                List.of(vin(2), vin(1)));
    }

    static CampaignRow row() {
        byte[] sha = new byte[32];
        for (int i = 0; i < sha.length; i++) {
            sha[i] = (byte) (i + 1);
        }
        OtaOfferBuilder.CampaignContent content = new OtaOfferBuilder.CampaignContent("camp-1", "bundle-1", "1.2.3",
                "updates.example.com", "manifests/m.json", sha, InstallRules.getDefaultInstance());
        Map<Integer, List<String>> vins = new HashMap<>();
        vins.put(2, List.of(vin(3)));
        vins.put(1, List.of(vin(2), vin(1)));
        return new CampaignRow("camp-1", content, Map.of("ecu-a", "1.0", "ecu-b", "2.0"), Map.of(1, 2, 2, 5),
                vins, true, 7.5, 300_000L, true);
    }

    @Test
    public void controlAndCampaignRowAndBroadcastRoundTrip() throws Exception {
        Control c = roundTrip(TypeInformation.of(Control.class), control());
        assertEquals(List.of(vin(2), vin(1)), c.holdVins);
        assertEquals("c2lnbmVk", c.signedAuthorization);
        CampaignRow r = roundTrip(TypeInformation.of(CampaignRow.class), row());
        assertArrayEquals(row().content.manifestSha256(), r.content.manifestSha256());
        assertEquals(5, r.waveSize(2));
        assertTrue(r.includeLateJoiners && r.hasInstallWindow);
        assertTrue(r.isRunning());
        CampaignRow halted = roundTrip(TypeInformation.of(CampaignRow.class),
                row().withStatus(OtaSyncRecords.STATUS_HALTED));
        assertEquals(OtaSyncRecords.STATUS_HALTED, halted.status);
        assertFalse("a restored HALTED row never admits", halted.isRunning());
        CampaignRow gone = roundTrip(TypeInformation.of(CampaignRow.class),
                row().withStatus(OtaSyncRecords.STATUS_GONE));
        assertEquals(OtaSyncRecords.STATUS_GONE, gone.status);
        assertFalse("a restored GONE row never admits", gone.isRunning());
        Broadcast b = roundTrip(TypeInformation.of(Broadcast.class), new Broadcast(control(), row(), "camp-0"));
        assertEquals("camp-0", b.removedCampaignId);
        assertEquals(control().key(), b.control.key());
    }

    @Test
    public void carEventCandidateAndPublishRoundTrip() throws Exception {
        CarEvent inv = roundTrip(TypeInformation.of(CarEvent.class), new CarEvent(vin(1), Map.of("ecu-a", "1.0"), 9L));
        assertEquals(Map.of("ecu-a", "1.0"), inv.installed);
        assertEquals(9L, inv.checkinMs);
        assertFalse(roundTrip(TypeInformation.of(CarEvent.class), CarEvent.checkin(vin(1), T0)).isInventory());
        Candidate c = roundTrip(TypeInformation.of(Candidate.class), new Candidate(vin(1), "camp-1", 3, true, T0));
        assertTrue(c.hold);
        OtaOfferSink.Publish p = roundTrip(TypeInformation.of(OtaOfferSink.Publish.class),
                new OtaOfferSink.Publish(vin(1), new byte[] {1, 2, 3}));
        assertArrayEquals(new byte[] {1, 2, 3}, p.payload());
    }

    @Test
    public void statusRecordsRoundTrip() throws Exception {
        StatusEvent ev = new StatusEvent(vin(1), "off-1", "camp-1", OtaState.OTA_STATE_INSTALLED, 8, T0, 100,
                "REASON_CODE_NONE", List.of(new TargetResult("ecu-a", "INSTALLED", "1.0", "1.1", "R")));
        VinInput in = roundTrip(TypeInformation.of(VinInput.class), VinInput.status(ev));
        assertEquals(OtaState.OTA_STATE_INSTALLED, in.status.state);
        assertEquals("1.1", in.status.perTarget.get(0).toVersion);
        assertNull(roundTrip(TypeInformation.of(VinInput.class), VinInput.critical(vin(1), T0)).status);
        WaveInput w = roundTrip(TypeInformation.of(WaveInput.class),
                new WaveInput("camp-1", 2, vin(1), OtaState.OTA_STATE_FAILED, T0));
        assertEquals(OtaState.OTA_STATE_FAILED, w.state);
        assertNull(roundTrip(TypeInformation.of(WaveInput.class), new WaveInput("camp-1", 2, vin(1), null, T0)).state);
        assertEquals("{}", roundTrip(TypeInformation.of(ControlOut.class), new ControlOut("k", "{}")).json);
    }

    // -------------------------------------------------------------- snapshots

    @Test
    public void aSnapshotOfAnUnknownFormatVersionFailsTheRestore() throws Exception {
        TypeSerializer<WaveStage> s = TypeInformation.of(WaveStage.class).createSerializer(noGenerics());
        DataOutputSerializer out = new DataOutputSerializer(64);
        TypeSerializerSnapshot.writeVersionedSnapshot(out, s.snapshotConfiguration());
        TypeSerializerSnapshot<WaveStage> same = TypeSerializerSnapshot.readVersionedSnapshot(
                new DataInputDeserializer(out.getCopyOfBuffer()), getClass().getClassLoader());
        assertTrue(same.resolveSchemaCompatibility(s).isCompatibleAsIs());

        DataOutputSerializer future = new DataOutputSerializer(64);
        future.writeUTF("ota.WaveStage");
        future.writeInt(2);
        OtaTypes.CodecSnapshot<WaveStage> snap = new OtaTypes.CodecSnapshot<>();
        try {
            snap.readSnapshot(1, new DataInputDeserializer(future.getCopyOfBuffer()), getClass().getClassLoader());
            fail("format version 2 is unknown to this build");
        } catch (IOException expected) {
            assertTrue(expected.getMessage(), expected.getMessage().contains("unknown format version 2"));
        }
    }
}
