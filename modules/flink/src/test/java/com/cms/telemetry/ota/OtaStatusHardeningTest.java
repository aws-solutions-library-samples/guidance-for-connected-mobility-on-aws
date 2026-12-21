// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotNull;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

import java.io.ByteArrayOutputStream;
import java.lang.reflect.InvocationTargetException;
import java.lang.reflect.Method;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicLong;

import org.junit.Test;

import com.cms.telemetry.ota.OtaStatusProcessor.CampaignTableWriter;
import com.cms.telemetry.ota.OtaStatusProcessor.Hold;
import com.cms.telemetry.ota.OtaStatusProcessor.Outputs;
import com.cms.telemetry.ota.OtaStatusProcessor.Thresholds;
import com.cms.telemetry.ota.OtaStatusProcessor.WaveHalted;
import com.cms.telemetry.ota.OtaStatusProcessor.WaveStage;
import com.google.protobuf.InvalidProtocolBufferException;
import com.meridian.ota.v1.OtaState;
import com.meridian.ota.v1.OtaStatus;

/**
 * Hardening of the OTA status app (SDV OTA v1a D31, security review G3 cycle 1).
 *
 * <ul>
 * <li>W7: protobuf-java at least 3.25.5 (CVE-2024-7254). A malformed or recursion-bomb {@code OtaStatus} is dropped
 * with the {@code StatusMalformed} metric and the stage keeps decoding. The decode seam is
 * {@code public static OtaStatus OtaStatusProcessor.decodeStatus(byte[] payload, OtaMetrics metrics)}, returning null
 * for a dropped record; it is looked up by reflection so this file compiles while T5.5 is open.</li>
 * <li>Wave health counts only VINs admitted to that wave ({@code onAdmitted}).</li>
 * </ul>
 */
public class OtaStatusHardeningTest {

    /** Counter the decode seam increments for every dropped record (add as OtaMetrics.STATUS_MALFORMED). */
    static final String STATUS_MALFORMED = "StatusMalformed";

    private static final long T0 = 1_765_000_000_000L;
    private static final long WINDOW = 15 * 60_000L;
    private static final long SLIDE = 60_000L;
    private static final int BOMB_DEPTH = 100_000;

    static final class RecordingMetrics implements OtaMetrics {
        private static final long serialVersionUID = 1L;
        final Map<String, Long> counters = new HashMap<>();

        @Override
        public void inc(String name) {
            counters.merge(name, 1L, Long::sum);
        }

        @Override
        public void record(String name, long value) {
        }
    }

    static final class RecordingOutputs implements Outputs {
        private static final long serialVersionUID = 1L;
        final List<WaveHalted> halted = new ArrayList<>();
        final List<Hold> holds = new ArrayList<>();

        @Override
        public void waveHalted(WaveHalted record) {
            halted.add(record);
        }

        @Override
        public void hold(Hold hold) {
            holds.add(hold);
        }
    }

    /** Valid OtaStatus prefix followed by BOMB_DEPTH nested start-group tags of unknown field 1000. */
    static byte[] recursionBomb() {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        byte[] valid = validStatus().toByteArray();
        out.write(valid, 0, valid.length);
        int tag = (1000 << 3) | 3; // wire type 3 = START_GROUP
        for (int i = 0; i < BOMB_DEPTH; i++) {
            int v = tag;
            while ((v & ~0x7F) != 0) {
                out.write((v & 0x7F) | 0x80);
                v >>>= 7;
            }
            out.write(v);
        }
        return out.toByteArray();
    }

    static OtaStatus validStatus() {
        return OtaStatus.newBuilder().setOfferId("offer-1").setCampaignId("camp-1")
                .setState(OtaState.OTA_STATE_DOWNLOADING).setSeq(1).setCarTimeMs(T0).build();
    }

    private static Method decodeSeam() {
        try {
            return OtaStatusProcessor.class.getMethod("decodeStatus", byte[].class, OtaMetrics.class);
        } catch (NoSuchMethodException e) {
            fail("not implemented: OtaStatusProcessor.decodeStatus(byte[], OtaMetrics) (T5.5, D31)");
            return null;
        }
    }

    private static OtaStatus decode(Method seam, byte[] payload, OtaMetrics metrics) {
        try {
            return (OtaStatus) seam.invoke(null, payload, metrics);
        } catch (InvocationTargetException e) {
            Throwable cause = e.getCause();
            if (cause instanceof UnsupportedOperationException) {
                fail("not implemented: OtaStatusProcessor.decodeStatus");
            }
            throw new AssertionError("decodeStatus must drop, not throw: " + cause, cause);
        } catch (IllegalAccessException e) {
            throw new AssertionError(e);
        }
    }

    // ---------------------------------------------------------------- W7 runtime pin (green)

    /**
     * CVE-2024-7254 is reachable where unknown groups are skipped rather than kept (DiscardUnknownFieldsParser, Lite,
     * map fields). Both parsers must refuse the bomb with an exception; 3.25.1 overflows the stack on the discard path.
     */
    @Test
    public void protobufRuntimeRefusesTheRecursionBombWithAnExceptionNotAStackOverflow() {
        byte[] bomb = recursionBomb();
        List<com.google.protobuf.Parser<OtaStatus>> parsers = List.of(OtaStatus.parser(),
                com.google.protobuf.DiscardUnknownFieldsParser.wrap(OtaStatus.parser()));
        for (com.google.protobuf.Parser<OtaStatus> parser : parsers) {
            try {
                parser.parseFrom(bomb);
                fail("a 100,000-deep group nest must not parse");
            } catch (InvalidProtocolBufferException expected) {
                // 3.25.5+: recursion limit enforced on skipped groups.
            } catch (StackOverflowError e) {
                fail("protobuf-java is affected by CVE-2024-7254 (StackOverflowError); pin >= 3.25.5");
            }
        }
    }

    // ---------------------------------------------------------------- W7 decode seam (red)

    @Test
    public void aRecursionBombIsDroppedWithAMetricAndDecodingContinues() {
        Method seam = decodeSeam();
        RecordingMetrics metrics = new RecordingMetrics();
        assertNull("the bomb is dropped", decode(seam, recursionBomb(), metrics));
        assertEquals(Long.valueOf(1), metrics.counters.get(STATUS_MALFORMED));
        OtaStatus next = decode(seam, validStatus().toByteArray(), metrics);
        assertNotNull("the stage keeps decoding after a dropped record", next);
        assertEquals(validStatus(), next);
        assertEquals(Long.valueOf(1), metrics.counters.get(STATUS_MALFORMED));
    }

    @Test
    public void aTruncatedStatusIsDroppedWithAMetric() {
        Method seam = decodeSeam();
        RecordingMetrics metrics = new RecordingMetrics();
        byte[] valid = validStatus().toByteArray();
        byte[] truncated = java.util.Arrays.copyOf(valid, valid.length - 1);
        assertNull(decode(seam, truncated, metrics));
        assertNull(decode(seam, new byte[] {(byte) 0xFF}, metrics));
        assertEquals(Long.valueOf(2), metrics.counters.get(STATUS_MALFORMED));
    }

    // ------------------------------------------------- wave health: admitted VINs only (red)

    private static String vin(String prefix, int i) {
        return String.format("%s%013d", prefix, i);
    }

    private static WaveStage wave(RecordingOutputs out) {
        return new WaveStage("camp-1", 1, new Thresholds(0.2, 0.05, WINDOW, SLIDE),
                new CampaignTableWriter("cms-staging-ota-campaigns"), out);
    }

    @Test
    public void failuresFromCarsNotAdmittedToTheWaveDoNotHaltIt() {
        RecordingOutputs out = new RecordingOutputs();
        WaveStage w = wave(out);
        for (int i = 0; i < 10; i++) {
            w.onAdmitted(vin("MRDN", i));
            w.onCarState(vin("MRDN", i), i == 0 ? OtaState.OTA_STATE_FAILED : OtaState.OTA_STATE_INSTALLED,
                    T0 + i * 1_000L);
        }
        // 1/10 admitted failed (below 0.2). Six statuses from cars outside the wave would make it 7/16.
        for (int i = 0; i < 6; i++) {
            w.onCarState(vin("MOUT", i), OtaState.OTA_STATE_FAILED, T0 + 20_000L + i);
        }
        AtomicLong clock = new AtomicLong(T0 + WINDOW);
        FakeCampaignTable ddb = new FakeCampaignTable(clock);
        assertFalse("non-admitted VINs must not count", w.evaluate(ddb, T0 + WINDOW, clock::get));
        assertTrue(out.halted.isEmpty());
        assertTrue(ddb.attempted.isEmpty());
    }

    @Test
    public void successesFromCarsNotAdmittedToTheWaveDoNotDiluteItsFailureRate() {
        RecordingOutputs out = new RecordingOutputs();
        WaveStage w = wave(out);
        for (int i = 0; i < 10; i++) {
            w.onAdmitted(vin("MRDN", i));
            w.onCarState(vin("MRDN", i), i < 3 ? OtaState.OTA_STATE_FAILED : OtaState.OTA_STATE_INSTALLED,
                    T0 + i * 1_000L);
        }
        // 3/10 admitted failed (above 0.2). Twenty INSTALLED from outside the wave would make it 3/30.
        for (int i = 0; i < 20; i++) {
            w.onCarState(vin("MOUT", i), OtaState.OTA_STATE_INSTALLED, T0 + 20_000L + i);
        }
        AtomicLong clock = new AtomicLong(T0 + WINDOW);
        FakeCampaignTable ddb = new FakeCampaignTable(clock);
        assertTrue("the wave's own failure rate halts it", w.evaluate(ddb, T0 + WINDOW, clock::get));
        assertEquals(1, out.halted.size());
        for (Hold h : out.holds) {
            assertTrue("HOLD only admitted cars: " + h.vin, h.vin.startsWith("MRDN"));
        }
    }
}
