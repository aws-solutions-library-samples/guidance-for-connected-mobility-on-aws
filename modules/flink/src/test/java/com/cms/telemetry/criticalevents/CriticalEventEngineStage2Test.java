// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.streaming.api.operators.KeyedProcessOperator;
import org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness;
import org.junit.After;
import org.junit.Test;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

import static org.junit.Assert.*;

/**
 * Stage 2a engine wiring (arch doc § "Stage 2"): {@code hold} rules, the powertrain gate, {@code alert_group},
 * {@code trigger} and {@code outside_known_places}. Thresholds, labels, reasons and group keys are literals here.
 *
 * <p>Fixture row: four labelled latest-value terms {@code signal(<tire>) < 20} (FL, FR, RL, RR), {@code hold_ms}
 * 5000, inputs {@code max_interval_ms} 30000, {@code alert_group} {@code tire:{label}}. Readings every 10 s of car
 * time at 30 PSI make the form runnable on the third reading; FL then drops to 15 PSI.
 */
public class CriticalEventEngineStage2Test {

    private static final ObjectMapper MAPPER = new ObjectMapper();
    private static final String EVT = "critical_event.stage2_hold_fixture";
    private static final String V = "V-S2";
    private static final long T0 = 1_700_000_000_000L;
    /** Processing time lag behind car time: well inside the 60 s freshness cutoff. */
    private static final long LAG = 500L;

    private static final double HOME_LAT = 47.6000, HOME_LON = -122.3000;
    /** About 11 km north of home. */
    private static final double AWAY_LAT = 47.7000, AWAY_LON = -122.3000;

    private static int seq = 0;
    private final List<KeyedOneInputStreamOperatorTestHarness<String, String, String>> open = new ArrayList<>();

    @After
    public void closeAll() throws Exception {
        for (KeyedOneInputStreamOperatorTestHarness<String, String, String> h : open) h.close();
    }

    // ── fixture ───────────────────────────────────────────────────────────────

    private static ObjectNode holdRow() {
        try {
            StringBuilder anyOf = new StringBuilder();
            String[][] tires = {{"FL", "196"}, {"FR", "199"}, {"RL", "202"}, {"RR", "205"}};
            StringBuilder inputs = new StringBuilder();
            for (int i = 0; i < tires.length; i++) {
                if (i > 0) { anyOf.append(','); inputs.append(','); }
                anyOf.append("{\"label\":\"").append(tires[i][0]).append("\",\"condition\":\"signal(")
                        .append(tires[i][1]).append(") < 20\"}");
                inputs.append("{\"signal_id\":").append(tires[i][1]).append(",\"unit\":\"PSI\",")
                        .append("\"max_interval_ms\":30000,\"valid_min\":1,\"valid_max\":80}");
            }
            String json = "{\"event_id\":\"" + EVT + "\",\"kind\":\"event\",\"rule_version\":1,"
                    + "\"alert_code\":\"EVT_TIRE_FAST_LEAK\",\"severity_hint\":\"P0\",\"rule_type\":\"hold\","
                    + "\"hold_ms\":5000,\"enabled\":true,\"alert_group\":\"tire:{label}\","
                    + "\"any_of\":[" + anyOf + "],"
                    + "\"clear\":{\"condition\":\"signal(196) >= 28 AND signal(199) >= 28 AND signal(202) >= 28"
                    + " AND signal(205) >= 28\",\"hold_ms\":120000,\"max_open_ms\":86400000},"
                    + "\"inputs\":[" + inputs + "]}";
            return (ObjectNode) MAPPER.readTree(json);
        } catch (Exception e) {
            throw new IllegalStateException(e);
        }
    }

    private static List<EventRule> rules(JsonNode row) {
        return EngineHarness.rules(List.of(row));
    }

    private static final class Run {
        final String id;
        final InMemoryEpisodeStore store;
        final CriticalEventEngine engine;
        final KeyedOneInputStreamOperatorTestHarness<String, String, String> h;

        Run(String id, InMemoryEpisodeStore store, CriticalEventEngine engine,
            KeyedOneInputStreamOperatorTestHarness<String, String, String> h) {
            this.id = id;
            this.store = store;
            this.engine = engine;
            this.h = h;
        }

        void feed(Records r, long processingTimeMs) throws Exception {
            h.setStateTtlProcessingTime(processingTimeMs);
            h.setProcessingTime(processingTimeMs);
            h.processElement(r.json(), processingTimeMs);
        }

        /** FL pressure {@code fl}, the other three at 30 PSI, car time {@code T0 + offsetMs}. */
        void tires(long offsetMs, double fl) throws Exception {
            feed(EngineHarness.tires(V, T0 + offsetMs, fl, 30, 30, 30), T0 + offsetMs + LAG);
        }

        void tiresAt(long offsetMs, double fl, double lat, double lon) throws Exception {
            feed(EngineHarness.tires(V, T0 + offsetMs, fl, 30, 30, 30).put("lat", lat).put("lng", lon),
                    T0 + offsetMs + LAG);
        }

        List<InMemoryEpisodeStore.Stored> episodes() {
            return store.episodes(V, EVT);
        }
    }

    private Run startStage2(List<EventRule> rules, Map<String, String> powertrains, KnownPlaceLookup places)
            throws Exception {
        String id = "stage2-" + (seq++);
        InMemoryEpisodeStore store = InMemoryEpisodeStore.register(id);
        final HashMap<String, String> pt = new HashMap<>(powertrains);
        CriticalEventEngine engine = new CriticalEventEngine(FixedRuleSource.of(id, TestCatalog.catalog(), rules),
                InMemoryEpisodeStore.factory(id), (PowertrainLookup.Source) pt::get, places);
        return open(id, store, engine);
    }

    private Run startStage1(List<EventRule> rules, Map<String, String> fuelTypes) throws Exception {
        String id = "stage2-" + (seq++);
        InMemoryEpisodeStore store = InMemoryEpisodeStore.register(id);
        final HashMap<String, String> fuel = new HashMap<>(fuelTypes);
        CriticalEventEngine engine = new CriticalEventEngine(FixedRuleSource.of(id, TestCatalog.catalog(), rules),
                InMemoryEpisodeStore.factory(id), (CriticalEventEngine.FuelTypeLookup) fuel::get);
        return open(id, store, engine);
    }

    private Run open(String id, InMemoryEpisodeStore store, CriticalEventEngine engine) throws Exception {
        KeyedOneInputStreamOperatorTestHarness<String, String, String> h =
                new KeyedOneInputStreamOperatorTestHarness<>(new KeyedProcessOperator<>(engine),
                        CriticalEventEngine.VEHICLE_ID, Types.STRING);
        h.open();
        open.add(h);
        return new Run(id, store, engine, h);
    }

    /** Three 30 PSI readings at 0, 10, 20 s: the form becomes runnable, all terms FALSE. */
    private static void warmUp(Run r) throws Exception {
        r.tires(0, 30);
        r.tires(10_000, 30);
        r.tires(20_000, 30);
    }

    private static KnownPlaceLookup homeAt(double lat, double lon) {
        return new KnownPlaceLookup("vehicles", "geofences", "fleet-locations", "us-west-2",
                vehicleId -> null,
                fleetId -> List.of(),
                vehicleId -> List.of(KnownPlaceLookup.Place.circle("home", lat, lon, 200.0)));
    }

    private static List<EpisodeStore.CoverageItem> coverageFor(Run r) {
        List<EpisodeStore.CoverageItem> out = new ArrayList<>();
        for (EpisodeStore.CoverageItem c : r.store.coverageWrites()) if (EVT.equals(c.eventId)) out.add(c);
        return out;
    }

    private static void assertNotApplicable(Run r, String reason) {
        List<EpisodeStore.CoverageItem> cov = coverageFor(r);
        assertFalse("no coverage item written for the gated rule", cov.isEmpty());
        EpisodeStore.CoverageItem last = cov.get(cov.size() - 1);
        assertFalse(last.forms.isEmpty());
        for (EpisodeStore.CoverageItem.FormCoverage fc : last.forms.values()) {
            assertEquals(EpisodeStore.CoverageItem.FormState.NOT_APPLICABLE, fc.state);
            assertEquals(reason, fc.reason);
        }
    }

    // ── hold ──────────────────────────────────────────────────────────────────

    @Test
    public void hold_opensAfterHoldMsWithTwoTrueReadings_notBefore() throws Exception {
        Run r = startStage2(rules(holdRow()), Map.of(), null);
        warmUp(r);
        r.tires(30_000, 15);           // first TRUE: hold starts
        assertTrue("opened on the first TRUE reading", r.episodes().isEmpty());
        r.tires(34_000, 15);           // 4 s held < 5 s
        assertTrue("opened before hold_ms", r.episodes().isEmpty());
        r.tires(35_000, 15);           // 5 s held, 3 TRUE readings
        assertEquals(1, r.episodes().size());
        Episode ep = r.episodes().get(0).opened;
        assertEquals("FL", ep.matchedLabel);
        assertEquals(T0 + 35_000, ep.openedAtCarMs);
    }

    @Test
    public void hold_falseReadingResets() throws Exception {
        Run r = startStage2(rules(holdRow()), Map.of(), null);
        warmUp(r);
        r.tires(30_000, 15);           // TRUE
        r.tires(33_000, 30);           // FALSE: reset
        r.tires(36_000, 15);           // TRUE: restart (6 s after the first TRUE; must not complete)
        assertTrue("FALSE did not reset the hold", r.episodes().isEmpty());
        r.tires(40_000, 15);           // 4 s since restart
        assertTrue(r.episodes().isEmpty());
        r.tires(41_000, 15);           // 5 s since restart
        assertEquals(1, r.episodes().size());
        assertEquals(T0 + 41_000, r.episodes().get(0).opened.openedAtCarMs);
    }

    @Test
    public void hold_gapAboveMaxIntervalResets() throws Exception {
        Run r = startStage2(rules(holdRow()), Map.of(), null);
        warmUp(r);
        r.tires(30_000, 15);           // TRUE
        r.tires(65_000, 15);           // 35 s gap > 30 s max_interval_ms: restart here
        assertTrue("gap did not reset the hold", r.episodes().isEmpty());
        r.tires(70_000, 15);           // 5 s since restart
        assertEquals(1, r.episodes().size());
        assertEquals(T0 + 70_000, r.episodes().get(0).opened.openedAtCarMs);
    }

    // ── hold evidence (issue 2026-12-13-ce-hold-rule-empty-evidence) ──────────

    private static final String EVT_OIL = "critical_event.oil_pressure_hold_fixture";
    private static final int OIL = 55, RPM = 56;

    private static SignalCatalog oilCatalog() {
        List<SignalCatalog.Entry> e = new ArrayList<>(TestCatalog.entries());
        e.add(new SignalCatalog.Entry(OIL, "oil_pressure", List.of("oilPress"), "PSI", null,
                "Vehicle.Powertrain.CombustionEngine.EngineOilPressure"));
        e.add(new SignalCatalog.Entry(RPM, "engine_rpm", List.of("rpm"), "rpm", null,
                "Vehicle.Powertrain.CombustionEngine.Speed"));
        return SignalCatalog.of(e);
    }

    private static List<EventRule> oilRules(SignalCatalog cat) throws Exception {
        String json = "{\"event_id\":\"" + EVT_OIL + "\",\"kind\":\"event\",\"rule_version\":1,"
                + "\"alert_code\":\"EVT_OIL_PRESSURE_LOST\",\"severity_hint\":\"P0\",\"rule_type\":\"hold\","
                + "\"hold_ms\":5000,\"enabled\":true,"
                + "\"any_of\":[{\"condition\":\"signal(55) < 7.25 AND signal(56) > 500\"}],"
                + "\"clear\":{\"condition\":\"signal(55) >= 20\",\"hold_ms\":60000,\"max_open_ms\":86400000},"
                + "\"inputs\":[{\"signal_id\":55,\"unit\":\"PSI\",\"max_interval_ms\":30000,"
                + "\"valid_min\":0,\"valid_max\":150},"
                + "{\"signal_id\":56,\"unit\":\"rpm\",\"max_interval_ms\":30000,"
                + "\"valid_min\":0,\"valid_max\":10000}]}";
        return EngineHarness.rules(List.of(MAPPER.readTree(json)), cat);
    }

    private Run startOil() throws Exception {
        String id = "stage2-" + (seq++);
        SignalCatalog cat = oilCatalog();
        InMemoryEpisodeStore store = InMemoryEpisodeStore.register(id);
        CriticalEventEngine engine = new CriticalEventEngine(FixedRuleSource.of(id, cat, oilRules(cat)),
                InMemoryEpisodeStore.factory(id), (PowertrainLookup.Source) v -> null, null);
        return open(id, store, engine);
    }

    private static void oil(Run r, long offsetMs, double psi, double rpm) throws Exception {
        r.feed(Records.sim(V, T0 + offsetMs).put("oil_pressure", psi).put("engine_rpm", rpm), T0 + offsetMs + LAG);
    }

    /**
     * A hold episode carries one evidence entry per signal the term reads, at the completing reading, window
     * "hold", windowStartMs = the hold's first TRUE car time. Mutant: hold evidence branch dropped → evidence empty →
     * fails (recorded in the issue summary).
     */
    @Test
    public void hold_episodeEvidence_onePerTermSignal_atCompletingReading() throws Exception {
        Run r = startOil();
        oil(r, 0, 40, 800);
        oil(r, 10_000, 40, 800);
        oil(r, 20_000, 40, 800);
        oil(r, 30_000, 5, 820);        // hold starts
        oil(r, 33_000, 4, 810);
        assertTrue("opened before hold_ms", r.store.episodes(V, EVT_OIL).isEmpty());
        oil(r, 35_000, 3, 790);        // 5 s held: completes
        assertEquals(1, r.store.episodes(V, EVT_OIL).size());
        Episode ep = r.store.episodes(V, EVT_OIL).get(0).opened;
        assertEquals(T0 + 35_000, ep.openedAtCarMs);
        assertEquals(2, ep.evidence.size());
        assertEquals(2, ep.evidenceCount);
        assertFalse(ep.evidenceTruncated);
        assertTrue(ep.windows.isEmpty());

        Episode.EvidenceReading a = ep.evidence.get(0);
        assertEquals(55, a.signalId);
        assertEquals("oil_pressure", a.field);
        assertEquals(3.0, a.value, 0.0);
        assertEquals(T0 + 35_000, a.carTimeMs);
        assertEquals("hold", a.window);
        assertEquals(T0 + 30_000, a.windowStartMs);

        Episode.EvidenceReading b = ep.evidence.get(1);
        assertEquals(56, b.signalId);
        assertEquals("engine_rpm", b.field);
        assertEquals(790.0, b.value, 0.0);
        assertEquals(T0 + 35_000, b.carTimeMs);
        assertEquals("hold", b.window);
        assertEquals(T0 + 30_000, b.windowStartMs);
    }

    // ── point-only condition evidence (issue 2026-12-14-ce-point-condition-empty-evidence) ──────────

    private static final String EVT_POINT = "critical_event.point_condition_fixture";

    private static List<EventRule> pointRules(SignalCatalog cat, String condition) throws Exception {
        String json = "{\"event_id\":\"" + EVT_POINT + "\",\"kind\":\"event\",\"rule_version\":1,"
                + "\"alert_code\":\"EVT_RUNNING_DRY\",\"severity_hint\":\"NOTICE\",\"rule_type\":\"condition\","
                + "\"enabled\":true,"
                + "\"condition\":\"" + condition + "\","
                + "\"clear\":{\"condition\":\"signal(55) >= 20\",\"hold_ms\":60000,\"max_open_ms\":86400000},"
                + "\"inputs\":[{\"signal_id\":55,\"unit\":\"PSI\",\"max_interval_ms\":30000,"
                + "\"valid_min\":0,\"valid_max\":150},"
                + "{\"signal_id\":56,\"unit\":\"rpm\",\"max_interval_ms\":30000,"
                + "\"valid_min\":0,\"valid_max\":10000}]}";
        return EngineHarness.rules(List.of(MAPPER.readTree(json)), cat);
    }

    private Run startPoint(String condition) throws Exception {
        String id = "stage2-" + (seq++);
        SignalCatalog cat = oilCatalog();
        InMemoryEpisodeStore store = InMemoryEpisodeStore.register(id);
        CriticalEventEngine engine = new CriticalEventEngine(FixedRuleSource.of(id, cat, pointRules(cat, condition)),
                InMemoryEpisodeStore.factory(id), (PowertrainLookup.Source) v -> null, null);
        return open(id, store, engine);
    }

    /**
     * A condition rule made only of latest-value comparisons gets one evidence entry per term signal at the
     * completing reading, window "point", windowStartMs = the completing car time. Mutant: point branch dropped →
     * evidence empty → fails.
     */
    @Test
    public void pointCondition_episodeEvidence_onePerTermSignal_atCompletingReading() throws Exception {
        Run r = startPoint("signal(55) < 7.25 AND signal(56) > 500");
        oil(r, 0, 40, 800);
        oil(r, 10_000, 40, 800);
        oil(r, 20_000, 3, 790);        // TRUE: opens here
        assertEquals(1, r.store.episodes(V, EVT_POINT).size());
        Episode ep = r.store.episodes(V, EVT_POINT).get(0).opened;
        assertEquals(T0 + 20_000, ep.openedAtCarMs);
        assertEquals(2, ep.evidence.size());
        assertEquals(2, ep.evidenceCount);
        assertFalse(ep.evidenceTruncated);
        assertTrue(ep.windows.isEmpty());
        Episode.EvidenceReading a = ep.evidence.get(0);
        assertEquals(55, a.signalId);
        assertEquals("oil_pressure", a.field);
        assertEquals(3.0, a.value, 0.0);
        assertEquals(T0 + 20_000, a.carTimeMs);
        assertEquals("point", a.window);
        assertEquals(T0 + 20_000, a.windowStartMs);
        Episode.EvidenceReading b = ep.evidence.get(1);
        assertEquals(56, b.signalId);
        assertEquals("engine_rpm", b.field);
        assertEquals(790.0, b.value, 0.0);
        assertEquals(T0 + 20_000, b.carTimeMs);
        assertEquals("point", b.window);
        assertEquals(T0 + 20_000, b.windowStartMs);
    }

    /** A point term mixed with a window keeps window-only evidence (charging_system_failed's shape): no "point". */
    @Test
    public void pointAndWindowCondition_evidenceStaysWindowOnly() throws Exception {
        Run r = startPoint("signal(56) > 500 AND last_window_avg(signal(55), 10000) < 7.25");
        for (int i = 0; i <= 8; i++) oil(r, i * 5_000L, i < 4 ? 40 : 3, 800);
        assertEquals(1, r.store.episodes(V, EVT_POINT).size());
        Episode ep = r.store.episodes(V, EVT_POINT).get(0).opened;
        assertFalse(ep.evidence.isEmpty());
        for (Episode.EvidenceReading e : ep.evidence) {
            assertNotEquals("point", e.window);
            assertEquals(55, e.signalId);
        }
    }

    /** A term signal missing from the completing record comes from the rule state's latest value and car time. */
    @Test
    public void hold_episodeEvidence_signalNotInRecord_usesLatest() throws Exception {
        Run r = startOil();
        oil(r, 0, 40, 800);
        oil(r, 10_000, 40, 800);
        oil(r, 20_000, 40, 800);
        oil(r, 30_000, 5, 820);
        oil(r, 33_000, 4, 810);
        // Oil only: RPM's latest stays 810 at 33 s
        r.feed(Records.sim(V, T0 + 35_000).put("oil_pressure", 3), T0 + 35_000 + LAG);
        assertEquals(1, r.store.episodes(V, EVT_OIL).size());
        Episode ep = r.store.episodes(V, EVT_OIL).get(0).opened;
        assertEquals(2, ep.evidence.size());
        Episode.EvidenceReading b = ep.evidence.get(1);
        assertEquals(56, b.signalId);
        assertEquals(810.0, b.value, 0.0);
        assertEquals(T0 + 33_000, b.carTimeMs);
        assertEquals("engine_rpm", b.field);
        assertEquals("hold", b.window);
        assertEquals(T0 + 30_000, b.windowStartMs);
    }

    /** The tire hold fixture: one term signal per label, so one entry for the FL term. */
    @Test
    public void hold_tireEpisodeEvidence_matchedTermSignalOnly() throws Exception {
        Run r = startStage2(rules(holdRow()), Map.of(), null);
        warmUp(r);
        r.tires(30_000, 15);
        r.tires(35_000, 15);
        Episode ep = r.episodes().get(0).opened;
        assertEquals(1, ep.evidence.size());
        assertEquals(196, ep.evidence.get(0).signalId);
        assertEquals("tire_pressure_fl", ep.evidence.get(0).field);
        assertEquals(T0 + 30_000, ep.evidence.get(0).windowStartMs);
        assertEquals(1, ep.evidenceCount);
    }

    // ── hold evidence, review g6 cycle 5 (W2, S1, S2) ─────────────────────────

    private static final String EVT_MIX = "critical_event.oil_pressure_hold_window_fixture";

    /** Hold rule whose term reads oil (latest value) and a 60 s RPM window average. */
    private Run startMixed() throws Exception {
        String json = "{\"event_id\":\"" + EVT_MIX + "\",\"kind\":\"event\",\"rule_version\":1,"
                + "\"alert_code\":\"EVT_OIL_PRESSURE_LOST\",\"severity_hint\":\"P0\",\"rule_type\":\"hold\","
                + "\"hold_ms\":5000,\"enabled\":true,"
                + "\"any_of\":[{\"condition\":\"signal(55) < 7.25 AND last_window_avg(signal(56), 60000) > 500\"}],"
                + "\"clear\":{\"condition\":\"signal(55) >= 20\",\"hold_ms\":60000,\"max_open_ms\":86400000},"
                + "\"inputs\":[{\"signal_id\":55,\"unit\":\"PSI\",\"max_interval_ms\":30000,"
                + "\"valid_min\":0,\"valid_max\":150},"
                + "{\"signal_id\":56,\"unit\":\"rpm\",\"max_interval_ms\":30000,"
                + "\"valid_min\":0,\"valid_max\":10000}]}";
        String id = "stage2-" + (seq++);
        SignalCatalog cat = oilCatalog();
        InMemoryEpisodeStore store = InMemoryEpisodeStore.register(id);
        CriticalEventEngine engine = new CriticalEventEngine(
                FixedRuleSource.of(id, cat, EngineHarness.rules(List.of(MAPPER.readTree(json)), cat)),
                InMemoryEpisodeStore.factory(id), (PowertrainLookup.Source) v -> null, null);
        return open(id, store, engine);
    }

    /**
     * W2: a mixed hold+window term with 120 window readings. The 100-reading budget covers the hold entries: 98
     * window entries + 2 hold entries, {@code evidenceCount} = 120 window readings + 2 hold entries, truncated.
     * S2: RPM is listed both in the window entries ("last"/"prev") and as a hold entry, and {@code evidenceCount}
     * counts both. The hold entry is the completing reading, which sits in the collecting window, so it is not one of
     * the last/prev readings. Mutant: budget ignores hold entries (= EVIDENCE_MAX_READINGS) → 102 entries → fails.
     */
    @Test
    public void hold_mixedWindowTerm_evidenceBudgetIncludesHoldEntries() throws Exception {
        Run r = startMixed();
        long a = Math.floorDiv(T0, 60_000L) * 60_000L + 60_000L;   // window-aligned base
        // 1 s readings: [a, a+60 s) and [a+60 s, a+120 s) fill prev and last with 60 RPM readings each
        for (int i = 0; i <= 185; i++) {
            long ct = a + i * 1_000L;
            double psi = i >= 180 ? 5 : 40;                        // hold starts at a+180 s
            r.feed(Records.sim(V, ct).put("oil_pressure", psi).put("engine_rpm", 800 + i), ct + LAG);
        }
        List<InMemoryEpisodeStore.Stored> eps = r.store.episodes(V, EVT_MIX);
        assertEquals(1, eps.size());
        Episode ep = eps.get(0).opened;
        assertEquals(a + 185_000, ep.openedAtCarMs);

        int windowReadings = 120;   // last [a+120 s, a+180 s) and prev [a+60 s, a+120 s), 60 each
        int holdEntries = 2;        // oil 55 and RPM 56
        assertEquals(Episode.EVIDENCE_MAX_READINGS, ep.evidence.size());
        assertTrue(ep.evidenceTruncated);
        assertEquals(windowReadings + holdEntries, ep.evidenceCount);

        List<Episode.EvidenceReading> hold = new ArrayList<>();
        int windowEntries = 0;
        for (Episode.EvidenceReading e : ep.evidence) {
            if ("hold".equals(e.window)) hold.add(e);
            else {
                assertTrue("window " + e.window, "last".equals(e.window) || "prev".equals(e.window));
                assertEquals(56, e.signalId);
                windowEntries++;
            }
        }
        assertEquals(98, windowEntries);
        assertEquals(2, hold.size());
        assertEquals(55, hold.get(0).signalId);
        assertEquals(5.0, hold.get(0).value, 0.0);
        assertEquals(a + 185_000, hold.get(0).carTimeMs);
        assertEquals(a + 180_000, hold.get(0).windowStartMs);
        assertEquals(56, hold.get(1).signalId);
        assertEquals(985.0, hold.get(1).value, 0.0);
        assertEquals(a + 185_000, hold.get(1).carTimeMs);
        assertEquals(a + 180_000, hold.get(1).windowStartMs);
        // S2: the RPM hold entry's reading is not among the window entries (it is in the collecting window)
        for (Episode.EvidenceReading e : ep.evidence) {
            if (!"hold".equals(e.window)) assertTrue(e.carTimeMs < a + 180_000);
        }
        assertNoHoldReadingInWindows(ep);
    }

    /** Review g6 cycle 6 S1: no (signalId, carTimeMs) pair is both a "hold" entry and a "last"/"prev" entry. */
    private static void assertNoHoldReadingInWindows(Episode ep) {
        java.util.Set<String> windowed = new java.util.HashSet<>();
        for (Episode.EvidenceReading e : ep.evidence) {
            if ("last".equals(e.window) || "prev".equals(e.window)) windowed.add(e.signalId + "@" + e.carTimeMs);
        }
        for (Episode.EvidenceReading e : ep.evidence) {
            if ("hold".equals(e.window)) {
                assertFalse("hold entry repeats a window reading: " + e.signalId + "@" + e.carTimeMs,
                        windowed.contains(e.signalId + "@" + e.carTimeMs));
            }
        }
    }

    /**
     * Review g6 cycle 6 W1, probe 1 (S1's direct assertion): the mixed hold+window term's completing FW record
     * carries oil 5 at a+185 s and a late RPM sample (950 at a+150 s, already applied and now in "last"). The RPM
     * hold entry is the state's latest (984 at a+184 s), not the late sample, so no reading appears as both a hold
     * and a window entry. Mutant: late-reading guard removed → RPM 950 at a+150 s listed twice → fails.
     */
    @Test
    public void hold_mixedWindowTerm_lateSampleInCompletingRecord_notRepeatedAsHoldEntry() throws Exception {
        Run r = startMixed();
        long a = Math.floorDiv(T0, 60_000L) * 60_000L + 60_000L;
        for (int i = 0; i <= 184; i++) {
            long ct = a + i * 1_000L;
            double psi = i >= 180 ? 5 : 40;
            r.feed(Records.sim(V, ct).put("oil_pressure", psi).put("engine_rpm", 800 + i), ct + LAG);
        }
        r.feed(Records.fw(V, a + 185_010).put("oil_pressure", 5, a + 185_000).put("engine_rpm", 950, a + 150_000),
                a + 185_000 + LAG);
        List<InMemoryEpisodeStore.Stored> eps = r.store.episodes(V, EVT_MIX);
        assertEquals(1, eps.size());
        Episode ep = eps.get(0).opened;
        assertEquals(a + 185_000, ep.openedAtCarMs);
        assertNoHoldReadingInWindows(ep);
        Episode.EvidenceReading rpm = null;
        for (Episode.EvidenceReading e : ep.evidence) if ("hold".equals(e.window) && e.signalId == RPM) rpm = e;
        assertNotNull(rpm);
        assertEquals(984.0, rpm.value, 0.0);
        assertEquals(a + 184_000, rpm.carTimeMs);
    }

    /**
     * Review g6 cycle 6 W1, probe 2: the completing FW record carries RPM 790 at 35 s and a late oil sample (6 PSI at
     * 31 s, older than the state's 4 PSI at 33 s). The term evaluated 4 PSI, so the oil entry is 4.0 at 33 s.
     * Mutant: late-reading guard removed → oil entry 6.0 at 31 s → fails (recorded in the issue summary).
     */
    @Test
    public void hold_episodeEvidence_lateSampleInRecord_usesLatest() throws Exception {
        Run r = startOil();
        oil(r, 0, 40, 800);
        oil(r, 10_000, 40, 800);
        oil(r, 20_000, 40, 800);
        oil(r, 30_000, 5, 820);
        oil(r, 33_000, 4, 810);
        r.feed(Records.fw(V, T0 + 35_010).put("engine_rpm", 790, T0 + 35_000).put("oil_pressure", 6, T0 + 31_000),
                T0 + 35_000 + LAG);
        assertEquals(1, r.store.episodes(V, EVT_OIL).size());
        Episode ep = r.store.episodes(V, EVT_OIL).get(0).opened;
        assertEquals(T0 + 35_000, ep.openedAtCarMs);
        assertEquals(2, ep.evidence.size());
        Episode.EvidenceReading a = ep.evidence.get(0);
        assertEquals(OIL, a.signalId);
        assertEquals(4.0, a.value, 0.0);
        assertEquals(T0 + 33_000, a.carTimeMs);
        assertEquals("oil_pressure", a.field);
        assertEquals("hold", a.window);
        assertEquals(T0 + 30_000, a.windowStartMs);
        Episode.EvidenceReading b = ep.evidence.get(1);
        assertEquals(RPM, b.signalId);
        assertEquals(790.0, b.value, 0.0);
        assertEquals(T0 + 35_000, b.carTimeMs);
    }

    @SuppressWarnings("unchecked")
    private static List<Episode.EvidenceReading> callHoldEvidence(EventRule.Form form, long holdStart,
                                                                  List<RecordReader.Reading> readings,
                                                                  SignalCatalog cat) throws Exception {
        java.lang.reflect.Method m = CriticalEventEngine.class.getDeclaredMethod("holdEvidence",
                EventRule.Form.class, EventRule.Term.class, long.class, CarSignals.class, List.class,
                SignalCatalog.class, String.class);
        m.setAccessible(true);
        return (List<Episode.EvidenceReading>) m.invoke(null, form, form.terms.get(0), holdStart, null, readings,
                cat, "hold");
    }

    /**
     * S1: a record carrying two readings of one term signal gives the newer one, in either order. The engine's
     * {@link RecordReader} yields one reading per signal today, so this calls {@code holdEvidence} directly.
     * Mutant: {@code r.carTimeMs > best.carTimeMs} → {@code <} → fails.
     */
    @Test
    public void holdEvidence_twoReadingsOfOneSignal_newerChosen() throws Exception {
        SignalCatalog cat = oilCatalog();
        EventRule.Form form = oilRules(cat).get(0).forms.get(0);
        RecordReader.Reading older = new RecordReader.Reading(OIL, "oilPress", 4.0, T0 + 34_000);
        RecordReader.Reading newer = new RecordReader.Reading(OIL, "oil_pressure", 3.0, T0 + 35_000);
        RecordReader.Reading rpm = new RecordReader.Reading(RPM, "engine_rpm", 790, T0 + 35_000);
        for (List<RecordReader.Reading> rs : List.of(List.of(older, newer, rpm), List.of(newer, older, rpm))) {
            List<Episode.EvidenceReading> ev = callHoldEvidence(form, T0 + 30_000, rs, cat);
            assertEquals(2, ev.size());
            assertEquals(OIL, ev.get(0).signalId);
            assertEquals(T0 + 35_000, ev.get(0).carTimeMs);
            assertEquals(3.0, ev.get(0).value, 0.0);
            assertEquals("oil_pressure", ev.get(0).field);
        }
    }

    /**
     * S1: the completing record carries an out-of-range oil reading (200 PSI > valid_max 150) and a valid RPM. The
     * oil entry falls back to the rule state's latest valid value and its car time; RPM comes from the record.
     * Mutant: validity filter removed → oil entry 200 PSI at 35 s → fails.
     */
    @Test
    public void hold_episodeEvidence_invalidReadingInRecord_usesLatest() throws Exception {
        Run r = startOil();
        oil(r, 0, 40, 800);
        oil(r, 10_000, 40, 800);
        oil(r, 20_000, 40, 800);
        oil(r, 30_000, 5, 820);
        oil(r, 33_000, 4, 810);
        oil(r, 35_000, 200, 790);      // oil invalid: the term reads 4 PSI from state
        assertEquals(1, r.store.episodes(V, EVT_OIL).size());
        Episode ep = r.store.episodes(V, EVT_OIL).get(0).opened;
        assertEquals(2, ep.evidence.size());
        Episode.EvidenceReading a = ep.evidence.get(0);
        assertEquals(55, a.signalId);
        assertEquals(4.0, a.value, 0.0);
        assertEquals(T0 + 33_000, a.carTimeMs);
        assertEquals("oil_pressure", a.field);
        assertEquals("hold", a.window);
        Episode.EvidenceReading b = ep.evidence.get(1);
        assertEquals(56, b.signalId);
        assertEquals(790.0, b.value, 0.0);
        assertEquals(T0 + 35_000, b.carTimeMs);
    }

    // ── alert group, trigger ──────────────────────────────────────────────────

    @Test
    public void alertGroupLabelSubstituted_triggerCloud() throws Exception {
        Run r = startStage2(rules(holdRow()), Map.of(), null);
        warmUp(r);
        r.tires(30_000, 15);
        r.tires(35_000, 15);
        assertEquals(1, r.episodes().size());
        Episode ep = r.episodes().get(0).opened;
        assertEquals("tire:FL", ep.alertGroup);
        assertEquals("cloud", ep.trigger);
        assertNull("knownPlace only for outside_known_places rows", ep.knownPlace);
    }

    @Test
    public void noAlertGroup_episodeAlertGroupNull() throws Exception {
        ObjectNode row = holdRow();
        row.remove("alert_group");
        Run r = startStage2(rules(row), Map.of(), null);
        warmUp(r);
        r.tires(30_000, 15);
        r.tires(35_000, 15);
        assertEquals(1, r.episodes().size());
        assertNull(r.episodes().get(0).opened.alertGroup);
    }

    // ── powertrain gate ───────────────────────────────────────────────────────

    @Test
    public void powertrainGate_iceHybridRowOnEv_notEvaluated_coverageNotApplicable() throws Exception {
        ObjectNode row = holdRow();
        row.putArray("powertrains").add("ICE").add("HYBRID");
        Run r = startStage2(rules(row), Map.of(V, "EV"), null);
        warmUp(r);
        r.tires(30_000, 15);
        r.tires(35_000, 15);
        r.tires(40_000, 15);
        assertTrue("gated rule opened an episode", r.episodes().isEmpty());
        assertNotApplicable(r, "powertrain EV");
    }

    @Test
    public void powertrainGate_unknownPowertrain_evaluated() throws Exception {
        ObjectNode row = holdRow();
        row.putArray("powertrains").add("ICE").add("HYBRID");
        Run r = startStage2(rules(row), Map.of(), null);
        warmUp(r);
        r.tires(30_000, 15);
        r.tires(35_000, 15);
        assertEquals(1, r.episodes().size());
    }

    @Test
    public void powertrainGate_listedPowertrain_evaluated() throws Exception {
        ObjectNode row = holdRow();
        row.putArray("powertrains").add("ICE").add("HYBRID");
        Run r = startStage2(rules(row), Map.of(V, "HYBRID"), null);
        warmUp(r);
        r.tires(30_000, 15);
        r.tires(35_000, 15);
        assertEquals(1, r.episodes().size());
    }

    @Test
    public void requiresEngineRow_onEv_stage2Constructor_sameAsPowertrains() throws Exception {
        ObjectNode row = holdRow();
        row.put("requires_engine", true);
        Run r = startStage2(rules(row), Map.of(V, "EV"), null);
        warmUp(r);
        r.tires(30_000, 15);
        r.tires(35_000, 15);
        assertTrue(r.episodes().isEmpty());
        assertNotApplicable(r, "powertrain EV");
    }

    @Test
    public void requiresEngineRow_stage1Constructor_electricGated_gasolineEvaluated() throws Exception {
        ObjectNode row = holdRow();
        row.put("requires_engine", true);
        Run ev = startStage1(rules(row), Map.of(V, " Electric "));
        warmUp(ev);
        ev.tires(30_000, 15);
        ev.tires(35_000, 15);
        assertTrue(ev.episodes().isEmpty());
        assertNotApplicable(ev, "powertrain EV");

        Run gas = startStage1(rules(row), Map.of(V, "gasoline"));
        warmUp(gas);
        gas.tires(30_000, 15);
        gas.tires(35_000, 15);
        assertEquals(1, gas.episodes().size());
    }

    // ── outside_known_places ──────────────────────────────────────────────────

    @Test
    public void outsideKnownPlaces_insideHome_noEpisode_counted() throws Exception {
        ObjectNode row = holdRow();
        row.put("outside_known_places", true);
        Run r = startStage2(rules(row), Map.of(), homeAt(HOME_LAT, HOME_LON));
        r.tiresAt(0, 30, HOME_LAT, HOME_LON);
        r.tiresAt(10_000, 30, HOME_LAT, HOME_LON);
        r.tiresAt(20_000, 30, HOME_LAT, HOME_LON);
        r.tiresAt(30_000, 15, HOME_LAT, HOME_LON);
        r.tiresAt(35_000, 15, HOME_LAT, HOME_LON);
        assertTrue("opened inside a known place", r.episodes().isEmpty());
        assertTrue("CriticalEventKnownPlaceSuppressed not counted", r.engine.knownPlaceSuppressed() >= 1);
    }

    @Test
    public void outsideKnownPlaces_away_episodeWithKnownPlace_noCoordinates() throws Exception {
        ObjectNode row = holdRow();
        row.put("outside_known_places", true);
        Run r = startStage2(rules(row), Map.of(), homeAt(HOME_LAT, HOME_LON));
        r.tiresAt(0, 30, AWAY_LAT, AWAY_LON);
        r.tiresAt(10_000, 30, AWAY_LAT, AWAY_LON);
        r.tiresAt(20_000, 30, AWAY_LAT, AWAY_LON);
        r.tiresAt(30_000, 15, AWAY_LAT, AWAY_LON);
        r.tiresAt(35_000, 15, AWAY_LAT, AWAY_LON);
        assertEquals(1, r.episodes().size());
        Episode ep = r.episodes().get(0).opened;
        assertNotNull(ep.knownPlace);
        assertFalse(ep.knownPlace.inside);
        assertEquals("home", ep.knownPlace.nearestKind);
        // 0.1° of latitude ≈ 11.12 km, rounded to 100 m
        assertEquals(Integer.valueOf(11_100), ep.knownPlace.nearestDistanceM);
        assertEquals(0L, r.engine.knownPlaceSuppressed());
        // S13: no coordinate anywhere on the verdict or the evidence
        for (java.lang.reflect.Field f : KnownPlaceLookup.Verdict.class.getDeclaredFields()) {
            String n = f.getName().toLowerCase();
            assertFalse("Verdict carries " + f.getName(), n.contains("lat") || n.contains("lon"));
        }
        for (Episode.EvidenceReading er : ep.evidence) {
            assertNotEquals(AWAY_LAT, er.value, 1e-9);
            assertNotEquals(AWAY_LON, er.value, 1e-9);
        }
    }

    @Test
    public void outsideKnownPlaces_locationOnlyRecord_isUsed() throws Exception {
        ObjectNode row = holdRow();
        row.put("outside_known_places", true);
        Run r = startStage2(rules(row), Map.of(), homeAt(HOME_LAT, HOME_LON));
        // A location-only record (no rule input) still sets the car's position.
        r.feed(Records.sim(V, T0 - 5_000).put("lat", HOME_LAT).put("lng", HOME_LON), T0 - 5_000 + LAG);
        warmUp(r);
        r.tires(30_000, 15);
        r.tires(35_000, 15);
        assertTrue(r.episodes().isEmpty());
        assertTrue(r.engine.knownPlaceSuppressed() >= 1);
    }

    @Test
    public void outsideKnownPlaces_noLocation_failClosed_counted() throws Exception {
        ObjectNode row = holdRow();
        row.put("outside_known_places", true);
        Run r = startStage2(rules(row), Map.of(), homeAt(HOME_LAT, HOME_LON));
        warmUp(r);
        r.tires(30_000, 15);
        r.tires(35_000, 15);
        assertTrue("opened with no location", r.episodes().isEmpty());
        assertTrue("CriticalEventKnownPlaceUnchecked not counted", r.engine.knownPlaceUnchecked() >= 1);
        assertEquals(0L, r.engine.knownPlaceSuppressed());
    }

    /**
     * Security cycle 1 S1: a future-dated location (skewed clock or forged record) past FUTURE_TOLERANCE_MS is not
     * taken, so it can't pin the car at home while the car's real, current location is away.
     * Mutant: future bound removed → home pinned (car time 1 h ahead) → suppressed, no episode → fails.
     */
    @Test
    public void outsideKnownPlaces_futureDatedLocation_notTaken() throws Exception {
        ObjectNode row = holdRow();
        row.put("outside_known_places", true);
        Run r = startStage2(rules(row), Map.of(), homeAt(HOME_LAT, HOME_LON));
        r.feed(Records.sim(V, T0 + 3_600_000L).put("lat", HOME_LAT).put("lng", HOME_LON), T0 - 5_000 + LAG);
        r.tiresAt(0, 30, AWAY_LAT, AWAY_LON);
        r.tiresAt(10_000, 30, AWAY_LAT, AWAY_LON);
        r.tiresAt(20_000, 30, AWAY_LAT, AWAY_LON);
        r.tiresAt(30_000, 15, AWAY_LAT, AWAY_LON);
        r.tiresAt(35_000, 15, AWAY_LAT, AWAY_LON);
        assertEquals("future-dated home location pinned the car", 1, r.episodes().size());
        assertFalse(r.episodes().get(0).opened.knownPlace.inside);
        assertEquals(0L, r.engine.knownPlaceSuppressed());
    }

    /** A location within FUTURE_TOLERANCE_MS ahead of processing time is still taken (bound is not tighter). */
    @Test
    public void outsideKnownPlaces_locationWithinFutureTolerance_isUsed() throws Exception {
        ObjectNode row = holdRow();
        row.put("outside_known_places", true);
        Run r = startStage2(rules(row), Map.of(), homeAt(HOME_LAT, HOME_LON));
        long carTime = T0 - 10_000;
        r.feed(Records.sim(V, carTime).put("lat", HOME_LAT).put("lng", HOME_LON),
                carTime - CriticalEventEngine.FUTURE_TOLERANCE_MS);
        warmUp(r);
        r.tires(30_000, 15);
        r.tires(35_000, 15);
        assertTrue(r.episodes().isEmpty());
        assertTrue(r.engine.knownPlaceSuppressed() >= 1);
    }

    /**
     * Security cycle 1 S1: a location older than FRESHNESS_CUTOFF_MS relative to the completing reading is unchecked
     * (fail closed, counted), not used as current.
     * Mutant: age check removed → stale away location used → episode opens → fails.
     */
    @Test
    public void outsideKnownPlaces_staleLocation_failClosed_counted() throws Exception {
        ObjectNode row = holdRow();
        row.put("outside_known_places", true);
        Run r = startStage2(rules(row), Map.of(), homeAt(HOME_LAT, HOME_LON));
        // Completing reading is at T0 + 35 000: this location is 95 s older.
        r.feed(Records.sim(V, T0 - 60_000).put("lat", AWAY_LAT).put("lng", AWAY_LON), T0 - 60_000 + LAG);
        warmUp(r);
        r.tires(30_000, 15);
        r.tires(35_000, 15);
        assertTrue("opened on a stale location", r.episodes().isEmpty());
        assertTrue("CriticalEventKnownPlaceUnchecked not counted", r.engine.knownPlaceUnchecked() >= 1);
        assertEquals(0L, r.engine.knownPlaceSuppressed());
    }

    /** A location exactly FRESHNESS_CUTOFF_MS older than the completing reading is still checked. */
    @Test
    public void outsideKnownPlaces_locationAtFreshnessCutoff_isUsed() throws Exception {
        ObjectNode row = holdRow();
        row.put("outside_known_places", true);
        Run r = startStage2(rules(row), Map.of(), homeAt(HOME_LAT, HOME_LON));
        long carTime = T0 + 35_000 - CriticalEventEngine.FRESHNESS_CUTOFF_MS;
        r.feed(Records.sim(V, carTime).put("lat", AWAY_LAT).put("lng", AWAY_LON), carTime + LAG);
        warmUp(r);
        r.tires(30_000, 15);
        r.tires(35_000, 15);
        assertEquals(1, r.episodes().size());
        assertEquals(0L, r.engine.knownPlaceUnchecked());
    }

    @Test
    public void outsideKnownPlaces_noLookup_failClosed() throws Exception {
        ObjectNode row = holdRow();
        row.put("outside_known_places", true);
        Run r = startStage2(rules(row), Map.of(), null);
        r.tiresAt(0, 30, AWAY_LAT, AWAY_LON);
        r.tiresAt(10_000, 30, AWAY_LAT, AWAY_LON);
        r.tiresAt(20_000, 30, AWAY_LAT, AWAY_LON);
        r.tiresAt(30_000, 15, AWAY_LAT, AWAY_LON);
        r.tiresAt(35_000, 15, AWAY_LAT, AWAY_LON);
        assertTrue(r.episodes().isEmpty());
        assertTrue(r.engine.knownPlaceUnchecked() >= 1);
    }

    @Test
    public void readLocation_shapes() {
        ObjectNode a = MAPPER.createObjectNode().put("lat", 1.5).put("lng", 2.5);
        assertArrayEquals(new double[]{1.5, 2.5}, CriticalEventEngine.readLocation(a), 0.0);
        ObjectNode b = MAPPER.createObjectNode();
        b.putObject("location").put("latitude", -3.0).put("longitude", 4.0);
        assertArrayEquals(new double[]{-3.0, 4.0}, CriticalEventEngine.readLocation(b), 0.0);
        assertNull(CriticalEventEngine.readLocation(MAPPER.createObjectNode().put("lat", 91.0).put("lng", 0.0)));
        assertNull(CriticalEventEngine.readLocation(MAPPER.createObjectNode().put("lat", 1.0)));
    }
}
