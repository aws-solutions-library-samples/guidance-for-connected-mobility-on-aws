// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static com.cms.telemetry.ota.SavepointScenarios.CID;
import static com.cms.telemetry.ota.SavepointScenarios.MANIFEST_SHA;
import static com.cms.telemetry.ota.SavepointScenarios.NOW;
import static com.cms.telemetry.ota.SavepointScenarios.T0;
import static com.cms.telemetry.ota.SavepointScenarios.V1;
import static com.cms.telemetry.ota.SavepointScenarios.V2;
import static com.cms.telemetry.ota.SavepointScenarios.V4;
import static com.cms.telemetry.ota.SavepointScenarios.V5;
import static com.cms.telemetry.ota.SavepointScenarios.WAVE1;
import static com.cms.telemetry.ota.SavepointScenarios.WAVE2;
import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotEquals;
import static org.junit.Assert.assertTrue;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.Base64;
import java.util.Collections;
import java.util.List;

import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.metrics.MetricGroup;
import org.apache.flink.runtime.checkpoint.OperatorSubtaskState;
import org.apache.flink.runtime.state.KeyGroupRangeAssignment;
import org.apache.flink.streaming.api.operators.co.CoBroadcastWithKeyedOperator;
import org.apache.flink.streaming.runtime.streamrecord.StreamRecord;
import org.apache.flink.streaming.util.KeyedTwoInputStreamOperatorTestHarness;
import org.junit.Before;
import org.junit.Test;

import com.cms.telemetry.ota.OtaSyncRecords.Broadcast;
import com.cms.telemetry.ota.OtaSyncRecords.Candidate;
import com.cms.telemetry.ota.OtaSyncRecords.CarEvent;
import com.cms.telemetry.ota.OtaSyncRecords.Control;
import com.cms.telemetry.ota.OtaWaveAdmissionTest.CountingMetrics;
import com.google.protobuf.ByteString;
import com.meridian.ota.v1.Channel;
import com.meridian.ota.v1.OfferAction;
import com.meridian.ota.v1.OtaOffer;
import com.meridian.ota.v1.SignedWaveAuthorization;
import com.meridian.ota.v1.WaveAuthorization;

/**
 * Group 5 review cycle 1 (flink-sync slice, F2b): the {@code HaltPropagationMs} sample is recorded once, by the
 * key-owning subtask, for a halt newer than the stored one, and reported as a max-since-read gauge; the wave stage's
 * either-order rule (D30); a revoked car is re-offered after a resume; per-row transient caches of the wave trees and
 * the assignment map.
 */
public class OtaSyncWaveD30Test {

    private static final String WAVE2_KEY = CID + "#2";
    /** haltWave2(): decidedAt NOW+500, holdIssuedAt NOW+1500. A car admitted at NOW+1000 is in the lag. */
    private static final long IN_LAG = NOW + 1_000L;
    private static final long RESUME_ISSUED_AT = NOW + 5_000L;

    /** Shared sink: the harness does not serialize the function, and a static avoids capturing the test. */
    static final CountingMetrics SINK = new CountingMetrics();

    /** The wave function with every metric routed to {@link #SINK}. */
    static final class Observed extends OtaSyncWaveFunction {
        private static final long serialVersionUID = 1L;

        Observed() {
            super(20.0, 10);
        }

        @Override
        OtaMetrics observe(OtaMetrics flink) {
            return SINK;
        }
    }

    @Before
    public void resetSink() {
        SINK.counts.clear();
        SINK.samples.clear();
    }

    private static KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> harness(
            OtaSyncWaveFunction f, int parallelism, int subtask) throws Exception {
        return SavepointScenarios.configure(new KeyedTwoInputStreamOperatorTestHarness<>(
                new CoBroadcastWithKeyedOperator<>(f,
                        Arrays.asList(OtaSyncVinFunction.CAMPAIGNS, OtaSyncVinFunction.CONTROL)),
                new OtaSyncProcessor.WaveKey(), null, Types.STRING, SavepointScenarios.maxParallelism, parallelism,
                subtask));
    }

    private static KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> opened(
            OtaSyncWaveFunction f) throws Exception {
        KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> h = harness(f, 1, 0);
        h.open();
        h.setProcessingTime(NOW);
        return h;
    }

    private static void broadcast(KeyedTwoInputStreamOperatorTestHarness<String, ?, Broadcast, ?> h, Object v)
            throws Exception {
        h.processElement2(new StreamRecord<>(v instanceof Control ? Broadcast.of((Control) v)
                : Broadcast.of((OtaSyncRecords.CampaignRow) v)));
    }

    private static void cand(KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, ?> h, String vin,
            int wave, long at) throws Exception {
        h.setProcessingTime(at);
        h.processElement1(new StreamRecord<>(SavepointScenarios.SyncWave.cand(vin, wave)));
    }

    private static List<OtaOffer> drain(KeyedTwoInputStreamOperatorTestHarness<String, ?, ?, ?> h) throws Exception {
        List<OtaOffer> out = new ArrayList<>();
        for (Object o : h.getOutput()) {
            if (o instanceof StreamRecord) {
                out.add(OtaOffer.parseFrom(((OtaOfferSink.Publish) ((StreamRecord<?>) o).getValue()).payload()));
            }
        }
        h.getOutput().clear();
        return out;
    }

    /** A wave authorization over {@code vins} whose signed bytes carry {@code issuedAtMs} (so two differ). */
    static String auth(int wave, List<String> vins, long issuedAtMs) {
        byte[] a = WaveAuthorization.newBuilder()
                .setCampaignId(CID).setWave(wave)
                .setManifestSha256(ByteString.copyFrom(MANIFEST_SHA))
                .setModel("meridian-sedan").setChannel(Channel.CHANNEL_PROD)
                .setVinMerkleRoot(ByteString.copyFrom(OtaMerkle.root(vins)))
                .setNotBeforeMs(T0).setNotAfterMs(T0 + 86_400_000L)
                .setApprovalId("appr-1").setIssuedAtMs(issuedAtMs)
                .build().toByteArray();
        return Base64.getEncoder().encodeToString(SignedWaveAuthorization.newBuilder()
                .setAuthorizationBytes(ByteString.copyFrom(a))
                .setSignatureDer(ByteString.copyFrom(SavepointScenarios.filled(71, (byte) 0x30)))
                .build().toByteArray());
    }

    /** The resume of wave 2: a {@code WaveOpened} newer than {@code haltWave2()}, with its own authorization. */
    static Control resumeWave2() {
        return new Control(Control.WAVE_OPENED, CID, 2, RESUME_ISSUED_AT, 0L, 0L, auth(2, WAVE2, RESUME_ISSUED_AT));
    }

    private static long authIssuedAt(OtaOffer o) throws Exception {
        return WaveAuthorization.parseFrom(o.getAuthorization().getAuthorizationBytes()).getIssuedAtMs();
    }

    private static List<Long> samples() {
        return SINK.samples(OtaMetrics.HALT_PROPAGATION_MS);
    }

    // -------------------------------------------------------- 1. HaltPropagationMs

    @Test
    public void maxSinceReadGaugeKeepsThePerBucketMaxForEveryReader() {
        // "max-since-read" became a per-bucket max in review cycle 2: a read never takes the sample from another reader.
        final long bucket = OtaSyncMetrics.MaxSinceReadGauge.BUCKET_MS;
        final long[] now = {T0 - Math.floorMod(T0, bucket) + 1_000L};
        OtaSyncMetrics.MaxSinceReadGauge g = new OtaSyncMetrics.MaxSinceReadGauge(() -> now[0]);
        assertEquals("nothing recorded reads 0", Long.valueOf(0L), g.getValue());
        g.record(9_000L);
        g.record(300L);
        assertEquals("a fast halt after a slow one does not hide it", Long.valueOf(9_000L), g.getValue());
        now[0] += 10_000L;
        assertEquals("a second reader in the same bucket still sees the sample", Long.valueOf(9_000L),
                g.getValue());
        now[0] += bucket;
        assertEquals("the next bucket still reports the previous one's max", Long.valueOf(9_000L), g.getValue());
        now[0] += bucket;
        assertEquals("two buckets later one slow halt no longer holds the alarm", Long.valueOf(0L), g.getValue());
        g.record(300L);
        g.record(9_000L);
        assertEquals("the slower of two samples wins", Long.valueOf(9_000L), g.getValue());
    }

    @Test
    public void flinkMetricsRecordThroughTheMaxSinceReadGauge() {
        final List<org.apache.flink.metrics.Gauge<?>> registered = new ArrayList<>();
        MetricGroup root = new org.apache.flink.metrics.groups.UnregisteredMetricsGroup() {
            @Override
            public <T, G extends org.apache.flink.metrics.Gauge<T>> G gauge(String name, G gauge) {
                registered.add(gauge);
                return gauge;
            }

            @Override
            public MetricGroup addGroup(String name) {
                return this;
            }
        };
        OtaSyncMetrics.Flink m = new OtaSyncMetrics.Flink(root);
        m.record(OtaMetrics.HALT_PROPAGATION_MS, 9_000L);
        m.record(OtaMetrics.HALT_PROPAGATION_MS, 300L);
        assertEquals(1, registered.size());
        assertEquals(9_000L, registered.get(0).getValue());
        assertEquals("a second reader in the same bucket still sees it (review cycle 2)",
                9_000L, registered.get(0).getValue());
    }

    @Test
    public void aHaltWithoutAdmissionRecordsOnceAndItsReplayRecordsNothing() throws Exception {
        try (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> h =
                opened(new Observed())) {
            h.setProcessingTime(NOW + 2_000L);
            broadcast(h, SavepointScenarios.haltWave2());
            assertEquals(Collections.singletonList(1_500L), samples());
            h.setProcessingTime(NOW + 3_600_000L);
            broadcast(h, SavepointScenarios.haltWave2()); // the stored halt is the same one
            assertEquals("a replay records no lag", Collections.singletonList(1_500L), samples());
        }
    }

    @Test
    public void onlyTheKeyOwningSubtaskRecordsAHaltWithoutAdmission() throws Exception {
        int owner = KeyGroupRangeAssignment.assignKeyToParallelOperator(WAVE2_KEY,
                SavepointScenarios.maxParallelism, 2);
        for (int subtask = 0; subtask < 2; subtask++) {
            resetSink();
            try (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> h =
                    harness(new Observed(), 2, subtask)) {
                h.open();
                h.setProcessingTime(NOW + 2_000L);
                broadcast(h, SavepointScenarios.haltWave2());
                assertEquals("subtask " + subtask + " (owner " + owner + ")",
                        subtask == owner ? Collections.singletonList(1_500L) : Collections.<Long>emptyList(),
                        samples());
            }
        }
    }

    @Test
    public void anOldHaltReplayedAfterARestoreRecordsNothingAndRevokesNothing() throws Exception {
        OperatorSubtaskState snap;
        KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> live =
                SavepointScenarios.SyncWave.cast(new SavepointScenarios.SyncWave().driven());
        try {
            snap = live.snapshot(1L, NOW + 2_500L);
        } finally {
            live.close();
        }
        try (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> h =
                harness(new Observed(), 1, 0)) {
            h.setup();
            h.initializeState(snap);
            h.open();
            h.setProcessingTime(NOW + 86_400_000L); // a day later: a sample would be a false alarm
            broadcast(h, SavepointScenarios.haltWave2());
            assertEquals("no sample for a replayed halt", Collections.<Long>emptyList(), samples());
            assertTrue("no revocation or holdVins HOLD re-sent", drain(h).isEmpty());
            assertEquals(0, SINK.get(OtaMetrics.HOLD_REVOKED));
        }
    }

    @Test
    public void aNewerHaltOnAnAdmittedWaveRecordsItsLagOnce() throws Exception {
        try (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> h =
                opened(new Observed())) {
            broadcast(h, SavepointScenarios.row());
            broadcast(h, SavepointScenarios.opened(2, WAVE2));
            cand(h, V4, 2, IN_LAG);
            assertEquals(1, drain(h).size());
            h.setProcessingTime(NOW + 2_000L);
            broadcast(h, SavepointScenarios.haltWave2());
            assertEquals(Collections.singletonList(1_500L), samples());
        }
    }

    // ------------------------------------------------------------ 2. either order

    @Test
    public void aNewerOpenThenTheOlderHaltKeepsAdmissionOpenAndPublishesNothing() throws Exception {
        try (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> h =
                opened(new Observed())) {
            broadcast(h, SavepointScenarios.row());
            broadcast(h, SavepointScenarios.opened(2, WAVE2));
            cand(h, V4, 2, IN_LAG); // admitted after the halt's decidedAt: the halt would revoke it
            assertEquals(1, drain(h).size());
            h.setProcessingTime(NOW + 6_000L);
            broadcast(h, resumeWave2());
            broadcast(h, SavepointScenarios.haltWave2()); // older than the open: superseded

            assertTrue("a superseded halt publishes no HOLD", drain(h).isEmpty());
            WaveAdmission w = SavepointScenarios.value(h, WAVE2_KEY, OtaSyncWaveFunction.ADMISSION);
            assertTrue("admission stays open", w.open && !w.halted);
            cand(h, V5, 2, NOW + 6_100L);
            List<OtaOffer> out = drain(h);
            assertEquals(1, out.size());
            assertNotEquals(OfferAction.OFFER_ACTION_HOLD, out.get(0).getAction());
            assertEquals(OtaOfferIds.of(CID, 2, V5), out.get(0).getOfferId());
        }
    }

    @Test
    public void aHaltThenANewerOpenReopensAdmission() throws Exception {
        try (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> h =
                opened(new Observed())) {
            broadcast(h, SavepointScenarios.row());
            broadcast(h, SavepointScenarios.opened(2, WAVE2));
            cand(h, V4, 2, NOW);
            assertEquals(1, drain(h).size());
            h.setProcessingTime(NOW + 2_000L);
            broadcast(h, SavepointScenarios.haltWave2());
            drain(h);
            cand(h, V5, 2, NOW + 2_100L);
            assertTrue("halted wave admits nothing", drain(h).isEmpty());

            h.setProcessingTime(NOW + 6_000L);
            broadcast(h, resumeWave2());
            cand(h, V5, 2, NOW + 6_100L);
            List<OtaOffer> out = drain(h);
            assertEquals("reopened", 1, out.size());
            assertEquals(OfferAction.OFFER_ACTION_RESUME, out.get(0).getAction());
            assertEquals(RESUME_ISSUED_AT, authIssuedAt(out.get(0)));
        }
    }

    // ----------------------------------------------------- 3. revoked then resumed

    @Test
    public void aCarRevokedByALateHaltIsReofferedWithTheResumeAuthorization() throws Exception {
        try (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> h =
                opened(new Observed())) {
            broadcast(h, SavepointScenarios.row());
            broadcast(h, SavepointScenarios.opened(2, WAVE2));
            cand(h, V4, 2, IN_LAG);
            assertEquals(1, drain(h).size());
            h.setProcessingTime(NOW + 2_000L);
            broadcast(h, SavepointScenarios.haltWave2());
            List<OtaOffer> held = drain(h);
            assertTrue("V4 revoked: " + held, held.stream().anyMatch(o -> o.getAction() == OfferAction.OFFER_ACTION_HOLD
                    && o.getOfferId().equals(OtaOfferIds.of(CID, 2, V4))));
            assertEquals(1, SINK.get(OtaMetrics.HOLD_REVOKED));

            h.setProcessingTime(NOW + 6_000L);
            broadcast(h, resumeWave2());
            int admittedBefore = SINK.get(OtaMetrics.ADMITTED_PER_SECOND);
            cand(h, V4, 2, NOW + 6_100L);
            List<OtaOffer> out = drain(h);
            assertEquals(1, out.size());
            assertEquals(OfferAction.OFFER_ACTION_RESUME, out.get(0).getAction());
            assertEquals(OtaOfferIds.of(CID, 2, V4), out.get(0).getOfferId());
            assertEquals("the resume's authorization", RESUME_ISSUED_AT, authIssuedAt(out.get(0)));
            assertEquals("a re-offer, not a new admission", admittedBefore,
                    SINK.get(OtaMetrics.ADMITTED_PER_SECOND));
            WaveAdmission w = SavepointScenarios.value(h, WAVE2_KEY, OtaSyncWaveFunction.ADMISSION);
            assertEquals("first admission time kept", Long.valueOf(IN_LAG), w.admittedAt(V4));
        }
    }

    // ------------------------------------------------ F2c. older halt, stateless start

    @Test
    public void anOlderHaltAfterANewerOneRevokesTheCarAdmittedBetweenThemWithTheNewerHoldTime() throws Exception {
        long newerDecided = NOW + 2_000L;
        long newerHoldIssued = NOW + 2_500L;
        Control newer = new Control(Control.WAVE_HALTED, CID, 2, newerHoldIssued, newerDecided, newerHoldIssued,
                null, Collections.<String>emptyList());
        try (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> h =
                opened(new Observed())) {
            broadcast(h, SavepointScenarios.row());
            broadcast(h, SavepointScenarios.opened(2, WAVE2));
            cand(h, V4, 2, IN_LAG); // after haltWave2()'s decidedAt (NOW+500), before the newer's (NOW+2000)
            assertEquals(1, drain(h).size());
            h.setProcessingTime(NOW + 3_000L);
            broadcast(h, newer);
            assertTrue("V4 was admitted before the newer halt's decidedAt", drain(h).isEmpty());
            assertEquals(Collections.singletonList(1_000L), samples());

            h.setProcessingTime(NOW + 4_000L);
            broadcast(h, SavepointScenarios.haltWave2()); // strictly older, arriving late
            List<OtaOffer> out = drain(h);
            assertEquals("only V4 revoked (V5's holdVins HOLD belongs to an older halt): " + out, 1, out.size());
            assertEquals(OfferAction.OFFER_ACTION_HOLD, out.get(0).getAction());
            assertEquals(OtaOfferIds.of(CID, 2, V4), out.get(0).getOfferId());
            assertEquals("the newer halt's hold time", newerHoldIssued, out.get(0).getIssuedAtMs());
            assertEquals("an older halt records no lag sample", Collections.singletonList(1_000L), samples());
        }
    }

    @Test
    public void aHistoricalHaltOnAStatelessStartRecordsNoSampleButStillHolds() throws Exception {
        long start = NOW + 500L + 3_600_000L; // haltWave2() was decided an hour before the job started
        try (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> h =
                harness(new Observed(), 1, 0)) {
            h.setProcessingTime(start);
            h.open();
            broadcast(h, SavepointScenarios.row());
            broadcast(h, SavepointScenarios.opened(2, WAVE2));
            cand(h, V4, 2, start + 10L);
            assertEquals(1, drain(h).size());
            h.setProcessingTime(start + 20L);
            broadcast(h, SavepointScenarios.haltWave2());
            List<OtaOffer> out = drain(h);
            assertEquals("V4 revoked and V5 held: " + out, 2, out.size());
            for (OtaOffer o : out) {
                assertEquals(OfferAction.OFFER_ACTION_HOLD, o.getAction());
            }
            assertEquals(1, SINK.get(OtaMetrics.HOLD_REVOKED));
            assertEquals("no sample for a halt decided before the job started", Collections.<Long>emptyList(),
                    samples());
        }
        try (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> h =
                harness(new Observed(), 1, 0)) {
            h.setProcessingTime(start);
            h.open();
            broadcast(h, SavepointScenarios.haltWave2()); // no admission for the wave
            List<OtaOffer> out = drain(h);
            assertEquals(1, out.size());
            assertEquals(OtaOfferIds.of(CID, 2, V5), out.get(0).getOfferId());
            assertEquals(Collections.<Long>emptyList(), samples());
        }
    }

    // ---------------------------------------------------------- 5. printable ASCII

    @Test
    public void merkleRefusesControlCharactersAsOfferIdsDo() {
        String ctl = "MRDN\u00010000000001";
        try {
            OtaMerkle.root(Arrays.asList(V1, ctl));
            org.junit.Assert.fail("a VIN with a control character built a tree");
        } catch (IllegalArgumentException expected) {
            // refused, as OtaOfferIds.of refuses it
        }
        try {
            OtaOfferIds.of(CID, 1, ctl);
            org.junit.Assert.fail("offerId accepted a control character");
        } catch (IllegalArgumentException expected) {
            // the rule the tree now shares
        }
        byte[] root = OtaMerkle.root(Collections.singletonList(V1));
        try {
            assertFalse(OtaMerkle.verify(ctl, OtaMerkle.proof(Collections.singletonList(V1), V1), root));
        } catch (IllegalArgumentException e) {
            org.junit.Assert.fail("verify must return false for a control character, not throw: " + e);
        }
        assertTrue(OtaMerkle.verify("MRDN 0000000001~", OtaMerkle.proof(Arrays.asList("MRDN 0000000001~"),
                "MRDN 0000000001~"), OtaMerkle.root(Arrays.asList("MRDN 0000000001~"))));
    }

    // ---------------------------------------------------------- 4. transient caches

    @Test
    public void offersOfOneRowBuildTheWaveTreeOnceAndANewRowRebuildsIt() throws Exception {
        Observed f = new Observed();
        try (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> h =
                opened(f)) {
            broadcast(h, SavepointScenarios.row());
            broadcast(h, SavepointScenarios.opened(1, WAVE1));
            cand(h, V1, 1, NOW);
            cand(h, V2, 1, NOW + 10L);
            cand(h, V1, 1, NOW + 20L);
            assertEquals(3, drain(h).size());
            assertEquals("one tree for three offers of one row", 1, f.treeBuilds);
            broadcast(h, SavepointScenarios.row()); // the next refresh pass: a new row object
            cand(h, V1, 1, NOW + 30L);
            assertEquals(1, drain(h).size());
            assertEquals("a new row rebuilds", 2, f.treeBuilds);
        }
    }

    @Test
    public void checkinsOfOneRowBuildTheAssignmentOnceAndANewRowRebuildsIt() throws Exception {
        OtaSyncVinFunction f = new OtaSyncVinFunction("lks-vehicle-state", "us-west-2", 300_000L, 600_000L, "", "",
                new SavepointScenarios.NoCar(), new OtaSyncHaltRobustnessTest.FreshSignals());
        try (KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> h =
                SavepointScenarios.configure(new KeyedTwoInputStreamOperatorTestHarness<>(
                        new CoBroadcastWithKeyedOperator<>(f,
                                Arrays.asList(OtaSyncVinFunction.CAMPAIGNS, OtaSyncVinFunction.CONTROL)),
                        new OtaSyncProcessor.CarKey(), null, Types.STRING, OtaTypes.KEYED_MAX_PARALLELISM, 1, 0))) {
            h.open();
            h.setProcessingTime(NOW);
            broadcast(h, SavepointScenarios.row());
            broadcast(h, SavepointScenarios.opened(1, WAVE1));
            h.processElement1(new StreamRecord<>(CarEvent.inventory(V1,
                    Collections.singletonMap("zcu-front", "1.0.0"))));
            h.processElement1(new StreamRecord<>(CarEvent.checkin(V1, NOW + 1_000L)));
            h.processElement1(new StreamRecord<>(CarEvent.checkin(V1, NOW + 2_000L)));
            assertFalse("the checkins yield candidates", h.getOutput().isEmpty());
            assertEquals("one assignment map for two checkins of one row", 1, f.assignmentBuilds);
            broadcast(h, SavepointScenarios.row());
            h.processElement1(new StreamRecord<>(CarEvent.checkin(V1, NOW + 3_000L)));
            assertEquals("a new row rebuilds", 2, f.assignmentBuilds);
        }
    }
}
