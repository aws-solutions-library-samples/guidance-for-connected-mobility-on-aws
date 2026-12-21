// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import java.io.File;
import java.nio.file.Files;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Base64;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;

import org.apache.flink.api.common.state.State;
import org.apache.flink.api.common.state.ValueState;
import org.apache.flink.api.common.state.ValueStateDescriptor;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.api.common.typeutils.TypeSerializer;
import org.apache.flink.contrib.streaming.state.EmbeddedRocksDBStateBackend;
import org.apache.flink.core.memory.DataOutputSerializer;
import org.apache.flink.runtime.checkpoint.OperatorSubtaskState;
import org.apache.flink.streaming.api.operators.AbstractStreamOperator;
import org.apache.flink.streaming.api.operators.KeyedProcessOperator;
import org.apache.flink.streaming.api.operators.co.CoBroadcastWithKeyedOperator;
import org.apache.flink.streaming.runtime.streamrecord.StreamRecord;
import org.apache.flink.streaming.util.AbstractStreamOperatorTestHarness;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;
import org.apache.flink.streaming.util.KeyedTwoInputStreamOperatorTestHarness;
import org.apache.flink.streaming.util.OperatorSnapshotUtil;

import com.cms.telemetry.ota.OtaOfferBuilder.CampaignContent;
import com.cms.telemetry.ota.OtaStatusProcessor.Thresholds;
import com.cms.telemetry.ota.OtaStatusProcessor.VinStatusStage;
import com.cms.telemetry.ota.OtaStatusProcessor.WaveStage;
import com.cms.telemetry.ota.OtaStatusRecords.ControlOut;
import com.cms.telemetry.ota.OtaStatusRecords.StatusEvent;
import com.cms.telemetry.ota.OtaStatusRecords.VinInput;
import com.cms.telemetry.ota.OtaStatusRecords.WaveInput;
import com.cms.telemetry.ota.OtaSyncProcessor.Signal;
import com.cms.telemetry.ota.OtaSyncRecords.Broadcast;
import com.cms.telemetry.ota.OtaSyncRecords.CampaignRow;
import com.cms.telemetry.ota.OtaSyncRecords.Candidate;
import com.cms.telemetry.ota.OtaSyncRecords.CarEvent;
import com.cms.telemetry.ota.OtaSyncRecords.Control;
import com.google.protobuf.ByteString;
import com.meridian.ota.v1.Channel;
import com.meridian.ota.v1.InstallRules;
import com.meridian.ota.v1.OtaState;
import com.meridian.ota.v1.SignedWaveAuthorization;
import com.meridian.ota.v1.WaveAuthorization;

/**
 * The four stateful OTA operators as committed savepoint fixtures (spec R-C2, R4, T5.4j). Each scenario builds the real
 * function in its operator test harness (same key selector as the job, max parallelism
 * {@link OtaTypes#KEYED_MAX_PARALLELISM}, RocksDB, generic types disabled), drives it to non-default values in every
 * state descriptor, and defines the probe inputs run after the snapshot. {@link OtaSavepointFixtureTest} restores each
 * fixture and checks the restored operator against a never-snapshotted one fed the same probes.
 */
final class SavepointScenarios {

    /** Fixture directory, relative to the module (surefire's working directory). */
    static final String DIR = "src/test/resources/ota/savepoint";
    static int maxParallelism = OtaTypes.KEYED_MAX_PARALLELISM;

    static final String CID = "camp-0001";
    static final String CID2 = "camp-0002";
    static final long T0 = 1_765_000_000_000L;
    static final long NOW = T0 + 60_000L;
    static final long SLIDE_MS = 60_000L;
    static final String V1 = "MRDN0000000000001";
    static final String V2 = "MRDN0000000000002";
    static final String V3 = "MRDN0000000000003";
    static final String V4 = "MRDN0000000000004";
    static final String V5 = "MRDN0000000000005";
    static final String V9 = "MRDN0000000000009";
    static final List<String> WAVE1 = Arrays.asList(V1, V2, V3);
    static final List<String> WAVE2 = Arrays.asList(V4, V5);

    private SavepointScenarios() {
    }

    /** One stateful operator: how to build, drive and probe it. */
    abstract static class Scenario {
        final String uid;

        Scenario(String uid) {
            this.uid = uid;
        }

        File file() {
            return new File(DIR, uid + "-v1.snapshot");
        }

        abstract AbstractStreamOperatorTestHarness<?> harness() throws Exception;

        /** Inputs that populate every state descriptor; the harness is open. */
        abstract void drive(AbstractStreamOperatorTestHarness<?> h) throws Exception;

        /** Inputs after the snapshot; returns a description of everything emitted. */
        abstract List<String> probe(AbstractStreamOperatorTestHarness<?> h) throws Exception;

        /** Per-descriptor assertions on a just-restored harness (before {@link #probe}). */
        abstract void assertRestored(AbstractStreamOperatorTestHarness<?> h, byte[] fixture) throws Exception;

        /** A driven harness, opened and processed; the caller closes it. */
        AbstractStreamOperatorTestHarness<?> driven() throws Exception {
            AbstractStreamOperatorTestHarness<?> h = harness();
            h.open();
            drive(h);
            h.getOutput().clear();
            return h;
        }

        /** A fresh harness restored from {@code state} and opened at {@link #NOW}. */
        AbstractStreamOperatorTestHarness<?> restored(OperatorSubtaskState state) throws Exception {
            AbstractStreamOperatorTestHarness<?> h = harness();
            h.setup();
            h.initializeState(state);
            h.open();
            h.setProcessingTime(NOW + 3_000L);
            return h;
        }

        void write() throws Exception {
            AbstractStreamOperatorTestHarness<?> h = driven();
            try {
                // A canonical savepoint, as R4's upgrade path takes: key/value stream, no RocksDB files or local paths.
                OperatorSubtaskState s = h.snapshotWithLocalState(1L, NOW,
                        org.apache.flink.runtime.checkpoint.SavepointType.savepoint(
                                org.apache.flink.core.execution.SavepointFormatType.CANONICAL))
                        .getJobManagerOwnedState();
                file().getParentFile().mkdirs();
                OperatorSnapshotUtil.writeStateHandle(s, file().getPath());
            } finally {
                h.close();
            }
        }
    }

    static final List<Scenario> ALL = Collections.unmodifiableList(Arrays.asList(
            new SyncWave(), new StatusWave(), new SyncVin(), new StatusVin()));

    // ------------------------------------------------------------------ shared

    static <H extends AbstractStreamOperatorTestHarness<?>> H configure(H h) {
        h.setStateBackend(new EmbeddedRocksDBStateBackend());
        h.getExecutionConfig().disableGenericTypes(); // R-C2: as the jobs run
        return h;
    }

    static AbstractStreamOperator<?> op(AbstractStreamOperatorTestHarness<?> h) {
        if (h instanceof KeyedOneInputStreamOperatorTestHarness) {
            return (AbstractStreamOperator<?>) ((KeyedOneInputStreamOperatorTestHarness<?, ?, ?>) h).getOperator();
        }
        return (AbstractStreamOperator<?>) ((KeyedTwoInputStreamOperatorTestHarness<?, ?, ?, ?>) h).getOperator();
    }

    static <S extends State, V> S state(AbstractStreamOperatorTestHarness<?> h, Object key,
            ValueStateDescriptor<V> d) throws Exception {
        AbstractStreamOperator<?> o = op(h);
        o.setCurrentKey(key);
        @SuppressWarnings("unchecked")
        S s = (S) o.getKeyedStateBackend().getPartitionedState(org.apache.flink.runtime.state.VoidNamespace.INSTANCE,
                org.apache.flink.runtime.state.VoidNamespaceSerializer.INSTANCE, d);
        return s;
    }

    static <V> V value(AbstractStreamOperatorTestHarness<?> h, Object key, ValueStateDescriptor<V> d)
            throws Exception {
        ValueState<V> s = state(h, key, d);
        return s.value();
    }

    static <V> void put(AbstractStreamOperatorTestHarness<?> h, Object key, ValueStateDescriptor<V> d, V v)
            throws Exception {
        ValueState<V> s = state(h, key, d);
        s.update(v);
    }

    /**
     * The restored value, re-written by this build's codec, appears byte for byte in the fixture: a codec whose
     * {@code write} changed without a format-version bump fails here (R-C2).
     */
    static <V> void assertWrittenAsInFixture(byte[] fixture, ValueStateDescriptor<V> d, V restored)
            throws Exception {
        @SuppressWarnings("unchecked")
        TypeSerializer<V> ser = (TypeSerializer<V>) d.getSerializer();
        assertWrittenAsInFixture(fixture, d.getName(), ser, restored);
    }

    /**
     * As above for one value of a Flink {@code MapSerializer} state (whose entry order follows the restored
     * {@code HashMap}'s capacity, so only its OTA-codec values are byte-stable).
     */
    static <V> void assertWrittenAsInFixture(byte[] fixture, String name, TypeSerializer<V> ser, V restored)
            throws Exception {
        DataOutputSerializer out = new DataOutputSerializer(256);
        ser.serialize(restored, out);
        byte[] b = out.getCopyOfBuffer();
        assertTrue("state '" + name + "' no longer serializes as the v1 fixture stored it: a codec write"
                + " changed without a format version bump", indexOf(fixture, b) >= 0);
    }

    static <V> TypeSerializer<V> codec(Class<V> type) {
        return OtaTypes.of(type).createSerializer(new org.apache.flink.api.common.ExecutionConfig());
    }

    static int indexOf(byte[] hay, byte[] needle) {
        outer:
        for (int i = 0; i + needle.length <= hay.length; i++) {
            for (int j = 0; j < needle.length; j++) {
                if (hay[i + j] != needle[j]) {
                    continue outer;
                }
            }
            return i;
        }
        return -1;
    }

    static byte[] read(File f) throws Exception {
        return Files.readAllBytes(f.toPath());
    }

    static List<String> drain(AbstractStreamOperatorTestHarness<?> h) {
        List<String> out = new ArrayList<>();
        for (Object o : h.getOutput()) {
            if (o instanceof StreamRecord) {
                out.add(describe(((StreamRecord<?>) o).getValue()));
            }
        }
        h.getOutput().clear();
        return out;
    }

    static String describe(Object v) {
        if (v instanceof OtaOfferSink.Publish) {
            OtaOfferSink.Publish p = (OtaOfferSink.Publish) v;
            return "publish " + p.thingName + " " + Base64.getEncoder().encodeToString(p.payload());
        }
        if (v instanceof Candidate) {
            Candidate c = (Candidate) v;
            return "candidate " + c.vin + " " + c.campaignId + " " + c.wave + " " + c.hold + " " + c.holdIssuedAtMs;
        }
        if (v instanceof WaveInput) {
            WaveInput w = (WaveInput) v;
            return "wave " + w.campaignId + " " + w.wave + " " + w.vin + " " + w.state + " " + w.atMs;
        }
        if (v instanceof ControlOut) {
            ControlOut c = (ControlOut) v;
            return "control " + c.key + " " + c.json;
        }
        return "unknown " + v;
    }

    static byte[] filled(int n, byte v) {
        byte[] b = new byte[n];
        Arrays.fill(b, v);
        return b;
    }

    static final byte[] MANIFEST_SHA = filled(32, (byte) 0x5a);

    static CampaignContent content() {
        return new CampaignContent(CID, "bundle-1", "2.0.0", "ota-artifacts.s3.us-west-2.amazonaws.com",
                "bundles/bundle-1/manifest.json", MANIFEST_SHA,
                InstallRules.newBuilder().setRequireParked(true).setMinSocPct(40).build());
    }

    static String signedAuth(int wave, List<String> vins) {
        byte[] auth = WaveAuthorization.newBuilder()
                .setCampaignId(CID).setWave(wave)
                .setManifestSha256(ByteString.copyFrom(MANIFEST_SHA))
                .setModel("meridian-sedan").setChannel(Channel.CHANNEL_PROD)
                .setVinMerkleRoot(ByteString.copyFrom(OtaMerkle.root(vins)))
                .setNotBeforeMs(T0).setNotAfterMs(T0 + 86_400_000L)
                .setApprovalId("appr-1").setIssuedAtMs(T0)
                .build().toByteArray();
        return Base64.getEncoder().encodeToString(SignedWaveAuthorization.newBuilder()
                .setAuthorizationBytes(ByteString.copyFrom(auth))
                .setSignatureDer(ByteString.copyFrom(filled(71, (byte) 0x30)))
                .build().toByteArray());
    }

    static CampaignRow row() {
        Map<Integer, List<String>> waveVins = new HashMap<>();
        waveVins.put(1, WAVE1);
        waveVins.put(2, WAVE2);
        Map<Integer, Integer> sizes = new HashMap<>();
        sizes.put(1, 3);
        sizes.put(2, 2);
        return new CampaignRow(CID, content(), Collections.singletonMap("zcu-front", "1.0.0"), sizes, waveVins,
                false, 0.0, 0L, false);
    }

    /** A second campaign, HALTED, with wave 2's VINs: kept for checkin HOLDs only, it never admits. */
    static CampaignRow haltedRow2() {
        Map<Integer, List<String>> waveVins = new HashMap<>();
        waveVins.put(1, WAVE2);
        return new CampaignRow(CID2, content(), Collections.singletonMap("zcu-front", "1.0.0"),
                Collections.singletonMap(1, 2), waveVins, false, 0.0, 0L, false, OtaSyncRecords.STATUS_HALTED);
    }

    static Control opened(int wave, List<String> vins) {
        return new Control(Control.WAVE_OPENED, CID, wave, T0, 0L, 0L, signedAuth(wave, vins));
    }

    /** Operator halt of wave 2: decided before V4's admission, with V5 in holdVins. */
    static Control haltWave2() {
        return new Control(Control.WAVE_HALTED, CID, 2, NOW + 1_500L, NOW + 500L, NOW + 1_500L, null,
                Collections.singletonList(V5));
    }

    // ----------------------------------------------------------- ota-sync-wave-admission

    static final class SyncWave extends Scenario {
        SyncWave() {
            super("ota-sync-wave-admission");
        }

        @Override
        AbstractStreamOperatorTestHarness<?> harness() throws Exception {
            return configure(new KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast,
                    OtaOfferSink.Publish>(
                    new CoBroadcastWithKeyedOperator<>(new OtaSyncWaveFunction(20.0, 10),
                            Arrays.asList(OtaSyncVinFunction.CAMPAIGNS, OtaSyncVinFunction.CONTROL)),
                    new OtaSyncProcessor.WaveKey(), null, Types.STRING, maxParallelism, 1, 0));
        }

        @SuppressWarnings("unchecked")
        static KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> cast(
                AbstractStreamOperatorTestHarness<?> h) {
            return (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish>) h;
        }

        static Candidate cand(String vin, int wave) {
            return new Candidate(vin, CID, wave, false, 0L);
        }

        @Override
        void drive(AbstractStreamOperatorTestHarness<?> raw) throws Exception {
            KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> h = cast(raw);
            h.setProcessingTime(NOW);
            h.processElement2(new StreamRecord<>(Broadcast.of(row())));
            h.processElement2(new StreamRecord<>(Broadcast.of(opened(1, WAVE1))));
            h.processElement2(new StreamRecord<>(Broadcast.of(opened(2, WAVE2))));
            h.processElement1(new StreamRecord<>(cand(V1, 1)));
            h.setProcessingTime(NOW + 200L);
            h.processElement1(new StreamRecord<>(cand(V2, 1)));
            h.setProcessingTime(NOW + 1_000L);
            h.processElement1(new StreamRecord<>(cand(V4, 2)));
            h.setProcessingTime(NOW + 2_000L);
            h.processElement2(new StreamRecord<>(Broadcast.of(haltWave2())));
            assertEquals("drive: 3 offers, V4 revoked, V5 held", 5, drain(h).size());
        }

        @Override
        List<String> probe(AbstractStreamOperatorTestHarness<?> raw) throws Exception {
            KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> h = cast(raw);
            h.setProcessingTime(NOW + 3_000L);
            List<String> out = new ArrayList<>();
            h.processElement1(new StreamRecord<>(cand(V1, 1))); // re-sent checkin: same offer, no new admission
            out.add("V1 again: " + drain(h));
            h.processElement1(new StreamRecord<>(cand(V3, 1))); // the bucket and the row still admit V3
            out.add("V3: " + drain(h));
            h.processElement1(new StreamRecord<>(cand(V5, 2))); // halted wave admits nothing
            out.add("V5: " + drain(h));
            h.processElement2(new StreamRecord<>(Broadcast.of(haltWave2()))); // replay: no new holdVins HOLD
            out.add("halt replay: " + drain(h));
            return out;
        }

        @Override
        void assertRestored(AbstractStreamOperatorTestHarness<?> h, byte[] fixture) throws Exception {
            WaveAdmission w1 = value(h, CID + "#1", OtaSyncWaveFunction.ADMISSION);
            assertTrue("wave 1 admission restored", w1 != null);
            assertEquals(Arrays.asList(V1, V2), new ArrayList<>(w1.admitted().keySet()));
            assertEquals(Long.valueOf(NOW), w1.admittedAt(V1));
            assertTrue("wave 1 open", w1.open && !w1.halted);
            WaveAdmission w2 = value(h, CID + "#2", OtaSyncWaveFunction.ADMISSION);
            assertTrue("wave 2 admission restored", w2 != null);
            assertTrue("wave 2 stays halted", w2.halted && !w2.open);
            assertEquals(NOW + 1_500L, w2.haltHoldIssuedAtMs);
            assertEquals(Collections.singletonList(V4), new ArrayList<>(w2.admitted().keySet()));
            assertWrittenAsInFixture(fixture, OtaSyncWaveFunction.ADMISSION, w1);
            assertWrittenAsInFixture(fixture, OtaSyncWaveFunction.ADMISSION, w2);
        }
    }

    // ----------------------------------------------------------- ota-status-wave-health

    static final class StatusWave extends Scenario {
        StatusWave() {
            super("ota-status-wave-health");
        }

        @Override
        AbstractStreamOperatorTestHarness<?> harness() throws Exception {
            return configure(new KeyedTwoInputStreamOperatorTestHarness<String, WaveInput, Control, ControlOut>(
                    new CoBroadcastWithKeyedOperator<>(new OtaStatusWaveFunction("ota-campaigns", "us-west-2",
                            thresholds()),
                            Collections.singletonList(OtaStatusWaveFunction.CONTROL)),
                    new OtaStatusProcessor.WaveKey(), null, Types.STRING, maxParallelism, 1, 0));
        }

        @SuppressWarnings("unchecked")
        static KeyedTwoInputStreamOperatorTestHarness<String, WaveInput, Control, ControlOut> cast(
                AbstractStreamOperatorTestHarness<?> h) {
            return (KeyedTwoInputStreamOperatorTestHarness<String, WaveInput, Control, ControlOut>) h;
        }

        @Override
        void drive(AbstractStreamOperatorTestHarness<?> raw) throws Exception {
            KeyedTwoInputStreamOperatorTestHarness<String, WaveInput, Control, ControlOut> h = cast(raw);
            h.setProcessingTime(NOW);
            // camp-0001 wave 1: halted by an operator on ota-control (no WaveOpened after it).
            h.processElement2(new StreamRecord<>(new Control(Control.WAVE_HALTED, CID, 1, NOW, NOW, NOW, null)));
            // camp-0002: cancelled, so its tick stops.
            h.processElement2(new StreamRecord<>(new Control(Control.CAMPAIGN_CANCELLED, CID2, -1, NOW, 0L, 0L,
                    null)));
            h.processElement1(new StreamRecord<>(new WaveInput(CID, 1, V1, OtaState.OTA_STATE_DOWNLOADING, NOW)));
            h.processElement1(new StreamRecord<>(new WaveInput(CID, 1, V2, OtaState.OTA_STATE_INSTALLED, NOW)));
            h.processElement1(new StreamRecord<>(new WaveInput(CID, 1, V2, null, NOW + 10L)));
            h.processElement1(new StreamRecord<>(new WaveInput(CID2, 1, V9, OtaState.OTA_STATE_OFFERED, NOW)));
            assertEquals("one pending tick per wave", 2, h.numProcessingTimeTimers());
            // R4 ("forget halts"): stages written directly so every halt and readiness field is non-default in the
            // fixture. No timers for them, so the probe tick is unchanged.
            put(h, CID + "#2", OtaStatusWaveFunction.STAGE, haltedUnconfirmed());
            put(h, CID + "#3", OtaStatusWaveFunction.STAGE, reopenedReady());
        }

        static Thresholds thresholds() {
            return new Thresholds(0.2, 0.05, 3_600_000L, SLIDE_MS);
        }

        /** Wave 2: a committed SYSTEM halt not yet read back from ota-control, a stalled car, a row cap of 3. */
        static WaveStage haltedUnconfirmed() {
            WaveStage s = new WaveStage(CID, 2, thresholds());
            s.admitted.addAll(Arrays.asList(V4, V3, V5));
            s.state.put(V3, OtaState.OTA_STATE_FAILED);
            s.state.put(V4, OtaState.OTA_STATE_DOWNLOADING);
            s.state.put(V5, OtaState.OTA_STATE_INSTALLED);
            s.stateAtMs.put(V3, NOW + 1L);
            s.stateAtMs.put(V4, NOW + 2L);
            s.stateAtMs.put(V5, NOW + 3L);
            s.installedAtMs.put(V5, NOW + 3L);
            s.installedAtCarMs.put(V5, NOW - 7L);
            s.criticalEvents.put(V5, new ArrayList<>(Arrays.asList(NOW + 20L, NOW + 30L)));
            s.criticalKeys.put(V5, new java.util.LinkedHashSet<>(Arrays.asList("k:ep-2", "a:P0#" + (NOW + 30L))));
            s.halted = true;
            s.stalled.add(V4);
            // Fix Group 5.2 (W1, W2): arrival times distinct from the Kafka times above.
            s.arrivedAtMs.put(V3, NOW + 41L);
            s.arrivedAtMs.put(V4, NOW + 42L);
            s.arrivedAtMs.put(V5, NOW + 43L);
            s.stalledAtMs.put(V4, NOW + 44L);
            s.criticalArrivedAtMs.put(V5, new ArrayList<>(Arrays.asList(NOW + 45L, 0L)));
            s.effective = new OtaStatusProcessor.Effective(new java.math.BigDecimal("0.25"), 3L, 2L, 600_000L, 0.05);
            s.haltRecord = new OtaStatusProcessor.WaveHalted(CID, 2, NOW + 100L, "FAILURE_RATE", NOW + 250L);
            s.haltHoldVins = new ArrayList<>(Arrays.asList(V4, V3));
            s.haltConfirmed = false;
            return s;
        }

        /** Wave 3: reopened by a WaveOpened after its halt, ready written, row without an absolute critical cap. */
        static WaveStage reopenedReady() {
            WaveStage s = new WaveStage(CID, 3, thresholds());
            s.admitted.add(V1);
            s.state.put(V1, OtaState.OTA_STATE_INSTALLED);
            s.stateAtMs.put(V1, NOW + 5L);
            s.installedAtMs.put(V1, NOW + 5L);
            s.installedAtCarMs.put(V1, 0L);
            s.effective = new OtaStatusProcessor.Effective(new java.math.BigDecimal("0.1"), null, 1L, 300_000L, 0.07);
            s.readyDone = true;
            s.reopenedAtMs = NOW + 400L;
            return s;
        }

        @Override
        List<String> probe(AbstractStreamOperatorTestHarness<?> raw) throws Exception {
            KeyedTwoInputStreamOperatorTestHarness<String, WaveInput, Control, ControlOut> h = cast(raw);
            List<String> out = new ArrayList<>();
            // The pending tick fires: the halted wave is not evaluated (no DynamoDB call) and re-arms; the cancelled
            // campaign's tick stops.
            h.setProcessingTime(NOW + SLIDE_MS);
            out.add("tick: " + drain(h) + " timers=" + h.numProcessingTimeTimers());
            out.add("next " + value(h, CID + "#1", OtaStatusWaveFunction.NEXT_TIMER) + " / "
                    + value(h, CID2 + "#1", OtaStatusWaveFunction.NEXT_TIMER));
            WaveStage s = value(h, CID + "#1", OtaStatusWaveFunction.STAGE);
            out.add("stage " + s.admitted + " " + s.state.get(V2) + " halted=" + s.halted);
            return out;
        }

        @Override
        void assertRestored(AbstractStreamOperatorTestHarness<?> h, byte[] fixture) throws Exception {
            assertEquals("pending ticks restored", 2, h.numProcessingTimeTimers());
            assertEquals(Long.valueOf(NOW + SLIDE_MS), value(h, CID + "#1", OtaStatusWaveFunction.NEXT_TIMER));
            assertEquals(Long.valueOf(NOW + SLIDE_MS), value(h, CID2 + "#1", OtaStatusWaveFunction.NEXT_TIMER));
            WaveStage s = value(h, CID + "#1", OtaStatusWaveFunction.STAGE);
            assertTrue("wave stage restored", s != null);
            assertEquals(new ArrayList<>(Arrays.asList(V1, V2)), new ArrayList<>(s.admitted));
            assertEquals(OtaState.OTA_STATE_INSTALLED, s.state.get(V2));
            assertEquals(1, s.criticalEvents.get(V2).size());
            assertWrittenAsInFixture(fixture, OtaStatusWaveFunction.STAGE, s);

            WaveStage h2 = value(h, CID + "#2", OtaStatusWaveFunction.STAGE);
            assertEquals(CID, h2.campaignId);
            assertEquals(2, h2.wave);
            assertEquals(Arrays.asList(V4, V3, V5), new ArrayList<>(h2.admitted));
            assertEquals(OtaState.OTA_STATE_FAILED, h2.state.get(V3));
            assertEquals(OtaState.OTA_STATE_DOWNLOADING, h2.state.get(V4));
            assertEquals(OtaState.OTA_STATE_INSTALLED, h2.state.get(V5));
            assertEquals(Long.valueOf(NOW + 1L), h2.stateAtMs.get(V3));
            assertEquals(Long.valueOf(NOW + 2L), h2.stateAtMs.get(V4));
            assertEquals(Long.valueOf(NOW + 3L), h2.stateAtMs.get(V5));
            assertEquals(Long.valueOf(NOW + 3L), h2.installedAtMs.get(V5));
            assertEquals(Long.valueOf(NOW - 7L), h2.installedAtCarMs.get(V5));
            assertEquals(Arrays.asList(NOW + 20L, NOW + 30L), h2.criticalEvents.get(V5));
            assertEquals(Arrays.asList("k:ep-2", "a:P0#" + (NOW + 30L)), new ArrayList<>(h2.criticalKeys.get(V5)));
            assertTrue(h2.halted);
            assertEquals(Arrays.asList(V4), new ArrayList<>(h2.stalled));
            assertEquals(Long.valueOf(NOW + 41L), h2.arrivedAtMs.get(V3));
            assertEquals(Long.valueOf(NOW + 42L), h2.arrivedAtMs.get(V4));
            assertEquals(Long.valueOf(NOW + 43L), h2.arrivedAtMs.get(V5));
            assertEquals(Long.valueOf(NOW + 44L), h2.stalledAtMs.get(V4));
            assertEquals(Arrays.asList(NOW + 45L, 0L), h2.criticalArrivedAtMs.get(V5));
            assertEquals(new java.math.BigDecimal("0.25"), h2.effective.maxFailureRate);
            assertEquals(Long.valueOf(3L), h2.effective.maxCriticalEvents);
            assertEquals(2L, h2.effective.minTerminal);
            assertEquals(600_000L, h2.effective.watchWindowMs);
            assertEquals(0.05, h2.effective.criticalEventRate, 0.0);
            assertFalse(h2.readyDone);
            assertEquals(CID, h2.haltRecord.campaignId);
            assertEquals(2, h2.haltRecord.wave);
            assertEquals(NOW + 100L, h2.haltRecord.decidedAtMs);
            assertEquals("FAILURE_RATE", h2.haltRecord.reason);
            assertEquals(NOW + 250L, h2.haltRecord.holdIssuedAtMs);
            assertEquals(Arrays.asList(V4, V3), h2.haltHoldVins);
            assertFalse("committed but not read back", h2.haltConfirmed);
            assertTrue(h2.haltUnconfirmed());
            assertEquals(0L, h2.reopenedAtMs);
            assertEquals(3_600_000L, h2.thresholds.windowMs);
            assertWrittenAsInFixture(fixture, OtaStatusWaveFunction.STAGE, h2);

            WaveStage h3 = value(h, CID + "#3", OtaStatusWaveFunction.STAGE);
            assertEquals(3, h3.wave);
            assertEquals(Arrays.asList(V1), new ArrayList<>(h3.admitted));
            assertEquals(Long.valueOf(0L), h3.installedAtCarMs.get(V1));
            assertTrue(h3.criticalEvents.isEmpty() && h3.criticalKeys.isEmpty() && h3.stalled.isEmpty());
            assertFalse(h3.halted);
            assertEquals(new java.math.BigDecimal("0.1"), h3.effective.maxFailureRate);
            assertEquals(null, h3.effective.maxCriticalEvents);
            assertEquals(1L, h3.effective.minTerminal);
            assertEquals(300_000L, h3.effective.watchWindowMs);
            assertEquals(0.07, h3.effective.criticalEventRate, 0.0);
            assertTrue(h3.readyDone);
            assertEquals(null, h3.haltRecord);
            assertEquals(null, h3.haltHoldVins);
            assertEquals(NOW + 400L, h3.reopenedAtMs);
            assertWrittenAsInFixture(fixture, OtaStatusWaveFunction.STAGE, h3);
            // CONTROL (broadcast) is asserted by the tick in probe(): without the restored halt and cancel, the tick
            // evaluates, re-arms both waves and writes nothing to compare equal.
        }
    }

    // ----------------------------------------------------------- ota-sync-vin-stage

    /** Registry and status reads that answer nothing (never reached while the caches are fresh). */
    static final class NoCar implements OtaSyncVinFunction.CarReader {
        private static final long serialVersionUID = 1L;

        @Override
        public String timeZone(String vin) {
            return null;
        }

        @Override
        public java.util.Set<String> terminalCampaigns(String vin) {
            return Collections.emptySet();
        }
    }

    static final class SyncVin extends Scenario {
        SyncVin() {
            super("ota-sync-vin-stage");
        }

        @Override
        AbstractStreamOperatorTestHarness<?> harness() throws Exception {
            return configure(new KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate>(
                    new CoBroadcastWithKeyedOperator<>(new OtaSyncVinFunction("lks-vehicle-state", "us-west-2",
                            300_000L, 600_000L, "", "", new NoCar()),
                            Arrays.asList(OtaSyncVinFunction.CAMPAIGNS, OtaSyncVinFunction.CONTROL)),
                    new OtaSyncProcessor.CarKey(), null, Types.STRING, maxParallelism, 1, 0));
        }

        @SuppressWarnings("unchecked")
        static KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> cast(
                AbstractStreamOperatorTestHarness<?> h) {
            return (KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate>) h;
        }

        @Override
        void drive(AbstractStreamOperatorTestHarness<?> raw) throws Exception {
            KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> h = cast(raw);
            h.setProcessingTime(NOW);
            h.processElement2(new StreamRecord<>(Broadcast.of(row())));
            h.processElement2(new StreamRecord<>(Broadcast.of(haltedRow2())));
            h.processElement2(new StreamRecord<>(Broadcast.of(opened(1, WAVE1))));
            h.processElement1(new StreamRecord<>(CarEvent.inventory(V1, Collections.singletonMap("zcu-front",
                    "1.0.0"))));
            h.processElement1(new StreamRecord<>(CarEvent.inventory(V2, Collections.singletonMap("zcu-front",
                    "2.0.0"))));
            // The registry, status-table and LKS caches: their only writers read DynamoDB (no offline seam), so the
            // values a read would have cached are put directly.
            put(h, V1, OtaSyncVinFunction.TERMINAL, new HashSet<>(Collections.singleton("camp-old")));
            HashMap<Integer, Signal> sig = new HashMap<>();
            double v = 1.0;
            for (Integer id : OtaSyncProcessor.INSTALL_RULE_SIGNAL_IDS) {
                sig.put(id, new Signal(v++ * 10.0, NOW - 5_000L));
            }
            put(h, V1, OtaSyncVinFunction.SIGNALS, sig);
            put(h, V1, OtaSyncVinFunction.SIGNALS_READ_AT_MS, NOW);
            put(h, V1, OtaSyncVinFunction.TIME_ZONE, "Europe/Berlin");
            put(h, V1, OtaSyncVinFunction.CAR_READ_AT_MS, NOW);
        }

        @Override
        List<String> probe(AbstractStreamOperatorTestHarness<?> raw) throws Exception {
            KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> h = cast(raw);
            h.setProcessingTime(NOW + 3_000L);
            List<String> out = new ArrayList<>();
            h.processElement1(new StreamRecord<>(CarEvent.checkin(V1, NOW + 2_000L)));
            out.add("V1 checkin: " + drain(h));
            h.processElement1(new StreamRecord<>(CarEvent.checkin(V9, NOW + 2_000L))); // not in any campaign
            out.add("V9 checkin: " + drain(h));
            return out;
        }

        @Override
        void assertRestored(AbstractStreamOperatorTestHarness<?> h, byte[] fixture) throws Exception {
            assertEquals(Collections.singletonMap("zcu-front", "1.0.0"),
                    value(h, V1, OtaSyncVinFunction.INSTALLED));
            assertEquals(Collections.singletonMap("zcu-front", "2.0.0"),
                    value(h, V2, OtaSyncVinFunction.INSTALLED));
            HashSet<String> terminal = value(h, V1, OtaSyncVinFunction.TERMINAL);
            assertEquals(Collections.singleton("camp-old"), terminal);
            HashMap<Integer, Signal> sig = value(h, V1, OtaSyncVinFunction.SIGNALS);
            assertEquals(OtaSyncProcessor.INSTALL_RULE_SIGNAL_IDS.size(), sig.size());
            assertEquals(30.0, sig.get(OtaSyncProcessor.INSTALL_RULE_SIGNAL_IDS.get(2)).value, 0.0);
            assertEquals(NOW - 5_000L, sig.get(OtaSyncProcessor.INSTALL_RULE_SIGNAL_IDS.get(2)).carTimeMs);
            assertEquals(Long.valueOf(NOW), value(h, V1, OtaSyncVinFunction.SIGNALS_READ_AT_MS));
            assertEquals("Europe/Berlin", value(h, V1, OtaSyncVinFunction.TIME_ZONE));
            assertEquals(Long.valueOf(NOW), value(h, V1, OtaSyncVinFunction.CAR_READ_AT_MS));
            assertWrittenAsInFixture(fixture, OtaSyncVinFunction.TERMINAL, terminal);
            for (Signal one : sig.values()) {
                assertWrittenAsInFixture(fixture, "signals", codec(Signal.class), one);
            }
            // A HALTED row restores HALTED (review cycle 2, W3): a status lost on restore would admit cars.
            CampaignRow halted = SavepointScenarios.op(h).getOperatorStateBackend()
                    .getBroadcastState(OtaSyncVinFunction.CAMPAIGNS).get(CID2);
            assertEquals(OtaSyncRecords.STATUS_HALTED, halted.status);
            assertFalse("a restored HALTED row never admits", halted.isRunning());
            // CAMPAIGNS and CONTROL (broadcast): V1's checkin in probe() finds the running campaign only if both
            // restored (OtaSavepointFixtureTest also asserts it emits a candidate).
        }
    }

    // ----------------------------------------------------------- ota-status-vehicle-status

    static final class StatusVin extends Scenario {
        StatusVin() {
            super("ota-status-vehicle-status");
        }

        @Override
        AbstractStreamOperatorTestHarness<?> harness() throws Exception {
            return configure(new KeyedOneInputStreamOperatorTestHarness<String, VinInput, WaveInput>(
                    new KeyedProcessOperator<>(new OtaStatusVinFunction("ota-vehicle-status", "us-west-2", 8)),
                    new OtaStatusProcessor.VinKey(), Types.STRING, maxParallelism, 1, 0));
        }

        @SuppressWarnings("unchecked")
        static KeyedOneInputStreamOperatorTestHarness<String, VinInput, WaveInput> cast(
                AbstractStreamOperatorTestHarness<?> h) {
            return (KeyedOneInputStreamOperatorTestHarness<String, VinInput, WaveInput>) h;
        }

        @Override
        void drive(AbstractStreamOperatorTestHarness<?> raw) throws Exception {
            KeyedOneInputStreamOperatorTestHarness<String, VinInput, WaveInput> h = cast(raw);
            h.setProcessingTime(NOW);
            // The APPLY path writes ota-vehicle-status in DynamoDB (no offline seam), so the state an applied status
            // leaves is put directly.
            VinStatusStage s1 = new VinStatusStage();
            s1.lastSeqByOffer.put("offer-a", 5L);
            s1.lastSeqByOffer.put("offer-b", 3L);
            put(h, V1, OtaStatusVinFunction.STAGE, s1);
            HashMap<String, WaveInput> o1 = new HashMap<>();
            o1.put("offer-a", new WaveInput(CID, 1, V1, null, 0L));
            o1.put("offer-b", new WaveInput(CID2, 2, V1, null, 0L));
            put(h, V1, OtaStatusVinFunction.OFFERS, o1);
            VinStatusStage s2 = new VinStatusStage();
            s2.lastSeqByOffer.put("offer-c", 9L);
            put(h, V2, OtaStatusVinFunction.STAGE, s2);
            put(h, V2, OtaStatusVinFunction.OFFERS,
                    new HashMap<>(Collections.singletonMap("offer-c", new WaveInput(CID, 1, V2, null, 0L))));
        }

        static StatusEvent status(String vin, String offerId, long seq) {
            return new StatusEvent(vin, offerId, CID, OtaState.OTA_STATE_DOWNLOADING, seq, NOW, 10, "");
        }

        @Override
        List<String> probe(AbstractStreamOperatorTestHarness<?> raw) throws Exception {
            KeyedOneInputStreamOperatorTestHarness<String, VinInput, WaveInput> h = cast(raw);
            h.setProcessingTime(NOW + 3_000L);
            List<String> out = new ArrayList<>();
            h.processElement(new StreamRecord<>(VinInput.critical(V1, NOW + 1_000L)));
            List<String> crit = drain(h);
            Collections.sort(crit);
            out.add("V1 critical: " + crit);
            // Duplicate and out-of-order seqs drop before the DynamoDB write; a lost seq map would APPLY and call it.
            h.processElement(new StreamRecord<>(VinInput.status(status(V1, "offer-a", 5L))));
            h.processElement(new StreamRecord<>(VinInput.status(status(V1, "offer-b", 2L))));
            h.processElement(new StreamRecord<>(VinInput.status(status(V2, "offer-c", 9L))));
            out.add("stale statuses: " + drain(h));
            h.processElement(new StreamRecord<>(VinInput.critical(V2, NOW + 2_000L)));
            out.add("V2 critical: " + drain(h));
            return out;
        }

        @Override
        void assertRestored(AbstractStreamOperatorTestHarness<?> h, byte[] fixture) throws Exception {
            VinStatusStage s1 = value(h, V1, OtaStatusVinFunction.STAGE);
            assertTrue("V1 seq state restored", s1 != null);
            assertEquals(Long.valueOf(5L), s1.lastSeqByOffer.get("offer-a"));
            assertEquals(Long.valueOf(3L), s1.lastSeqByOffer.get("offer-b"));
            HashMap<String, WaveInput> o1 = value(h, V1, OtaStatusVinFunction.OFFERS);
            assertTrue("V1 offers restored", o1 != null);
            assertEquals(2, o1.get("offer-b").wave);
            assertEquals(CID2, o1.get("offer-b").campaignId);
            VinStatusStage s2 = value(h, V2, OtaStatusVinFunction.STAGE);
            assertEquals(Long.valueOf(9L), s2.lastSeqByOffer.get("offer-c"));
            assertWrittenAsInFixture(fixture, OtaStatusVinFunction.STAGE, s1);
            for (WaveInput one : o1.values()) {
                assertWrittenAsInFixture(fixture, "vin-offers", codec(WaveInput.class), one);
            }
        }
    }
}
