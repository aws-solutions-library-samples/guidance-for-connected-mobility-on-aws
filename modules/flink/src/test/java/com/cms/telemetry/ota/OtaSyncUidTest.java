// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNotEquals;

import java.util.ArrayList;
import java.util.Arrays;
import java.util.Comparator;
import java.util.List;

import org.apache.flink.streaming.api.environment.StreamExecutionEnvironment;
import org.apache.flink.streaming.api.graph.StreamGraph;
import org.apache.flink.streaming.api.graph.StreamNode;
import org.junit.Test;

import com.cms.telemetry.ota.OtaSyncRecords.Control;
import com.meridian.ota.v1.OfferAction;
import com.meridian.ota.v1.OtaOffer;

/**
 * Pins the OTA sync job's operator uids and names in StreamGraph order (savepoint compatibility, R4), and the
 * revocation HOLD's {@code issuedAtMs} (D30).
 */
public class OtaSyncUidTest {

    private static final List<String> EXPECTED = Arrays.asList(
            "ota-sync-checkin-source|Source: OTA Checkin Source",
            "ota-sync-checkin-parser|OTA Checkin Parser",
            "ota-sync-inventory-source|Source: OTA Inventory Source",
            "ota-sync-control-source|Source: OTA Control Source",
            "ota-sync-control-parser|OTA Control Parser",
            "ota-sync-cohort-reload|OTA Cohort Reload",
            "ota-sync-campaign-refresh|Source: OTA Campaign Refresh",
            "ota-sync-vin-stage|OTA VIN Stage",
            "ota-sync-wave-admission|OTA Wave Admission",
            "ota-sync-offer-publisher|Sink: OTA Offer Publisher");

    @Test
    public void operatorUidsAndNamesArePinnedInOrder() {
        StreamExecutionEnvironment env = StreamExecutionEnvironment.getExecutionEnvironment();
        OtaSyncProcessor.buildJob(env, OtaSyncJobGraphTest.stagingLikeParams());
        StreamGraph graph = env.getStreamGraph();
        List<StreamNode> nodes = new ArrayList<>(graph.getStreamNodes());
        nodes.sort(Comparator.comparingInt(StreamNode::getId));
        List<String> actual = new ArrayList<>();
        for (StreamNode n : nodes) {
            actual.add(n.getTransformationUID() + "|" + n.getOperatorName());
        }
        assertEquals(EXPECTED, actual);
        List<String> uids = new ArrayList<>();
        for (String e : EXPECTED) {
            uids.add(e.substring(0, e.indexOf('|')));
        }
        assertEquals("OPERATOR_UIDS matches the graph", uids, OtaSyncProcessor.OPERATOR_UIDS);
    }

    @Test
    public void revocationHoldCarriesHoldIssuedAtNotProcessingTime() throws Exception {
        RecordingMetrics m = new RecordingMetrics();
        OtaMetrics prev = OtaSyncMetrics.bind(m);
        try {
            WaveAdmission adm = new WaveAdmission("camp-1", 2, 20.0, 5, 10, OtaSyncMetrics.BOUND);
            adm.open(1_000L);
            adm.offer("VIN-EARLY", 1_500L);
            adm.offer("VIN-LATE", 3_000L);
            long decidedAt = 2_000L;
            long holdIssuedAt = 2_100L;
            long now = 9_000L;
            Control halt = new Control(Control.WAVE_HALTED, "camp-1", 2, 0L, decidedAt, holdIssuedAt, null);

            List<OtaOfferSink.Publish> out = OtaSyncWaveFunction.revocationHolds(adm, halt, now);

            assertEquals(1, out.size());
            assertEquals(OtaSyncRecords.thingNameFor("VIN-LATE"), out.get(0).thingName);
            OtaOffer hold = OtaOffer.parseFrom(out.get(0).payload());
            assertEquals(OfferAction.OFFER_ACTION_HOLD, hold.getAction());
            assertEquals(holdIssuedAt, hold.getIssuedAtMs());
            assertNotEquals(now, hold.getIssuedAtMs());
            assertEquals(OtaOfferIds.of("camp-1", 2, "VIN-LATE"), hold.getOfferId());
            assertEquals(Long.valueOf(now - decidedAt), m.recorded);
        } finally {
            OtaSyncMetrics.restore(prev);
        }
    }

    private static final class RecordingMetrics implements OtaMetrics {
        private static final long serialVersionUID = 1L;
        Long recorded;

        @Override
        public void inc(String name) {
        }

        @Override
        public void record(String name, long value) {
            if (OtaMetrics.HALT_PROPAGATION_MS.equals(name)) {
                recorded = value;
            }
        }
    }
}
