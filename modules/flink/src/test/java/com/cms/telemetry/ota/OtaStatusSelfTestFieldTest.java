// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;

import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.Map;

import org.junit.Test;

import com.google.protobuf.CodedOutputStream;
import com.meridian.ota.v1.OtaState;
import com.meridian.ota.v1.OtaStatus;
import com.meridian.ota.v1.SelfTestResult;

/**
 * SDV v1b added {@code OtaStatus.self_test} (field 9, {@link SelfTestResult}; SDV {@code b904d61}). The status app
 * doesn't use it yet: a status carrying it, with a known or a future enum value, must decode and convert to exactly
 * the event the same status without it gives, and must never count as malformed.
 */
public class OtaStatusSelfTestFieldTest {

    private static final long T0 = 1_765_000_000_000L;
    private static final byte[] KEY = "MRDN0000000100001".getBytes(StandardCharsets.UTF_8);

    static final class RecordingMetrics implements OtaMetrics {
        private static final long serialVersionUID = 1L;
        final Map<String, Long> counters = new HashMap<>();

        @Override
        public void inc(String name) {
            counters.merge(name, 1L, Long::sum);
        }

        @Override
        public void record(String name, long value) {
            // not used here
        }
    }

    private static OtaStatus installed() {
        return OtaStatus.newBuilder().setOfferId("offer-1").setCampaignId("camp-1")
                .setState(OtaState.OTA_STATE_INSTALLED).setProgressPct(100).setSeq(7).setCarTimeMs(T0).build();
    }

    /** {@code installed()} with field 9 appended as a raw varint, so any enum number can be sent. */
    private static byte[] withRawSelfTest(int value) throws Exception {
        byte[] base = installed().toByteArray();
        byte[] out = new byte[base.length + 1 + CodedOutputStream.computeUInt32SizeNoTag(value)];
        System.arraycopy(base, 0, out, 0, base.length);
        CodedOutputStream cos = CodedOutputStream.newInstance(out, base.length, out.length - base.length);
        cos.writeEnum(9, value);
        cos.flush();
        return out;
    }

    private static void assertSameEvent(OtaStatusRecords.StatusEvent want, OtaStatusRecords.StatusEvent got) {
        assertNotNull(got);
        assertEquals(want.vin, got.vin);
        assertEquals(want.offerId, got.offerId);
        assertEquals(want.campaignId, got.campaignId);
        assertEquals(want.state, got.state);
        assertEquals(want.seq, got.seq);
        assertEquals(want.carTimeMs, got.carTimeMs);
        assertEquals(want.progressPct, got.progressPct);
        assertEquals(want.reasonCode, got.reasonCode);
        assertEquals(want.perTarget, got.perTarget);
    }

    @Test
    public void theCopyCarriesSelfTestAsField9() {
        assertEquals(9, OtaStatus.SELF_TEST_FIELD_NUMBER);
        assertEquals(1, SelfTestResult.SELF_TEST_RESULT_PASS.getNumber());
        assertEquals(3, SelfTestResult.SELF_TEST_RESULT_TIMEOUT.getNumber());
    }

    @Test
    public void aStatusWithEachSelfTestResultConvertsToTheSameEventAsWithout() {
        RecordingMetrics metrics = new RecordingMetrics();
        OtaStatusRecords.StatusEvent without = OtaStatusRecords.toStatusEvent(KEY, installed().toByteArray(), metrics);
        assertNotNull(without);
        for (SelfTestResult r : new SelfTestResult[] {SelfTestResult.SELF_TEST_RESULT_PASS,
                SelfTestResult.SELF_TEST_RESULT_FAIL, SelfTestResult.SELF_TEST_RESULT_TIMEOUT}) {
            byte[] wire = installed().toBuilder().setSelfTest(r).build().toByteArray();
            assertEquals(r, OtaStatusProcessor.decodeStatus(wire, metrics).getSelfTest());
            assertSameEvent(without, OtaStatusRecords.toStatusEvent(KEY, wire, metrics));
        }
        assertNull("no status counted as malformed", metrics.counters.get(OtaMetrics.STATUS_MALFORMED));
    }

    @Test
    public void aFutureSelfTestValueStillDecodes() throws Exception {
        RecordingMetrics metrics = new RecordingMetrics();
        OtaStatusRecords.StatusEvent without = OtaStatusRecords.toStatusEvent(KEY, installed().toByteArray(), metrics);
        byte[] wire = withRawSelfTest(42);
        OtaStatus decoded = OtaStatusProcessor.decodeStatus(wire, metrics);
        assertNotNull(decoded);
        assertEquals(SelfTestResult.UNRECOGNIZED, decoded.getSelfTest());
        assertSameEvent(without, OtaStatusRecords.toStatusEvent(KEY, wire, metrics));
        assertNull(metrics.counters.get(OtaMetrics.STATUS_MALFORMED));
    }
}
