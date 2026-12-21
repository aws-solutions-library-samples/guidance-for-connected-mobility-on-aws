// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static com.cms.telemetry.ota.SavepointScenarios.CID;
import static com.cms.telemetry.ota.SavepointScenarios.NOW;
import static com.cms.telemetry.ota.SavepointScenarios.T0;
import static com.cms.telemetry.ota.SavepointScenarios.V1;
import static com.cms.telemetry.ota.SavepointScenarios.V4;
import static com.cms.telemetry.ota.SavepointScenarios.V5;
import static com.cms.telemetry.ota.SavepointScenarios.WAVE1;
import static com.cms.telemetry.ota.SavepointScenarios.WAVE2;
import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertTrue;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.Base64;
import java.util.Collection;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

import org.apache.flink.api.common.typeinfo.TypeInformation;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.api.java.utils.ParameterTool;
import org.apache.flink.connector.kafka.source.KafkaSource;
import org.apache.flink.connector.kafka.source.enumerator.initializer.OffsetsInitializer;
import org.apache.flink.connector.kafka.source.split.KafkaPartitionSplit;
import org.apache.flink.streaming.api.operators.co.CoBroadcastWithKeyedOperator;
import org.apache.flink.streaming.runtime.streamrecord.StreamRecord;
import org.apache.flink.streaming.util.KeyedTwoInputStreamOperatorTestHarness;
import org.apache.kafka.common.TopicPartition;
import org.junit.Test;

import com.cms.telemetry.ota.OtaSyncProcessor.Campaign;
import com.cms.telemetry.ota.OtaSyncProcessor.CarState;
import com.cms.telemetry.ota.OtaSyncProcessor.Kind;
import com.cms.telemetry.ota.OtaSyncProcessor.VinStage;
import com.cms.telemetry.ota.OtaSyncRecords.Broadcast;
import com.cms.telemetry.ota.OtaSyncRecords.CampaignRow;
import com.cms.telemetry.ota.OtaSyncRecords.Candidate;
import com.cms.telemetry.ota.OtaSyncRecords.CarEvent;
import com.cms.telemetry.ota.OtaSyncRecords.Control;
import com.meridian.ota.v1.OfferAction;
import com.meridian.ota.v1.OtaOffer;
import com.meridian.ota.v1.SignedWaveAuthorization;

import software.amazon.awssdk.core.SdkBytes;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

/**
 * Prompt 421 (SDV issue 2026-12-17-ota-sync-cold-start-loses-wave-open): a stateless start of the OTA sync app
 * rebuilds every wave open, halt and cancel. Halt and cancel are a safety property: every scenario below asserts
 * that a halted wave still yields {@code HOLD} and a cancelled campaign still yields {@code CANCEL} after a start with
 * no state, from the {@code ota-control} replay alone, from the campaigns-table backstop alone, or both in either
 * order, and that neither path reopens a halted or cancelled wave.
 */
public class OtaSyncColdStartTest {

    private static final long HOLD_AT = NOW + 1_500L;
    private static final long CANCEL_AT = NOW + 10_000L;

    // ----------------------------------------------------------------- records

    private static Control opened(int wave, List<String> vins, long issuedAtMs) {
        return new Control(Control.WAVE_OPENED, CID, wave, issuedAtMs, 0L, 0L, signedAuth(wave, vins, issuedAtMs));
    }

    private static Control haltWave2(List<String> holdVins) {
        return new Control(Control.WAVE_HALTED, CID, 2, 0L, NOW + 500L, HOLD_AT, null, holdVins);
    }

    private static Control cancel() {
        return new Control(Control.CAMPAIGN_CANCELLED, CID, -1, CANCEL_AT, 0L, 0L, null);
    }

    /** {@link SavepointScenarios#signedAuth} with {@code issuedAtMs} replaced. */
    private static String signedAuth(int wave, List<String> vins, long issuedAtMs) {
        try {
            SignedWaveAuthorization swa = SignedWaveAuthorization.parseFrom(
                    Base64.getDecoder().decode(SavepointScenarios.signedAuth(wave, vins)));
            byte[] auth = com.meridian.ota.v1.WaveAuthorization.parseFrom(swa.getAuthorizationBytes()).toBuilder()
                    .setIssuedAtMs(issuedAtMs).build().toByteArray();
            return Base64.getEncoder().encodeToString(swa.toBuilder()
                    .setAuthorizationBytes(com.google.protobuf.ByteString.copyFrom(auth)).build().toByteArray());
        } catch (com.google.protobuf.InvalidProtocolBufferException e) {
            throw new AssertionError(e);
        }
    }

    // ------------------------------------------------------- ota-campaigns items

    private static AttributeValue s(String v) {
        return AttributeValue.builder().s(v).build();
    }

    private static AttributeValue n(long v) {
        return AttributeValue.builder().n(Long.toString(v)).build();
    }

    /** {@code authorizations[<wave>]} as {@code services/ota/signing.py} stores it. */
    private static AttributeValue storedAuth(int wave, List<String> vins, long issuedAtMs) {
        try {
            SignedWaveAuthorization swa = SignedWaveAuthorization.parseFrom(
                    Base64.getDecoder().decode(signedAuth(wave, vins, issuedAtMs)));
            Map<String, AttributeValue> m = new HashMap<>();
            m.put("wave", n(wave));
            m.put("authorizationBytes", AttributeValue.builder()
                    .b(SdkBytes.fromByteArray(swa.getAuthorizationBytes().toByteArray())).build());
            m.put("signatureDer", AttributeValue.builder()
                    .b(SdkBytes.fromByteArray(swa.getSignatureDer().toByteArray())).build());
            m.put("firstNotBeforeMs", n(T0));
            return AttributeValue.builder().m(m).build();
        } catch (com.google.protobuf.InvalidProtocolBufferException e) {
            throw new AssertionError(e);
        }
    }

    private static AttributeValue haltEntry(int wave, long decidedAtMs, long holdIssuedAtMs, Long clearedAtMs) {
        Map<String, AttributeValue> m = new HashMap<>();
        m.put("wave", n(wave));
        m.put("kind", s("OPERATOR"));
        m.put("decidedAtMs", n(decidedAtMs));
        m.put("holdIssuedAtMs", n(holdIssuedAtMs));
        if (clearedAtMs != null) {
            m.put("clearedAtMs", n(clearedAtMs));
        }
        return AttributeValue.builder().m(m).build();
    }

    /**
     * An {@code ota-campaigns} item with {@code status}, both waves authorized at {@code T0}, and {@code halts} as
     * its {@code haltHistory}; a CANCELLED item also carries {@code cancellation.issuedAtMs}.
     */
    private static Map<String, AttributeValue> item(String status, AttributeValue... halts) {
        Map<String, AttributeValue> auths = new HashMap<>();
        auths.put("1", storedAuth(1, WAVE1, T0));
        auths.put("2", storedAuth(2, WAVE2, T0));
        Map<String, AttributeValue> it = new HashMap<>();
        it.put("campaignId", s(CID));
        it.put("status", s(status));
        it.put("authorizations", AttributeValue.builder().m(auths).build());
        it.put("haltHistory", AttributeValue.builder().l(Arrays.asList(halts)).build());
        if (OtaSyncCampaignSource.STATUS_CANCELLED.equals(status)) {
            it.put("cancellation", AttributeValue.builder().m(Collections.singletonMap("issuedAtMs", n(CANCEL_AT)))
                    .build());
        }
        return it;
    }

    private static List<Broadcast> backstop(String status, AttributeValue... halts) {
        CampaignRow row = SavepointScenarios.row().withStatus(status);
        return OtaSyncCampaignSource.elementsFor(row, item(status, halts), new OtaWaveAdmissionTest.CountingMetrics());
    }

    // ----------------------------------------------------------------- harnesses

    private static KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> vinHarness()
            throws Exception {
        KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> h =
                SavepointScenarios.configure(new KeyedTwoInputStreamOperatorTestHarness<>(
                        new CoBroadcastWithKeyedOperator<>(new OtaSyncVinFunction("lks-vehicle-state", "us-west-2",
                                300_000L, 600_000L, "", "", new SavepointScenarios.NoCar(),
                                new OtaSyncCancelResendTest.FreshSignals()),
                                Arrays.asList(OtaSyncVinFunction.CAMPAIGNS, OtaSyncVinFunction.CONTROL)),
                        new OtaSyncProcessor.CarKey(), null, Types.STRING, OtaTypes.KEYED_MAX_PARALLELISM, 1, 0));
        h.open();
        h.setProcessingTime(NOW);
        return h;
    }

    private static KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish>
            waveHarness() throws Exception {
        KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> h =
                SavepointScenarios.SyncWave.cast(new SavepointScenarios.SyncWave().harness());
        h.open();
        h.setProcessingTime(NOW + 3_000L);
        return h;
    }

    private static void feed(KeyedTwoInputStreamOperatorTestHarness<String, ?, Broadcast, ?> h, List<Broadcast> bs)
            throws Exception {
        for (Broadcast b : bs) {
            h.processElement2(new StreamRecord<>(b));
        }
    }

    private static List<Broadcast> topic(Control... records) {
        List<Broadcast> out = new ArrayList<>();
        for (Control c : records) {
            out.add(Broadcast.of(c));
        }
        return out;
    }

    private static List<Broadcast> concat(List<Broadcast> a, List<Broadcast> b) {
        List<Broadcast> out = new ArrayList<>(a);
        out.addAll(b);
        return out;
    }

    private static List<Candidate> checkin(
            KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> h, String vin)
            throws Exception {
        h.processElement1(new StreamRecord<>(CarEvent.inventory(vin, Collections.singletonMap("zcu-front", "1.0.0"))));
        h.setProcessingTime(NOW + 3_000L);
        h.processElement1(new StreamRecord<>(CarEvent.checkin(vin, NOW + 2_000L)));
        List<Candidate> out = new ArrayList<>();
        for (Object o : h.getOutput()) {
            if (o instanceof StreamRecord) {
                out.add((Candidate) ((StreamRecord<?>) o).getValue());
            }
        }
        h.getOutput().clear();
        return out;
    }

    private static List<OtaOffer> drain(
            KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> h)
            throws Exception {
        List<OtaOffer> out = new ArrayList<>();
        for (Object o : h.getOutput()) {
            if (o instanceof StreamRecord) {
                out.add(OtaOffer.parseFrom(((OtaOfferSink.Publish) ((StreamRecord<?>) o).getValue()).payload()));
            }
        }
        h.getOutput().clear();
        return out;
    }

    /**
     * Runs one stateless start fed {@code broadcast} through both stages: V1 (wave 1) and V4 (wave 2) check in, and
     * each stage's output for that car goes to a fresh wave stage. Returns the publishes per VIN.
     */
    private static Map<String, List<OtaOffer>> statelessStart(List<Broadcast> broadcast) throws Exception {
        Map<String, List<OtaOffer>> out = new HashMap<>();
        try (KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> vin = vinHarness();
                KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> wave =
                        waveHarness()) {
            feed(vin, broadcast);
            feed(wave, broadcast);
            drain(wave); // a replay alone sends nothing to V1 or V4 (no holdVins in these scenarios)
            for (String v : Arrays.asList(V1, V4)) {
                for (Candidate c : checkin(vin, v)) {
                    wave.processElement1(new StreamRecord<>(c));
                }
                out.put(v, drain(wave));
            }
        }
        return out;
    }

    private static OfferAction only(List<OtaOffer> offers, String what) {
        assertEquals(what + ": exactly one publish, got " + offers, 1, offers.size());
        return offers.get(0).getAction();
    }

    // ------------------------------------------------- source start positions

    /** Offsets retriever where the group has committed 100 of 200 records on every partition. */
    private static final class CommittedPastEverything implements OffsetsInitializer.PartitionOffsetsRetriever {
        private static Map<TopicPartition, Long> each(Collection<TopicPartition> ps, long v) {
            Map<TopicPartition, Long> m = new HashMap<>();
            for (TopicPartition p : ps) {
                m.put(p, v);
            }
            return m;
        }

        @Override
        public Map<TopicPartition, Long> committedOffsets(Collection<TopicPartition> ps) {
            return each(ps, 100L);
        }

        @Override
        public Map<TopicPartition, Long> endOffsets(Collection<TopicPartition> ps) {
            return each(ps, 200L);
        }

        @Override
        public Map<TopicPartition, Long> beginningOffsets(Collection<TopicPartition> ps) {
            return each(ps, 0L);
        }

        @Override
        public Map<TopicPartition, org.apache.kafka.clients.consumer.OffsetAndTimestamp> offsetsForTimes(
                Map<TopicPartition, Long> timestamps) {
            return Collections.emptyMap();
        }
    }

    private static Map<TopicPartition, Long> startOf(KafkaSource<?> source, String topic) throws Exception {
        java.lang.reflect.Field f = KafkaSource.class.getDeclaredField("startingOffsetsInitializer");
        f.setAccessible(true);
        OffsetsInitializer init = (OffsetsInitializer) f.get(source);
        return init.getPartitionOffsets(Arrays.asList(new TopicPartition(topic, 0), new TopicPartition(topic, 1),
                new TopicPartition(topic, 2)), new CommittedPastEverything());
    }

    @Test
    public void controlAndInventoryStartAtTheEarliestRetainedRecordNotTheCommittedOffset() throws Exception {
        ParameterTool params = ParameterTool.fromMap(Collections.<String, String>emptyMap());
        java.util.Properties props = new java.util.Properties();
        Map<TopicPartition, Long> control = startOf(
                OtaSyncProcessor.controlSource(params, "localhost:9092", "ota-sync-processor", props), "ota-control");
        Map<TopicPartition, Long> inventory = startOf(
                OtaSyncProcessor.inventorySource(params, "localhost:9092", "ota-sync-processor", props),
                "ota-inventory");
        for (Map<TopicPartition, Long> m : Arrays.asList(control, inventory)) {
            assertEquals(3, m.size());
            for (Map.Entry<TopicPartition, Long> e : m.entrySet()) {
                // The beginning offset, or the reader-resolved EARLIEST marker; never the committed 100 or the
                // COMMITTED marker.
                long v = e.getValue();
                assertTrue(e.getKey() + " starts at " + v + ", not the beginning",
                        v == 0L || v == KafkaPartitionSplit.EARLIEST_OFFSET);
            }
        }
    }

    // ------------------------------------------- stateless start: topic replay only

    @Test
    public void topicReplayAloneResumesOffersAndKeepsTheHaltWhateverTheOrder() throws Exception {
        CampaignRow row = SavepointScenarios.row();
        Control open1 = opened(1, WAVE1, T0);
        Control open2 = opened(2, WAVE2, T0);
        Control halt2 = haltWave2(Collections.<String>emptyList());
        // Every key lands on its own partition, so the replay interleaves them in any order.
        List<List<Broadcast>> orders = Arrays.asList(
                concat(topic(open1, open2, halt2), Collections.singletonList(Broadcast.of(row))),
                concat(topic(halt2, open2, open1), Collections.singletonList(Broadcast.of(row))),
                concat(Collections.singletonList(Broadcast.of(row)), topic(open2, halt2, open1)),
                concat(Collections.singletonList(Broadcast.of(row)), topic(halt2, open1, open2)));
        for (List<Broadcast> order : orders) {
            Map<String, List<OtaOffer>> got = statelessStart(order);
            assertEquals("wave 1 offers again", OfferAction.OFFER_ACTION_OFFER, only(got.get(V1), "V1"));
            assertEquals("halted wave 2 still HOLDs", OfferAction.OFFER_ACTION_HOLD, only(got.get(V4), "V4"));
            assertEquals(HOLD_AT, got.get(V4).get(0).getIssuedAtMs());
        }
    }

    @Test
    public void topicReplayOfAResumedWaveOffersWhateverTheOrder() throws Exception {
        CampaignRow row = SavepointScenarios.row();
        Control halt2 = haltWave2(Collections.<String>emptyList());
        Control resumed2 = opened(2, WAVE2, HOLD_AT + 1L);
        for (List<Broadcast> order : Arrays.asList(topic(halt2, resumed2), topic(resumed2, halt2))) {
            Map<String, List<OtaOffer>> got = statelessStart(
                    concat(Collections.singletonList(Broadcast.of(row)), concat(topic(opened(1, WAVE1, T0)), order)));
            OfferAction a = only(got.get(V4), "V4");
            assertTrue("a newer WaveOpened clears the halt: " + a,
                    a == OfferAction.OFFER_ACTION_OFFER || a == OfferAction.OFFER_ACTION_RESUME);
        }
    }

    @Test
    public void topicReplayAloneKeepsTheCancel() throws Exception {
        CampaignRow cancelled = SavepointScenarios.row().withStatus(OtaSyncCampaignSource.STATUS_CANCELLED);
        for (List<Broadcast> order : Arrays.asList(
                concat(topic(opened(1, WAVE1, T0), cancel()), Collections.singletonList(Broadcast.of(cancelled))),
                concat(Collections.singletonList(Broadcast.of(cancelled)), topic(cancel(), opened(1, WAVE1, T0))))) {
            Map<String, List<OtaOffer>> got = statelessStart(order);
            assertEquals(OfferAction.OFFER_ACTION_CANCEL, only(got.get(V1), "V1"));
            assertEquals(OfferAction.OFFER_ACTION_CANCEL, only(got.get(V4), "V4"));
            assertEquals(CANCEL_AT, got.get(V1).get(0).getIssuedAtMs());
        }
    }

    @Test
    public void waveStageAloneRefusesACandidateOfAHaltedWaveAfterAStatelessStart() throws Exception {
        // A candidate the VIN stage let through before it saw the halt, reaching a fresh wave stage whose row still
        // reads RUNNING (eventually consistent scan): the stored halt alone must refuse it, whatever the replay order.
        Control halt2 = haltWave2(Collections.<String>emptyList());
        Control open2 = opened(2, WAVE2, T0);
        for (List<Broadcast> order : Arrays.asList(topic(halt2, open2), topic(open2, halt2))) {
            try (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> wave =
                    waveHarness()) {
                feed(wave, concat(Arrays.asList(Broadcast.of(SavepointScenarios.row()),
                        Broadcast.of(opened(1, WAVE1, T0))), order));
                drain(wave);
                wave.processElement1(new StreamRecord<>(SavepointScenarios.SyncWave.cand(V4, 2)));
                assertTrue("no offer for a halted wave", drain(wave).isEmpty());
                wave.processElement1(new StreamRecord<>(SavepointScenarios.SyncWave.cand(V1, 1)));
                assertEquals("wave 1 still admits (the refusal is the halt, not a dead harness)",
                        OfferAction.OFFER_ACTION_OFFER, only(drain(wave), "V1"));
            }
        }
    }

    // --------------------------------------- stateless start: campaigns table only

    @Test
    public void backstopAloneResumesARunningCampaign() throws Exception {
        Map<String, List<OtaOffer>> got = statelessStart(backstop(OtaSyncRecords.STATUS_RUNNING));
        assertEquals(OfferAction.OFFER_ACTION_OFFER, only(got.get(V1), "V1"));
        assertEquals(OfferAction.OFFER_ACTION_OFFER, only(got.get(V4), "V4"));
    }

    @Test
    public void backstopAloneKeepsAHaltedWaveHeldAndOffersNothing() throws Exception {
        Map<String, List<OtaOffer>> got = statelessStart(
                backstop(OtaSyncRecords.STATUS_HALTED, haltEntry(2, NOW + 500L, HOLD_AT, null)));
        assertTrue("a HALTED campaign admits nobody: " + got.get(V1), got.get(V1).isEmpty());
        assertEquals("the halted wave's HOLD survives a stateless start", OfferAction.OFFER_ACTION_HOLD,
                only(got.get(V4), "V4"));
        assertEquals(HOLD_AT, got.get(V4).get(0).getIssuedAtMs());
    }

    @Test
    public void backstopAloneKeepsTheCancel() throws Exception {
        Map<String, List<OtaOffer>> got = statelessStart(backstop(OtaSyncCampaignSource.STATUS_CANCELLED));
        assertEquals(OfferAction.OFFER_ACTION_CANCEL, only(got.get(V1), "V1"));
        assertEquals(OfferAction.OFFER_ACTION_CANCEL, only(got.get(V4), "V4"));
        assertEquals(CANCEL_AT, got.get(V4).get(0).getIssuedAtMs());
    }

    @Test
    public void backstopDerivesNoOpenFromAHaltedOrCancelledRowAndSkipsClearedHalts() {
        OtaWaveAdmissionTest.CountingMetrics m = new OtaWaveAdmissionTest.CountingMetrics();
        for (String status : Arrays.asList(OtaSyncRecords.STATUS_HALTED, OtaSyncCampaignSource.STATUS_CANCELLED)) {
            for (Control c : OtaSyncCampaignSource.derivedControls(
                    item(status, haltEntry(2, NOW + 500L, HOLD_AT, null)), m)) {
                assertFalse(status + " row derived " + c.type, Control.WAVE_OPENED.equals(c.type));
            }
        }
        List<Control> running = OtaSyncCampaignSource.derivedControls(item(OtaSyncRecords.STATUS_RUNNING,
                haltEntry(2, NOW + 500L, HOLD_AT, NOW + 900L)), m);
        assertEquals("two opens, the cleared halt skipped: " + running, 2, running.size());
        for (Control c : running) {
            assertEquals(Control.WAVE_OPENED, c.type);
            assertEquals(T0, c.issuedAtMs);
            assertNotNull(OtaSyncRecords.parseControl("{\"type\":\"WaveOpened\",\"campaignId\":\"" + CID
                    + "\",\"wave\":" + c.wave + ",\"issuedAtMs\":" + c.issuedAtMs + ",\"signedAuthorization\":\""
                    + c.signedAuthorization + "\"}"));
        }
        assertEquals(0, m.get(OtaSyncMetrics.BACKSTOP_FIELD_REFUSED));
    }

    @Test
    public void backstopRefusesAnAuthorizationNamingAnotherWaveOrCampaign() {
        OtaWaveAdmissionTest.CountingMetrics m = new OtaWaveAdmissionTest.CountingMetrics();
        Map<String, AttributeValue> it = item(OtaSyncRecords.STATUS_RUNNING);
        Map<String, AttributeValue> auths = new HashMap<>(it.get("authorizations").m());
        auths.put("3", storedAuth(2, WAVE2, T0)); // wave-2 bytes stored under wave 3
        it.put("authorizations", AttributeValue.builder().m(auths).build());
        it.put("campaignId", s("camp-other"));
        assertTrue(OtaSyncCampaignSource.derivedControls(it, m).isEmpty());
        assertEquals(3, m.get(OtaSyncMetrics.BACKSTOP_FIELD_REFUSED));
    }

    // ------------------------------------------------ both sources, either order

    /** A SYSTEM halt entry as {@code OtaStatusProcessor.CampaignTableWriter.writeHalt} stores it: no hold time. */
    private static AttributeValue systemHaltEntry(int wave, long decidedAtMs) {
        Map<String, AttributeValue> m = new HashMap<>();
        m.put("wave", n(wave));
        m.put("kind", s("SYSTEM"));
        m.put("decidedAtMs", n(decidedAtMs));
        m.put("reason", s("FAILURE_RATE"));
        return AttributeValue.builder().m(m).build();
    }

    @Test
    public void backstopAloneKeepsASystemHaltThatStoresNoHoldTime() throws Exception {
        OtaWaveAdmissionTest.CountingMetrics m = new OtaWaveAdmissionTest.CountingMetrics();
        // decidedAtMs before the stored authorizations' issuedAtMs (T0): the hold must still be after them.
        List<Control> derived = OtaSyncCampaignSource.derivedControls(
                item(OtaSyncRecords.STATUS_HALTED, systemHaltEntry(2, T0 - 5_000L)), m);
        assertEquals(0, m.get(OtaSyncMetrics.BACKSTOP_FIELD_REFUSED));
        assertEquals(1, derived.size());
        assertEquals(Control.WAVE_HALTED, derived.get(0).type);
        assertEquals("strictly after every stored authorization", T0 + 1L, derived.get(0).holdIssuedAtMs);

        Map<String, List<OtaOffer>> got = statelessStart(
                backstop(OtaSyncRecords.STATUS_HALTED, systemHaltEntry(2, T0 - 5_000L)));
        assertTrue(got.get(V1).isEmpty());
        assertEquals("a SYSTEM halt's HOLD survives a stateless start", OfferAction.OFFER_ACTION_HOLD,
                only(got.get(V4), "V4"));
        assertEquals(T0 + 1L, got.get(V4).get(0).getIssuedAtMs());
        // With the wave's (older) WaveOpened replayed from the topic in either order, the derived halt still wins.
        List<Broadcast> sys = backstop(OtaSyncRecords.STATUS_HALTED, systemHaltEntry(2, T0 - 5_000L));
        for (List<Broadcast> order : Arrays.asList(concat(sys, topic(opened(2, WAVE2, T0))),
                concat(topic(opened(2, WAVE2, T0)), sys))) {
            assertEquals(OfferAction.OFFER_ACTION_HOLD, only(statelessStart(order).get(V4), "V4 with topic open"));
        }
        // A decidedAtMs after every authorization is used as is.
        assertEquals(NOW, OtaSyncCampaignSource.derivedControls(
                item(OtaSyncRecords.STATUS_HALTED, systemHaltEntry(2, NOW)), m).get(0).holdIssuedAtMs);
    }

    @Test
    public void systemHaltTopicRecordReplacesItsDerivedCopyAndSendsItsHoldVins() throws Exception {
        try (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> wave =
                waveHarness()) {
            feed(wave, backstop(OtaSyncRecords.STATUS_HALTED, systemHaltEntry(2, NOW + 500L)));
            drain(wave);
            feed(wave, topic(haltWave2(Collections.singletonList(V5)))); // the status app's later hold time
            List<OtaOffer> held = drain(wave);
            assertEquals(1, held.size());
            assertEquals(OfferAction.OFFER_ACTION_HOLD, held.get(0).getAction());
            assertEquals(HOLD_AT, held.get(0).getIssuedAtMs());
            wave.processElement1(new StreamRecord<>(new Candidate(V4, CID, 2, true, HOLD_AT)));
            assertEquals(HOLD_AT, drain(wave).get(0).getIssuedAtMs());
        }
    }

    @Test
    public void aRepeatedBackstopCopyDoesNoKeyedStateWork() throws Exception {
        OtaSyncWaveFunction f = new OtaSyncWaveFunction(20.0, 10);
        try (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> wave =
                SavepointScenarios.configure(new KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast,
                        OtaOfferSink.Publish>(new CoBroadcastWithKeyedOperator<>(f,
                                Arrays.asList(OtaSyncVinFunction.CAMPAIGNS, OtaSyncVinFunction.CONTROL)),
                        new OtaSyncProcessor.WaveKey(), null, Types.STRING, OtaTypes.KEYED_MAX_PARALLELISM, 1, 0))) {
            wave.open();
            wave.setProcessingTime(NOW);
            List<Broadcast> pass = backstop(OtaSyncCampaignSource.STATUS_CANCELLED);
            feed(wave, pass);
            int first = f.keyedPasses;
            assertTrue("the first pass applies its records", first > 0);
            feed(wave, pass);
            feed(wave, backstop(OtaSyncCampaignSource.STATUS_CANCELLED));
            assertEquals("later copies are skipped", first, f.keyedPasses);
            feed(wave, topic(cancel()));
            assertEquals("a topic record is always applied", first + 1, f.keyedPasses);
        }
    }

    // ------------------------------------------------ both sources, either order (operator halts)

    @Test
    public void staleBackstopOpenNeverReopensAHaltedWave() throws Exception {
        // An eventually consistent scan still shows RUNNING with wave 2's old authorization after the halt.
        List<Broadcast> stale = backstop(OtaSyncRecords.STATUS_RUNNING);
        Control halt2 = haltWave2(Collections.<String>emptyList());
        for (List<Broadcast> order : Arrays.asList(concat(topic(halt2), stale), concat(stale, topic(halt2)))) {
            Map<String, List<OtaOffer>> got = statelessStart(order);
            assertEquals(OfferAction.OFFER_ACTION_HOLD, only(got.get(V4), "V4"));
        }
    }

    @Test
    public void backstopAndTopicTogetherKeepHaltAndCancelInEitherOrder() throws Exception {
        List<Broadcast> halted = backstop(OtaSyncRecords.STATUS_HALTED, haltEntry(2, NOW + 500L, HOLD_AT, null));
        List<Broadcast> haltTopic = topic(opened(1, WAVE1, T0), opened(2, WAVE2, T0), haltWave2(
                Collections.<String>emptyList()));
        for (List<Broadcast> order : Arrays.asList(concat(halted, haltTopic), concat(haltTopic, halted))) {
            assertEquals(OfferAction.OFFER_ACTION_HOLD, only(statelessStart(order).get(V4), "V4"));
        }
        List<Broadcast> cancelled = backstop(OtaSyncCampaignSource.STATUS_CANCELLED);
        List<Broadcast> cancelTopic = topic(opened(1, WAVE1, T0), cancel());
        for (List<Broadcast> order : Arrays.asList(concat(cancelled, cancelTopic), concat(cancelTopic, cancelled))) {
            Map<String, List<OtaOffer>> got = statelessStart(order);
            assertEquals(OfferAction.OFFER_ACTION_CANCEL, only(got.get(V1), "V1"));
            assertEquals(OfferAction.OFFER_ACTION_CANCEL, only(got.get(V4), "V4"));
        }
    }

    @Test
    public void topicHaltAfterItsBackstopCopyStillSendsItsHoldVins() throws Exception {
        try (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> wave =
                waveHarness()) {
            feed(wave, backstop(OtaSyncRecords.STATUS_HALTED, haltEntry(2, NOW + 500L, HOLD_AT, null)));
            assertTrue(drain(wave).isEmpty());
            feed(wave, topic(haltWave2(Collections.singletonList(V5))));
            List<OtaOffer> held = drain(wave);
            assertEquals("V5's HOLD from holdVins: " + held, 1, held.size());
            assertEquals(OfferAction.OFFER_ACTION_HOLD, held.get(0).getAction());
            assertEquals(OtaOfferIds.of(CID, 2, V5), held.get(0).getOfferId());
            // The next refresh's copy neither re-sends nor replaces the stored topic record.
            feed(wave, backstop(OtaSyncRecords.STATUS_HALTED, haltEntry(2, NOW + 500L, HOLD_AT, null)));
            feed(wave, topic(haltWave2(Collections.singletonList(V5))));
            assertTrue("a replay sends nothing new", drain(wave).isEmpty());
        }
    }

    // ------------------------------------------------ security review c1 hardening

    @Test
    public void aCancellationOnTheItemWinsWhateverItsStatusSays() throws Exception {
        // S1: status is writable by the status role; cancellation only by the API role.
        Map<String, AttributeValue> forged = item(OtaSyncCampaignSource.STATUS_CANCELLED);
        forged.put("status", s(OtaSyncRecords.STATUS_RUNNING));
        OtaWaveAdmissionTest.CountingMetrics m = new OtaWaveAdmissionTest.CountingMetrics();
        List<Control> derived = OtaSyncCampaignSource.derivedControls(forged, m);
        assertEquals("only the cancel: " + derived, 1, derived.size());
        assertEquals(Control.CAMPAIGN_CANCELLED, derived.get(0).type);
        assertEquals(CANCEL_AT, derived.get(0).issuedAtMs);
        Map<String, List<OtaOffer>> got = statelessStart(OtaSyncCampaignSource.elementsFor(
                SavepointScenarios.row(), forged, m));
        assertEquals(OfferAction.OFFER_ACTION_CANCEL, only(got.get(V1), "V1"));
        assertEquals(OfferAction.OFFER_ACTION_CANCEL, only(got.get(V4), "V4"));
    }

    @Test
    public void aHoldOrCancelTimeFarAheadOfTheClockIsRefused() {
        // S2: such a halt would outrank every later resume for the life of the job's state.
        OtaWaveAdmissionTest.CountingMetrics m = new OtaWaveAdmissionTest.CountingMetrics();
        long now = NOW;
        long ahead = now + OtaSyncCampaignSource.MAX_FUTURE_SKEW_MS + 1L;
        assertTrue(OtaSyncCampaignSource.derivedControls(
                item(OtaSyncRecords.STATUS_HALTED, haltEntry(2, now, ahead, null)), m, now).isEmpty());
        assertTrue(OtaSyncCampaignSource.derivedControls(
                item(OtaSyncRecords.STATUS_HALTED, systemHaltEntry(2, ahead)), m, now).isEmpty());
        assertTrue("a decision time ahead alone is refused too", OtaSyncCampaignSource.derivedControls(
                item(OtaSyncRecords.STATUS_HALTED, haltEntry(2, ahead, now, null)), m, now).isEmpty());
        Map<String, AttributeValue> cancelled = item(OtaSyncCampaignSource.STATUS_CANCELLED);
        cancelled.put("cancellation", AttributeValue.builder()
                .m(Collections.singletonMap("issuedAtMs", n(ahead))).build());
        assertTrue(OtaSyncCampaignSource.derivedControls(cancelled, m, now).isEmpty());
        assertEquals(4, m.get(OtaSyncMetrics.BACKSTOP_FIELD_REFUSED));
        // At the bound it is still accepted.
        long edge = now + OtaSyncCampaignSource.MAX_FUTURE_SKEW_MS;
        assertEquals(edge, OtaSyncCampaignSource.derivedControls(
                item(OtaSyncRecords.STATUS_HALTED, haltEntry(2, now, edge, null)), m, now).get(0).holdIssuedAtMs);
    }

    @Test
    public void refreshScansAreStronglyConsistent() {
        // S4: an eventually consistent scan right after a halt commit could show the stale RUNNING item.
        for (software.amazon.awssdk.services.dynamodb.model.ScanRequest scan
                : OtaSyncCampaignSource.scanRequests("cms-staging-ota-campaigns")) {
            assertEquals(Boolean.TRUE, scan.consistentRead());
        }
    }

    @Test
    public void aReplayedHaltOlderThanTheCarsGateRetentionPushesNoHoldVins() throws Exception {
        // S3: ota-control is compact-only, so a stateless start replays every halt ever written.
        try (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> wave =
                waveHarness()) {
            wave.setProcessingTime(HOLD_AT + OtaSyncWaveFunction.CAR_GATE_RETENTION_MS + 1L);
            feed(wave, topic(haltWave2(Collections.singletonList(V5))));
            assertTrue("a pruned halt pushes nothing", drain(wave).isEmpty());
        }
        try (KeyedTwoInputStreamOperatorTestHarness<String, Candidate, Broadcast, OtaOfferSink.Publish> wave =
                waveHarness()) {
            wave.setProcessingTime(HOLD_AT + OtaSyncWaveFunction.CAR_GATE_RETENTION_MS);
            feed(wave, topic(haltWave2(Collections.singletonList(V5))));
            assertEquals("a halt inside the retention still pushes", 1, drain(wave).size());
        }
    }

    // ------------------------------------------------------------------- stall metric

    @Test
    public void checkinNoWaveOpenCountsOnlyARunningCampaignWithoutAnyAuthorization() {
        OtaWaveAdmissionTest.CountingMetrics m = new OtaWaveAdmissionTest.CountingMetrics();
        VinStage stage = new VinStage(m);
        CampaignRow row = SavepointScenarios.row();
        CarState car = new CarState(Collections.singletonMap("zcu-front", "1.0.0"), Collections.<String>emptySet(),
                null, null);
        Campaign stalled = new Campaign(CID, row.fromVersions, row.assignment(), false, 600_000L, false);
        stage.onCheckin(V1, NOW, NOW, car, Collections.singletonList(stalled));
        assertEquals(1, m.get(OtaSyncMetrics.CHECKIN_NO_WAVE_OPEN));

        stage.onCheckin(V1, NOW, NOW, car, Collections.singletonList(stage.onWaveOpened(stalled, 1, T0)));
        stage.onCheckin(V1, NOW, NOW, car, Collections.singletonList(stage.onWaveHalted(stalled, 1, HOLD_AT)));
        stage.onCheckin(V4, NOW, NOW, car, Collections.singletonList(stage.onWaveHalted(stalled, 1, HOLD_AT)));
        stage.onCheckin(V1, NOW, NOW, car, Collections.singletonList(stage.onCampaignCancelled(stalled, CANCEL_AT)));
        assertEquals("opened, halted or cancelled campaigns are not stalled", 1,
                m.get(OtaSyncMetrics.CHECKIN_NO_WAVE_OPEN));
        // The stalled checkin is still evaluated as before (here: no signals, so rules unknown, fail closed).
        assertEquals(Kind.REFUSED_RULES_UNKNOWN, stage.onCheckin(V1, NOW, NOW, car, Collections.singletonList(
                stalled)).get(0).kind);
    }

    @Test
    public void backstopFlagSurvivesTheBroadcastCodec() throws Exception {
        Broadcast b = OtaStateCodecRoundTripTest.roundTrip(TypeInformation.of(Broadcast.class),
                Broadcast.backstop(cancel()));
        assertTrue(b.backstop);
        assertEquals(CANCEL_AT, b.control.issuedAtMs);
        assertFalse(OtaStateCodecRoundTripTest.roundTrip(TypeInformation.of(Broadcast.class),
                Broadcast.of(cancel())).backstop);
    }
}
