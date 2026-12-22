// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;

import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;

import org.junit.Test;

import com.cms.telemetry.ota.OtaSyncProcessor.Campaign;
import com.cms.telemetry.ota.OtaSyncProcessor.CarState;
import com.cms.telemetry.ota.OtaSyncProcessor.Kind;
import com.cms.telemetry.ota.OtaSyncProcessor.Outcome;
import com.cms.telemetry.ota.OtaSyncProcessor.Signal;
import com.cms.telemetry.ota.OtaSyncProcessor.VinStage;
import com.cms.telemetry.ota.OtaWaveAdmissionTest.CountingMetrics;

/** OtaSyncProcessor's VIN-keyed stage (SDV OTA v1a "Flink apps" item 2, D8, cohort freeze). Red until T5.4. */
public class OtaSyncProcessorVinStageTest {

    private static final String VIN = "MRDN0000000000001";
    private static final String LATE_VIN = "MRDN0000000000099";
    private static final long NOW = 1_765_000_000_000L;

    private static Map<Integer, Signal> freshSignals(long carTimeMs) {
        Map<Integer, Signal> s = new HashMap<>();
        for (int id : OtaSyncProcessor.INSTALL_RULE_SIGNAL_IDS) {
            s.put(id, new Signal(1.0, carTimeMs));
        }
        return s;
    }

    private static CarState car(Map<String, String> installed, Set<String> terminal, Map<Integer, Signal> signals) {
        return new CarState(installed, terminal, signals, "Europe/Berlin");
    }

    private static CarState applicableCar() {
        return car(Collections.singletonMap("zcu-front", "1.0.0"), new HashSet<>(), freshSignals(NOW - 5_000));
    }

    private static Campaign campaign(boolean lateJoiners) {
        return new Campaign("camp-1", Collections.singletonMap("zcu-front", "1.0.0"),
                Collections.singletonMap(VIN, 1), lateJoiners, OtaSyncProcessor.DEFAULT_SIGNAL_FRESHNESS_MS, true);
    }

    private static Outcome only(List<Outcome> outcomes) {
        assertEquals("one outcome per RUNNING campaign: " + outcomes, 1, outcomes.size());
        return outcomes.get(0);
    }

    @Test
    public void applicableFreshCarIsACandidateInItsAssignedWave() {
        Outcome o = only(new VinStage(new CountingMetrics())
                .onCheckin(VIN, NOW - 1_000, NOW, applicableCar(), Collections.singletonList(campaign(false))));
        assertEquals(Kind.CANDIDATE, o.kind);
        assertEquals(1, o.wave);
    }

    @Test
    public void checkinOlderThan30SecondsIsIgnored() {
        VinStage stage = new VinStage(new CountingMetrics());
        List<Outcome> out = stage.onCheckin(VIN, NOW - OtaSyncProcessor.CHECKIN_FRESHNESS_MS - 1, NOW, applicableCar(),
                Collections.singletonList(campaign(false)));
        assertTrue("stale checkin produced " + out, out.isEmpty());
        assertEquals(1, stage.onCheckin(VIN, NOW - OtaSyncProcessor.CHECKIN_FRESHNESS_MS, NOW, applicableCar(),
                Collections.singletonList(campaign(false))).size());
    }

    @Test
    public void terminalStateSkipsTheCampaign() {
        CarState c = car(Collections.singletonMap("zcu-front", "1.0.0"), Collections.singleton("camp-1"),
                freshSignals(NOW - 5_000));
        Outcome o = only(new VinStage(new CountingMetrics())
                .onCheckin(VIN, NOW, NOW, c, Collections.singletonList(campaign(false))));
        assertEquals(Kind.SKIPPED_TERMINAL, o.kind);
    }

    @Test
    public void fromVersionMismatchIsRefusedNotApplicable() {
        CountingMetrics m = new CountingMetrics();
        CarState c = car(Collections.singletonMap("zcu-front", "0.9.0"), new HashSet<>(), freshSignals(NOW - 5_000));
        Outcome o = only(new VinStage(m).onCheckin(VIN, NOW, NOW, c, Collections.singletonList(campaign(false))));
        assertEquals(Kind.REFUSED_NOT_APPLICABLE, o.kind);
        assertEquals(1, m.get(OtaMetrics.REFUSED_NOT_APPLICABLE));
    }

    @Test
    public void missingTargetInInventoryIsRefusedNotApplicable() {
        CountingMetrics m = new CountingMetrics();
        CarState c = car(Collections.emptyMap(), new HashSet<>(), freshSignals(NOW - 5_000));
        Outcome o = only(new VinStage(m).onCheckin(VIN, NOW, NOW, c, Collections.singletonList(campaign(false))));
        assertEquals(Kind.REFUSED_NOT_APPLICABLE, o.kind);
    }

    @Test
    public void missingLksSignalIsRefusedRulesUnknown() {
        for (int id : OtaSyncProcessor.INSTALL_RULE_SIGNAL_IDS) {
            CountingMetrics m = new CountingMetrics();
            Map<Integer, Signal> s = freshSignals(NOW - 5_000);
            s.remove(id);
            CarState c = car(Collections.singletonMap("zcu-front", "1.0.0"), new HashSet<>(), s);
            Outcome o = only(new VinStage(m).onCheckin(VIN, NOW, NOW, c, Collections.singletonList(campaign(false))));
            assertEquals("signal " + id + " missing", Kind.REFUSED_RULES_UNKNOWN, o.kind);
            assertEquals(1, m.get(OtaMetrics.REFUSED_RULES_UNKNOWN));
        }
    }

    @Test
    public void lksSignalOlderThanTheFreshnessLimitIsRefusedRulesUnknown() {
        Map<Integer, Signal> s = freshSignals(NOW - 5_000);
        s.put(OtaSyncProcessor.INSTALL_RULE_SIGNAL_IDS.get(0),
                new Signal(1.0, NOW - OtaSyncProcessor.DEFAULT_SIGNAL_FRESHNESS_MS - 1));
        CarState c = car(Collections.singletonMap("zcu-front", "1.0.0"), new HashSet<>(), s);
        Outcome o = only(new VinStage(new CountingMetrics())
                .onCheckin(VIN, NOW, NOW, c, Collections.singletonList(campaign(false))));
        assertEquals(Kind.REFUSED_RULES_UNKNOWN, o.kind);
    }

    @Test
    public void missingTimeZoneWithAnInstallWindowIsRefusedRulesUnknown() {
        CarState c = new CarState(Collections.singletonMap("zcu-front", "1.0.0"), new HashSet<>(),
                freshSignals(NOW - 5_000), null);
        Outcome o = only(new VinStage(new CountingMetrics())
                .onCheckin(VIN, NOW, NOW, c, Collections.singletonList(campaign(false))));
        assertEquals(Kind.REFUSED_RULES_UNKNOWN, o.kind);
    }

    /** The halt's {@code holdIssuedAtMs} (cloud time of the HALTED write), deliberately not any checkin time. */
    private static final long HOLD_ISSUED = NOW - 3_000;

    private static Outcome holdOutcome(CountingMetrics m, CarState car) {
        VinStage stage = new VinStage(m);
        Campaign halted = stage.onWaveHalted(campaign(false), 1, HOLD_ISSUED);
        return only(stage.onCheckin(VIN, NOW, NOW, car, Collections.singletonList(halted)));
    }

    private static void assertHoldWithHaltIssuedAt(Outcome o) {
        assertEquals(Kind.HOLD, o.kind);
        assertEquals(1, o.wave);
        // D30: the HOLD carries the halt's holdIssuedAtMs, never the checkin (or processing) time.
        assertEquals(Long.valueOf(HOLD_ISSUED), o.holdIssuedAtMs);
    }

    @Test
    public void d27w1NeverAdmittedCarOfAHaltedWaveGetsHoldAtItsNextCheckin() {
        CountingMetrics m = new CountingMetrics();
        Outcome o = holdOutcome(m, applicableCar());
        assertHoldWithHaltIssuedAt(o);
        assertEquals(1, m.get(OtaMetrics.HOLD_AT_CHECKIN));
    }

    /**
     * The car's CANDIDATE outcome is offered to its wave's admission and admitted before {@code decidedAt}; the same
     * {@code WaveHalted} record then reaches both stages. Admission does not revoke it (admitted before
     * {@code decidedAt}), so its HOLD comes from the VIN stage at its next checkin.
     */
    @Test
    public void d27w1AdmittedCarOfAHaltedWaveGetsHoldAtItsNextCheckin() {
        CountingMetrics m = new CountingMetrics();
        VinStage stage = new VinStage(m);
        WaveAdmission wave = new WaveAdmission("camp-1", 1, 10.0, 10, 10, m);
        wave.open(NOW - 10_000);
        Outcome first = only(stage.onCheckin(VIN, NOW - 9_000, NOW - 9_000, applicableCar(),
                Collections.singletonList(campaign(false))));
        assertEquals(Kind.CANDIDATE, first.kind);
        assertEquals(1, first.wave);
        assertEquals(WaveAdmission.Decision.ADMITTED, wave.offer(first.vin, NOW - 9_000));

        long decidedAt = NOW - 5_000;
        assertTrue("admitted before decidedAt: no revocation",
                wave.halt(decidedAt, HOLD_ISSUED, NOW - 4_000).isEmpty());
        Campaign halted = stage.onWaveHalted(campaign(false), 1, HOLD_ISSUED);

        Outcome o = only(stage.onCheckin(VIN, NOW, NOW, applicableCar(), Collections.singletonList(halted)));
        assertHoldWithHaltIssuedAt(o);
        assertEquals(1, m.get(OtaMetrics.HOLD_AT_CHECKIN));
    }

    @Test
    public void holdTakesPrecedenceOverSkippedTerminalForAHaltedWave() {
        CarState terminal = car(Collections.singletonMap("zcu-front", "1.0.0"), Collections.singleton("camp-1"),
                freshSignals(NOW - 5_000));
        assertHoldWithHaltIssuedAt(holdOutcome(new CountingMetrics(), terminal));
    }

    @Test
    public void holdTakesPrecedenceOverRefusedNotApplicableForAHaltedWave() {
        CountingMetrics m = new CountingMetrics();
        CarState wrongVersion = car(Collections.singletonMap("zcu-front", "0.9.0"), new HashSet<>(),
                freshSignals(NOW - 5_000));
        assertHoldWithHaltIssuedAt(holdOutcome(m, wrongVersion));
        assertEquals(0, m.get(OtaMetrics.REFUSED_NOT_APPLICABLE));
        CarState missingTarget = car(Collections.emptyMap(), new HashSet<>(), freshSignals(NOW - 5_000));
        assertHoldWithHaltIssuedAt(holdOutcome(new CountingMetrics(), missingTarget));
    }

    /** D30, cycle 2 review W3: a resume ({@code WaveOpened} newer than the halt) clears the halt in the VIN stage. */
    @Test
    public void w3NewerWaveOpenedClearsTheHalt() {
        VinStage stage = new VinStage(new CountingMetrics());
        Campaign halted = stage.onWaveHalted(campaign(false), 1, HOLD_ISSUED);
        Campaign resumed = stage.onWaveOpened(halted, 1, HOLD_ISSUED + 1);
        Outcome o = only(stage.onCheckin(VIN, NOW, NOW, applicableCar(), Collections.singletonList(resumed)));
        assertEquals(Kind.CANDIDATE, o.kind);
        assertEquals(null, o.holdIssuedAtMs);
    }

    @Test
    public void w3OlderOrEqualWaveOpenedDoesNotClearTheHalt() {
        VinStage stage = new VinStage(new CountingMetrics());
        Campaign halted = stage.onWaveHalted(campaign(false), 1, HOLD_ISSUED);
        Campaign older = stage.onWaveOpened(halted, 1, HOLD_ISSUED - 1);
        assertHoldWithHaltIssuedAt(only(stage.onCheckin(VIN, NOW, NOW, applicableCar(),
                Collections.singletonList(older))));
        Campaign equal = stage.onWaveOpened(halted, 1, HOLD_ISSUED);
        assertHoldWithHaltIssuedAt(only(stage.onCheckin(VIN, NOW, NOW, applicableCar(),
                Collections.singletonList(equal))));
    }

    @Test
    public void olderWaveHaltedReplayedAfterANewerOneKeepsTheNewerHaltTime() {
        VinStage stage = new VinStage(new CountingMetrics());
        Campaign c = stage.onWaveHalted(campaign(false), 1, HOLD_ISSUED);
        c = stage.onWaveHalted(c, 1, HOLD_ISSUED - 500);
        assertEquals(Long.valueOf(HOLD_ISSUED), c.haltedWaves.get(1));
        assertHoldWithHaltIssuedAt(only(stage.onCheckin(VIN, NOW, NOW, applicableCar(),
                Collections.singletonList(c))));
    }

    @Test
    public void haltThenNewerOpenGivesTheSameResultInEitherArrivalOrder() {
        VinStage stage = new VinStage(new CountingMetrics());
        Campaign haltFirst = stage.onWaveOpened(stage.onWaveHalted(campaign(false), 1, HOLD_ISSUED), 1,
                HOLD_ISSUED + 1);
        Campaign openFirst = stage.onWaveHalted(stage.onWaveOpened(campaign(false), 1, HOLD_ISSUED + 1), 1,
                HOLD_ISSUED);
        for (Campaign c : new Campaign[] {haltFirst, openFirst}) {
            assertTrue(c.haltedWaves.isEmpty());
            assertEquals(Kind.CANDIDATE, only(stage.onCheckin(VIN, NOW, NOW, applicableCar(),
                    Collections.singletonList(c))).kind);
        }
        // A halt newer than the open still halts, whatever the order (D30: open clears only a strictly older halt).
        Campaign newerHalt = stage.onWaveHalted(stage.onWaveOpened(campaign(false), 1, HOLD_ISSUED), 1, HOLD_ISSUED);
        assertHoldWithHaltIssuedAt(only(stage.onCheckin(VIN, NOW, NOW, applicableCar(),
                Collections.singletonList(newerHalt))));
    }

    @Test
    public void waveOpenedForAnotherWaveDoesNotClearTheHalt() {
        VinStage stage = new VinStage(new CountingMetrics());
        Campaign halted = stage.onWaveHalted(campaign(false), 1, HOLD_ISSUED);
        Campaign other = stage.onWaveOpened(halted, 2, HOLD_ISSUED + 1);
        assertHoldWithHaltIssuedAt(only(stage.onCheckin(VIN, NOW, NOW, applicableCar(),
                Collections.singletonList(other))));
    }

    @Test
    public void haltOfAnotherWaveDoesNotHoldThisCar() {
        VinStage stage = new VinStage(new CountingMetrics());
        Campaign otherHalted = stage.onWaveHalted(campaign(false), 2, HOLD_ISSUED);
        Outcome o = only(stage.onCheckin(VIN, NOW, NOW, applicableCar(), Collections.singletonList(otherHalted)));
        assertEquals(Kind.CANDIDATE, o.kind);
    }

    @Test
    public void cohortIsFrozenWithoutIncludeLateJoiners() {
        VinStage stage = new VinStage(new CountingMetrics());
        Campaign frozen = campaign(false);
        Map<String, Integer> reloaded = new HashMap<>(frozen.assignment);
        reloaded.put(LATE_VIN, 1);
        Campaign after = stage.onCohortUpdated(frozen, reloaded);
        Outcome o = only(stage.onCheckin(LATE_VIN, NOW, NOW, applicableCar(), Collections.singletonList(after)));
        assertEquals(Kind.NOT_IN_COHORT, o.kind);
    }

    @Test
    public void lateJoinerIsACandidateAfterCohortUpdatedWhenTheCampaignIncludesLateJoiners() {
        VinStage stage = new VinStage(new CountingMetrics());
        Campaign open = campaign(true);
        assertEquals(Kind.NOT_IN_COHORT, only(stage.onCheckin(LATE_VIN, NOW, NOW, applicableCar(),
                Collections.singletonList(open))).kind);
        Map<String, Integer> reloaded = new HashMap<>(open.assignment);
        reloaded.put(LATE_VIN, 1);
        Campaign after = stage.onCohortUpdated(open, reloaded);
        Outcome o = only(stage.onCheckin(LATE_VIN, NOW, NOW, applicableCar(), Collections.singletonList(after)));
        assertEquals(Kind.CANDIDATE, o.kind);
        assertEquals(1, o.wave);
    }
}
