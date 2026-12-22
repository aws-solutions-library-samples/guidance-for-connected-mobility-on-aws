// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;

import java.util.HashMap;
import java.util.Map;

import org.junit.Test;

import com.cms.telemetry.ota.WaveAdmission.Decision;

/** WaveAdmission (SDV OTA v1a D6, D7, S9; metric names from "Flink apps" item 4). Red until T5.4. */
public class OtaWaveAdmissionTest {

    static final class CountingMetrics implements OtaMetrics {
        private static final long serialVersionUID = 1L;
        final Map<String, Integer> counts = new HashMap<>();
        final Map<String, java.util.List<Long>> samples = new HashMap<>();

        @Override
        public void inc(String name) {
            counts.merge(name, 1, Integer::sum);
        }

        @Override
        public void record(String name, long value) {
            samples.computeIfAbsent(name, k -> new java.util.ArrayList<>()).add(value);
        }

        java.util.List<Long> samples(String name) {
            return samples.getOrDefault(name, java.util.Collections.emptyList());
        }

        int get(String name) {
            return counts.getOrDefault(name, 0);
        }
    }

    private static final long T0 = 1_765_000_000_000L;

    private static WaveAdmission openWave(double rate, int burst, int size, CountingMetrics m) {
        WaveAdmission w = new WaveAdmission("camp-1", 1, rate, burst, size, m);
        w.open(T0);
        return w;
    }

    @Test
    public void rateLimitRefusesBeyondTheBucketAndRefillsOverTime() {
        CountingMetrics m = new CountingMetrics();
        WaveAdmission w = openWave(2.0, 2, 100, m);
        assertEquals(Decision.ADMITTED, w.offer("VIN00000000000001", T0));
        assertEquals(Decision.ADMITTED, w.offer("VIN00000000000002", T0));
        assertEquals(Decision.REFUSED_RATE, w.offer("VIN00000000000003", T0));
        // 2 tokens/s: one token is back after 500 ms.
        assertEquals(Decision.ADMITTED, w.offer("VIN00000000000003", T0 + 500));
        assertEquals(3, w.admitted().size());
    }

    @Test
    public void reOfferOfAnAdmittedCarIsIdempotentAndSpendsNoToken() {
        CountingMetrics m = new CountingMetrics();
        WaveAdmission w = openWave(1.0, 1, 100, m);
        assertEquals(Decision.ADMITTED, w.offer("VIN00000000000001", T0));
        // Bucket is empty; a re-offer still goes out and keeps the first admission time.
        assertEquals(Decision.REOFFER, w.offer("VIN00000000000001", T0 + 10));
        assertEquals(Decision.REOFFER, w.offer("VIN00000000000001", T0 + 20));
        assertEquals(Long.valueOf(T0), w.admittedAt("VIN00000000000001"));
        assertEquals(1, w.admitted().size());
        assertEquals(1, m.get(OtaMetrics.ADMITTED_PER_SECOND));
        assertEquals(0, m.get(OtaMetrics.REFUSED_RATE));
    }

    @Test
    public void s9HaltProcessedClosesTheWaveForEveryLaterOffer() {
        CountingMetrics m = new CountingMetrics();
        WaveAdmission w = openWave(1000.0, 1000, 1000, m);
        long decidedAt = T0 + 1_000;
        for (int i = 0; i < 10; i++) {
            assertEquals(Decision.ADMITTED, w.offer(String.format("VINA%013d", i), T0 + i));
        }
        w.halt(decidedAt, decidedAt + 50, decidedAt + 200);
        for (int i = 0; i < 50; i++) {
            Decision d = w.offer(String.format("VINB%013d", i), decidedAt + 201 + i);
            assertEquals(Decision.REFUSED_WAVE_CLOSED, d);
        }
        assertEquals(10, w.admitted().size());
        assertEquals(50, m.get(OtaMetrics.REFUSED_WAVE_CLOSED));
    }

    /**
     * The real race (S9 restated by D30): offers at {@code decidedAt + n} are admitted before {@code WaveHalted}
     * arrives. On arrival each of them is revoked (immediate HOLD); cars admitted at or before {@code decidedAt} are not
     * (they get HOLD at their next checkin), and later offers are refused.
     */
    @Test
    public void s9LateHaltRevokesCarsAdmittedAfterDecidedAtOnly() {
        CountingMetrics m = new CountingMetrics();
        WaveAdmission w = openWave(1000.0, 1000, 1000, m);
        long decidedAt = T0 + 1_000;
        java.util.List<String> before = new java.util.ArrayList<>();
        java.util.List<String> inLag = new java.util.ArrayList<>();
        for (int i = 0; i < 5; i++) {
            String vin = String.format("VINA%013d", i);
            assertEquals(Decision.ADMITTED, w.offer(vin, T0 + i));
            before.add(vin);
        }
        // Exactly at decidedAt is "not after decidedAt": no revocation.
        String atDecided = "VINA0000000000099";
        assertEquals(Decision.ADMITTED, w.offer(atDecided, decidedAt));
        before.add(atDecided);
        for (int n = 1; n <= 4; n++) {
            String vin = String.format("VINL%013d", n);
            assertEquals(Decision.ADMITTED, w.offer(vin, decidedAt + n * 100));
            inLag.add(vin);
        }
        long arrivedAt = decidedAt + 750;
        long holdIssuedAt = decidedAt + 40;

        java.util.List<WaveAdmission.Revocation> revocations = w.halt(decidedAt, holdIssuedAt, arrivedAt);
        java.util.List<String> revoked = new java.util.ArrayList<>();
        for (WaveAdmission.Revocation r : revocations) {
            revoked.add(r.vin);
            // D30: a revocation HOLD carries the halt's holdIssuedAtMs, never the processing (arrival) time.
            assertEquals(r.vin + " revocation HOLD issuedAtMs", holdIssuedAt, r.holdIssuedAtMs);
        }

        assertEquals("revocation HOLD exactly for cars admitted after decidedAt", inLag, revoked);
        for (String vin : before) {
            assertTrue(vin + " admitted at or before decidedAt must not be revoked", !revoked.contains(vin));
        }
        assertEquals(inLag.size(), m.get(OtaMetrics.HOLD_REVOKED));
        assertEquals(java.util.Collections.singletonList(arrivedAt - decidedAt),
                m.samples(OtaMetrics.HALT_PROPAGATION_MS));
        assertEquals(Decision.REFUSED_WAVE_CLOSED, w.offer("VINC0000000000001", arrivedAt + 1));
        // A revoked car is closed too: a re-offer must not go out again.
        assertEquals(Decision.REFUSED_WAVE_CLOSED, w.offer(inLag.get(0), arrivedAt + 2));
    }

    @Test
    public void s9HaltWithNoAdmissionInTheLagRevokesNothingAndStillRecordsPropagation() {
        CountingMetrics m = new CountingMetrics();
        WaveAdmission w = openWave(1000.0, 1000, 1000, m);
        long decidedAt = T0 + 1_000;
        assertEquals(Decision.ADMITTED, w.offer("VINA0000000000001", T0));
        assertTrue(w.halt(decidedAt, decidedAt + 10, decidedAt + 12_000).isEmpty());
        assertEquals(0, m.get(OtaMetrics.HOLD_REVOKED));
        assertEquals(java.util.Collections.singletonList(12_000L), m.samples(OtaMetrics.HALT_PROPAGATION_MS));
    }

    /** D30, cycle 2 review W3: a resume ({@code WaveOpened} newer than the halt) reopens admission. */
    @Test
    public void w3NewerWaveOpenedAfterAHaltReopensAdmission() {
        CountingMetrics m = new CountingMetrics();
        WaveAdmission w = openWave(1000.0, 1000, 1000, m);
        long decidedAt = T0 + 1_000;
        long holdIssuedAt = decidedAt + 50;
        assertEquals(Decision.ADMITTED, w.offer("VINA0000000000001", T0));
        w.halt(decidedAt, holdIssuedAt, decidedAt + 200);
        assertEquals(Decision.REFUSED_WAVE_CLOSED, w.offer("VINB0000000000001", decidedAt + 300));

        w.onWaveOpened(holdIssuedAt + 1, decidedAt + 10_000);

        assertEquals(Decision.ADMITTED, w.offer("VINB0000000000002", decidedAt + 10_001));
        assertEquals(Decision.REOFFER, w.offer("VINA0000000000001", decidedAt + 10_002));
    }

    /**
     * D30: "a car revoked by a late halt is re-offered after a resume like any other admitted car". The car admitted
     * after {@code decidedAt} is revoked, stays in the admitted set, and after the resume is a {@code REOFFER} (no
     * token, first admission time kept), not a new admission or a refusal.
     */
    @Test
    public void w3ACarRevokedByALateHaltIsReofferedAfterAResume() {
        CountingMetrics m = new CountingMetrics();
        WaveAdmission w = openWave(1000.0, 1000, 1000, m);
        long decidedAt = T0 + 1_000;
        long holdIssuedAt = decidedAt + 50;
        String late = "VINL0000000000001";
        assertEquals(Decision.ADMITTED, w.offer(late, decidedAt + 100));
        java.util.List<WaveAdmission.Revocation> revoked = w.halt(decidedAt, holdIssuedAt, decidedAt + 200);
        assertEquals(1, revoked.size());
        assertEquals(late, revoked.get(0).vin);

        w.onWaveOpened(holdIssuedAt + 1, decidedAt + 10_000);

        assertEquals(Decision.REOFFER, w.offer(late, decidedAt + 10_001));
        assertEquals(Long.valueOf(decidedAt + 100), w.admittedAt(late));
        assertEquals(1, m.get(OtaMetrics.ADMITTED_PER_SECOND));
    }

    /** An older (or equal) {@code WaveOpened}, e.g. the original open replayed from the compacted topic, keeps the halt. */
    @Test
    public void w3OlderOrEqualWaveOpenedDoesNotClearTheHalt() {
        CountingMetrics m = new CountingMetrics();
        WaveAdmission w = openWave(1000.0, 1000, 1000, m);
        long decidedAt = T0 + 1_000;
        long holdIssuedAt = decidedAt + 50;
        w.halt(decidedAt, holdIssuedAt, decidedAt + 200);

        w.onWaveOpened(holdIssuedAt - 1, decidedAt + 10_000);
        assertEquals(Decision.REFUSED_WAVE_CLOSED, w.offer("VINB0000000000001", decidedAt + 10_001));
        w.onWaveOpened(holdIssuedAt, decidedAt + 20_000);
        assertEquals(Decision.REFUSED_WAVE_CLOSED, w.offer("VINB0000000000002", decidedAt + 20_001));
        assertEquals(0, w.admitted().size());
    }

    @Test
    public void closedWaveRefusesWithRefusedWaveClosed() {
        CountingMetrics m = new CountingMetrics();
        WaveAdmission notOpened = new WaveAdmission("camp-1", 2, 10.0, 10, 10, m);
        assertEquals(Decision.REFUSED_WAVE_CLOSED, notOpened.offer("VIN00000000000001", T0));
        WaveAdmission full = openWave(10.0, 10, 1, m);
        assertEquals(Decision.ADMITTED, full.offer("VIN00000000000001", T0));
        assertEquals(Decision.REFUSED_WAVE_CLOSED, full.offer("VIN00000000000002", T0));
    }

    @Test
    public void everyDecisionCountsItsMetricName() {
        CountingMetrics m = new CountingMetrics();
        WaveAdmission w = openWave(1.0, 1, 2, m);
        w.offer("VIN00000000000001", T0); // admitted
        w.offer("VIN00000000000002", T0); // rate
        w.halt(T0 + 1, T0 + 1, T0 + 2);
        w.offer("VIN00000000000003", T0 + 5_000); // closed
        assertEquals(1, m.get("AdmittedPerSecond"));
        assertEquals(1, m.get("RefusedRate"));
        assertEquals(1, m.get("RefusedWaveClosed"));
        assertEquals("AdmittedPerSecond", Decision.ADMITTED.metric);
        assertEquals("RefusedRate", Decision.REFUSED_RATE.metric);
        assertEquals("RefusedWaveClosed", Decision.REFUSED_WAVE_CLOSED.metric);
    }
}
