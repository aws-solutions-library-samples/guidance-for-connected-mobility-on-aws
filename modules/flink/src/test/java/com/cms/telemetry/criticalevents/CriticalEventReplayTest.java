// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.Test;

import java.io.File;
import java.io.PrintWriter;
import java.nio.charset.StandardCharsets;
import java.util.*;
import java.util.regex.Pattern;

import static org.junit.Assert.*;

/**
 * T1.3c: Replay fixture loading and basic structural checks.
 * The normal_00 engine-harness test reads the simulator-shaped {@code normal_00_mqtt} profile (T3.5 replaced
 * {@code normal_00} with four variants).
 */
public class CriticalEventReplayTest {

    private static final List<String> LOCATION_EXACT =
            List.of("lat", "lng", "lon", "latitude", "longitude", "heading");
    private static final List<String> LOCATION_CONTAINS =
            List.of("location", "gps", "geo");

    // ── Profile loading ──────────────────────────────────────────────────────

    @Test
    public void allProfilesLoad() throws Exception {
        List<String> profiles = ReplayFixtures.profiles();
        assertFalse("at least one replay profile exists", profiles.isEmpty());
        for (String profile : profiles) {
            List<JsonNode> recs = ReplayFixtures.records(profile);
            assertFalse("profile " + profile + " has at least one record", recs.isEmpty());
        }
    }

    @Test
    public void recordCountMatchesManifest() throws Exception {
        for (String profile : ReplayFixtures.profiles()) {
            JsonNode manifest = ReplayFixtures.manifest(profile);
            int expected = manifest.get("record_count").asInt();
            int actual = ReplayFixtures.records(profile).size();
            assertEquals("profile " + profile + ": record_count in manifest must equal actual line count",
                    expected, actual);
        }
    }

    @Test
    public void noLocationKeysInAnyRecord() throws Exception {
        for (String profile : ReplayFixtures.profiles()) {
            for (JsonNode rec : ReplayFixtures.records(profile)) {
                assertNoLocationKeys(profile, rec);
            }
        }
    }

    // ── Engine run: normal_00_mqtt → zero episodes ──────────────────────────

    @Test
    public void normal00ThroughEngineHarnessYieldsZeroEpisodes() throws Exception {
        List<EventRule> rules = EngineHarness.stage1Rules();
        try (EngineHarness h = EngineHarness.start("replay-normal00", rules)) {
            List<JsonNode> recs = ReplayFixtures.records("normal_00_mqtt");
            for (JsonNode rec : recs) {
                long carTime = rec.get("timestamp").asLong();
                // Feed raw JSON directly (simulator record shape; car time = timestamp).
                h.h.setProcessingTime(carTime);
                h.h.processElement(rec.toString(), carTime);
            }
            String vehicleId = recs.get(0).get("vehicleId").asText();
            int notified = h.store.notifiedCount(vehicleId, TestCatalog.EVT_TIRE_OVERHEAT)
                    + h.store.notifiedCount(vehicleId, TestCatalog.EVT_FAST_LEAK)
                    + h.store.notifiedCount(vehicleId, TestCatalog.EVT_OVERHEAT);
            assertEquals("normal_00_mqtt must produce zero notified episodes", 0, notified);
        }
    }

    // ── Engine run: normal_00_fwe → zero episodes ───────────────────────────

    @Test
    public void normal00FweThroughEngineHarnessYieldsZeroEpisodes() throws Exception {
        List<EventRule> rules = EngineHarness.stage1Rules();
        try (EngineHarness h = EngineHarness.start("replay-normal00-fwe", rules)) {
            List<JsonNode> recs = ReplayFixtures.records("normal_00_fwe");
            for (JsonNode rec : recs) {
                // FW records: car time is vehicleTime, not timestamp (receive time).
                long carTime = rec.get("vehicleTime").asLong();
                h.h.setProcessingTime(carTime);
                h.h.processElement(rec.toString(), carTime);
            }
            String vehicleId = recs.get(0).get("vehicleId").asText();
            int notified = h.store.notifiedCount(vehicleId, TestCatalog.EVT_TIRE_OVERHEAT)
                    + h.store.notifiedCount(vehicleId, TestCatalog.EVT_FAST_LEAK)
                    + h.store.notifiedCount(vehicleId, TestCatalog.EVT_OVERHEAT);
            assertEquals("normal_00_fwe must produce zero notified episodes", 0, notified);
        }
    }

    // ── RecordReader: tire_fast_leak_fwe → carTimeMs from signalTimes ───────

    /**
     * Both FWE variants carry {@code tire_temp_max} with its sample time: the default FWE campaign collects
     * TireTemperatureMax (signal 211), so an FWE car without per-wheel temperatures still runs tire overheating's
     * car_wide form. MQTT-only aliases are absent (prompt 97).
     */
    @Test
    public void fweVariantsCarryTireTempMaxAndNoMqttAliases() throws Exception {
        for (String profile : new String[]{"tire_overheat_fwe", "tire_overheat_fwe_no_wt"}) {
            for (JsonNode rec : ReplayFixtures.records(profile)) {
                assertTrue(profile + ": tire_temp_max", rec.has("tire_temp_max"));
                assertTrue(profile + ": signalTimes.tire_temp_max", rec.get("signalTimes").has("tire_temp_max"));
                assertFalse(profile + ": tpmsFlPress", rec.has("tpmsFlPress"));
            }
        }
    }

    @Test
    public void tireFastLeakFweRecordReader_carTimeFromSignalTimes() throws Exception {
        List<JsonNode> recs = ReplayFixtures.records("tire_fast_leak_fwe");
        // Read the first 3 records; each must carry signalTimes, and the tire-pressure
        // reading's carTimeMs must equal signalTimes[field], not timestamp (receive time).
        for (int i = 0; i < Math.min(3, recs.size()); i++) {
            JsonNode rec = recs.get(i);
            assertTrue("record " + i + " must have signalTimes", rec.has("signalTimes"));
            assertTrue("record " + i + " must have vehicleTime", rec.has("vehicleTime"));
            long receiveTime = rec.get("timestamp").asLong();
            long vehicleTime = rec.get("vehicleTime").asLong();
            assertNotEquals("receive time and vehicle time must differ in FWE fixture",
                    receiveTime, vehicleTime);

            List<RecordReader.Reading> readings = RecordReader.read(
                    rec, TestCatalog.catalog(), List.of(TestCatalog.P_FL));
            assertFalse("record " + i + " must yield a P_FL reading", readings.isEmpty());

            RecordReader.Reading r = readings.get(0);
            JsonNode st = rec.get("signalTimes").get(r.field);
            assertNotNull("signalTimes must contain field " + r.field, st);
            assertEquals("tire-pressure carTimeMs must come from signalTimes[" + r.field + "]",
                    st.asLong(), r.carTimeMs);
            assertNotEquals("carTimeMs must differ from receive timestamp (signalTimes, not timestamp)",
                    receiveTime, r.carTimeMs);
        }
    }

    // ── T5.1 Gate tests (VSS-unit replay) ───────────────────────────────────

    private static final SignalCatalog VSS_CATALOG = TestCatalog.vssCatalog();
    private static final List<EventRule> VSS_RULES = loadVssRules();
    // VIN_RE: 17-char string in VIN alphabet (A-HJ-NPR-Z, 0-9) with at least one letter,
    // not preceded/followed by alphanumeric. Source: export_staging_drives.py VIN_RE.
    private static final Pattern VIN_RE =
            Pattern.compile("(?<![A-Za-z0-9])(?=[0-9]*[A-HJ-NPR-Z])[A-HJ-NPR-Z0-9]{17}(?![A-Za-z0-9])");

    private static List<EventRule> loadVssRules() {
        return EngineHarness.rules(ReplayRules.fileRows(), TestCatalog.vssCatalog());
    }

    // ── Defaults == file ─────────────────────────────────────────────────────

    @Test
    public void vssRulesDefaultsEqualFile() throws Exception {
        List<JsonNode> builtRows = ReplayRules.defaultRows();
        List<JsonNode> fileRows  = ReplayRules.fileRows();
        assertEquals("same row count", fileRows.size(), builtRows.size());
        for (int i = 0; i < fileRows.size(); i++) {
            assertEquals("row " + i + " must equal file content",
                    fileRows.get(i), builtRows.get(i));
        }
    }

    // ── Gate: fast leak ──────────────────────────────────────────────────────

    @Test
    public void gateTests_fastLeak() throws Exception {
        List<String> failures = new ArrayList<>();

        // Must notify exactly once on tire_fast_leak_* (each variant and cadence)
        for (String profile : scenarioVariants("tire_fast_leak")) {
            for (ReplayRunner.Run run : runsFor(profile)) {
                int n = notified(run, "EVT_TIRE_FAST_LEAK");
                if (n != 1) failures.add("fast_leak: " + run.profile + "/" + run.cadence + " notified=" + n + " (want 1)");
                // Before 15 PSI crossing
                Long below15 = run.firstBelow15PsiCarMs;
                ReplayRunner.AlertResult ar = run.alerts.get("EVT_TIRE_FAST_LEAK");
                if (n >= 1 && ar != null && ar.firstNotifyCarMs != null && below15 != null
                        && ar.firstNotifyCarMs >= below15) {
                    failures.add("fast_leak: " + run.profile + "/" + run.cadence
                            + " notified at " + ar.firstNotifyCarMs + " AFTER below-15 at " + below15);
                }
            }
        }

        // Must be 0 on normals and gradual leak
        for (String base : gradualAndNormalBases()) {
            for (String profile : scenarioVariants(base)) {
                for (ReplayRunner.Run run : runsFor(profile)) {
                    int n = notified(run, "EVT_TIRE_FAST_LEAK");
                    if (n != 0) failures.add("fast_leak: " + run.profile + "/" + run.cadence + " notified=" + n + " (want 0)");
                }
            }
        }

        assertTrue("Fast-leak gate failures:\n" + String.join("\n", failures), failures.isEmpty());
    }

    // ── Gate: fast-leak at 40 s cadence → TOO_SLOW (W1 FG5) ─────────────────

    /**
     * Fast-leak FWE profile replayed at ~40 s cadence (every-other records + 10 s drift per step):
     * max_interval_ms=32000 marks these cars TOO_SLOW; no episode should fire and the last
     * coverage verdict for the rule's default form must be TOO_SLOW, not RUNNABLE.
     *
     * <p>Mutant: set maxIntervalMs back to 45000 → the coverage assertion fails (RUNNABLE). The engine
     * notifies 0 times at 40 s for any max_interval_ms, so the coverage assertion is the guard.
     */
    @Test
    public void gateTests_fastLeak_40sCadence_tooSlow() throws Exception {
        // every-other FWE records with +10 000 ms drift per step → ~40 s effective cadence
        List<JsonNode> recs40s = CriticalEventReplaySweep.everyOtherWithDrift(
                ReplayFixtures.records("tire_fast_leak_fwe"), 10000);
        String vehicleId = recs40s.get(0).get("vehicleId").asText();
        String id = "gate-fast-leak-40s-" + System.nanoTime();

        int notified = 0;
        EpisodeStore.CoverageItem.FormState lastCoverageState = null;

        VssUnits vss = VssUnits.forCatalog(VSS_CATALOG);
        try (EngineHarness h = EngineHarness.start(id, VSS_RULES, VSS_CATALOG)) {
            long pt = Long.MIN_VALUE;
            for (JsonNode rec : recs40s) {
                pt = Math.max(pt, rec.get("timestamp").asLong());
                JsonNode converted = vss.convert(rec);
                h.h.setStateTtlProcessingTime(pt);
                h.h.setProcessingTime(pt);
                h.h.processElement(converted.toString(), pt);
            }
            for (InMemoryEpisodeStore.Stored s : h.store.episodes(vehicleId, TestCatalog.EVT_FAST_LEAK)) {
                if (s.notified) notified++;
            }
            for (EpisodeStore.CoverageItem ci : h.store.coverageWrites()) {
                if (vehicleId.equals(ci.vehicleId) && TestCatalog.EVT_FAST_LEAK.equals(ci.eventId)) {
                    EpisodeStore.CoverageItem.FormCoverage fc = ci.forms.get(EventRule.DEFAULT_FORM);
                    if (fc != null) lastCoverageState = fc.state;
                }
            }
        }

        assertEquals("fast-leak at 40 s cadence: must not notify (too slow)", 0, notified);
        assertEquals("fast-leak at 40 s cadence: last coverage must be TOO_SLOW",
                EpisodeStore.CoverageItem.FormState.TOO_SLOW, lastCoverageState);
    }

    // ── Gate: engine overheat ────────────────────────────────────────────────

    @Test
    public void gateTests_engineOverheat() throws Exception {
        List<String> failures = new ArrayList<>();

        // Exactly once on engine_overheat_*
        for (String profile : scenarioVariants("engine_overheat")) {
            for (ReplayRunner.Run run : runsFor(profile)) {
                int n = notified(run, "EVT_ENGINE_OVERHEAT_FAST");
                if (n != 1) failures.add("overheat: " + run.profile + "/" + run.cadence + " notified=" + n + " (want 1)");
            }
        }

        // 0 on normals
        for (String base : normalBases()) {
            for (String profile : scenarioVariants(base)) {
                for (ReplayRunner.Run run : runsFor(profile)) {
                    int n = notified(run, "EVT_ENGINE_OVERHEAT_FAST");
                    if (n != 0) failures.add("overheat: " + run.profile + "/" + run.cadence + " notified=" + n + " (want 0)");
                }
            }
        }

        // Synthetic cold-start: coolant rises 21→90 °C (VSS kPa) over 10 min on normal_00_mqtt
        // The floor threshold (110 °C) is never reached, so must not trigger.
        int coldStartResult = runColdStart();
        if (coldStartResult != 0)
            failures.add("overheat: synthetic cold-start notified=" + coldStartResult + " (want 0)");

        assertTrue("Engine-overheat gate failures:\n" + String.join("\n", failures), failures.isEmpty());
    }

    // ── Gate: tire overheat ──────────────────────────────────────────────────

    @Test
    public void gateTests_tireOverheat() throws Exception {
        List<String> failures = new ArrayList<>();

        for (String profile : scenarioVariants("tire_overheat")) {
            for (ReplayRunner.Run run : runsFor(profile)) {
                int n = notified(run, "EVT_TIRE_OVERHEAT");
                if (n != 1) {
                    failures.add("tire_overheat: " + run.profile + "/" + run.cadence + " notified=" + n + " (want 1)");
                } else {
                    ReplayRunner.AlertResult ar = run.alerts.get("EVT_TIRE_OVERHEAT");
                    // _no_wt → car_wide; others → per_wheel
                    String expectedForm = profile.endsWith("_no_wt") ? "car_wide" : "per_wheel";
                    if (!expectedForm.equals(ar.firstForm)) {
                        failures.add("tire_overheat: " + run.profile + "/" + run.cadence
                                + " form=" + ar.firstForm + " (want " + expectedForm + ")");
                    }
                }
            }
        }

        // 0 on normals and gradual leak
        for (String base : gradualAndNormalBases()) {
            for (String profile : scenarioVariants(base)) {
                for (ReplayRunner.Run run : runsFor(profile)) {
                    int n = notified(run, "EVT_TIRE_OVERHEAT");
                    if (n != 0) failures.add("tire_overheat: " + run.profile + "/" + run.cadence + " notified=" + n + " (want 0)");
                }
            }
        }

        assertTrue("Tire-overheat gate failures:\n" + String.join("\n", failures), failures.isEmpty());
    }

    // ── Gate: staging ────────────────────────────────────────────────────────

    @Test
    public void gateTests_staging() throws Exception {
        List<String> failures = new ArrayList<>();
        List<ReplayRunner.Run> stagingRuns = new ArrayList<>();

        for (String profile : ReplayFixtures.stagingProfiles()) {
            // Staging drives are replayed as recorded (their own 15 s or 30 s cadence, stubs included).
            for (ReplayRunner.Cadence c : new ReplayRunner.Cadence[]{ReplayRunner.Cadence.AS_RECORDED}) {
                ReplayRunner.Run run = ReplayRunner.runStaging(profile, c, VSS_CATALOG, VSS_RULES);
                stagingRuns.add(run);
                int fl = notified(run, "EVT_TIRE_FAST_LEAK");
                int oh = notified(run, "EVT_ENGINE_OVERHEAT_FAST");
                if (fl != 0) failures.add("staging: " + profile + "/" + c + " fast_leak=" + fl + " (want 0)");
                if (oh != 0) failures.add("staging: " + profile + "/" + c + " engine_overheat=" + oh + " (want 0)");
                // tire_overheat reported only (not asserted 0)
            }
        }

        // Write full table
        writeResultsMarkdown(stagingRuns, "staging-replay-results.md");

        assertTrue("Staging gate failures:\n" + String.join("\n", failures), failures.isEmpty());
    }

    // ── Gate: S8 (no MRDN or VIN in staging fixtures) ───────────────────────

    /** True when the text has a PII trigger (MRDN codename or VIN-shaped string). */
    private static boolean hasPiiTrigger(String text) {
        if (text.toUpperCase().contains("MRDN")) return true;
        if (VIN_RE.matcher(text).find()) return true;
        return false;
    }

    @Test
    public void gateTests_s8_noMrdnOrVinInStagingFixtures() throws Exception {
        // Verify checker is live on a literal planted string (mutation guard: remove MRDN → this fails)
        assertTrue("S8 checker must detect MRDN literal", hasPiiTrigger("prefix_MRDN_suffix"));
        // Verify VIN_RE matches a 17-char VIN with letter; must not match a 17-digit non-VIN
        assertTrue("S8 VIN_RE must match real VIN", VIN_RE.matcher("1HGBH41JXMN109186").find());
        // All-digits 17-char string does not match (requires at least one VIN-alphabet letter)
        assertFalse("S8 VIN_RE must not match all-digits", VIN_RE.matcher("12345678901234567").find());

        List<String> failures = new ArrayList<>();
        for (String profile : ReplayFixtures.stagingProfiles()) {
            String manifestText = ReplayFixtures.stagingManifest(profile).toString();
            if (hasPiiTrigger(manifestText))
                failures.add("S8: manifest " + profile + " has PII trigger");

            for (JsonNode rec : ReplayFixtures.stagingRecords(profile)) {
                String recText = rec.toString();
                if (hasPiiTrigger(recText))
                    failures.add("S8: record in " + profile + " has PII trigger");
                assertNoLocationKeys(profile, rec);
            }
        }
        assertTrue("S8 failures:\n" + String.join("\n", failures), failures.isEmpty());
    }

    // ── Helpers ──────────────────────────────────────────────────────────────

    private static int notified(ReplayRunner.Run run, String code) {
        ReplayRunner.AlertResult ar = run.alerts.get(code);
        return ar == null ? 0 : ar.notifiedCount;
    }

    private static List<String> scenarioVariants(String base) {
        return List.of(base + "_fwe", base + "_fwe_no_wt", base + "_mqtt", base + "_mqtt_no_wt");
    }

    private static List<String> normalBases() {
        List<String> out = new ArrayList<>();
        for (int i = 0; i < 20; i++) out.add(String.format("normal_%02d", i));
        return out;
    }

    private static List<String> gradualAndNormalBases() {
        List<String> out = new ArrayList<>();
        out.add("tire_gradual_leak");
        out.addAll(normalBases());
        return out;
    }

    /**
     * All cadence runs for a profile. MQTT: as recorded (15 s). FWE: as recorded, every other record (30 s), and
     * every other record with 29 ms drift per reading (30.029 s, the median seen on staging FWE cars that upload
     * every 30 s; with {@code max_interval_ms} 30 000 no event runs at that cadence, prompt 118).
     */
    private static List<ReplayRunner.Run> runsFor(String profile) throws Exception {
        List<ReplayRunner.Run> out = new ArrayList<>();
        boolean isFwe = profile.contains("_fwe");
        out.add(ReplayRunner.runProfile(profile, ReplayRunner.Cadence.AS_RECORDED, VSS_CATALOG, VSS_RULES));
        if (isFwe) {
            out.add(ReplayRunner.runProfile(profile, ReplayRunner.Cadence.EVERY_OTHER, VSS_CATALOG, VSS_RULES));
            out.add(ReplayRunner.runRecords(profile + "@30.029s", ReplayRunner.Cadence.AS_RECORDED, VSS_CATALOG,
                    VSS_RULES, CriticalEventReplaySweep.everyOtherWithDrift(ReplayFixtures.records(profile), 29)));
        }
        return out;
    }

    /** Synthetic cold-start: coolant rises from 21 °C to 90 °C over 10 minutes; must not trigger engine overheat. */
    private static int runColdStart() throws Exception {
        List<EventRule> rules = VSS_RULES;
        String id = "gate-cold-start-" + System.nanoTime();
        try (EngineHarness h = EngineHarness.start(id, rules, VSS_CATALOG)) {
            long t = 0L;
            double startC = 21.0, endC = 90.0;
            int steps = 20; // one record every 30 s over 10 min
            for (int i = 0; i <= steps; i++) {
                double c = startC + (endC - startC) * i / steps;
                // Build a minimal record (VSS units: coolant already in Celsius)
                String json = "{\"vehicleId\":\"cold-start-v1\",\"timestamp\":" + t
                        + ",\"coolant_temp\":" + c + "}";
                h.h.setStateTtlProcessingTime(t);
                h.h.setProcessingTime(t);
                h.h.processElement(json, t);
                t += 30_000L;
            }
            return h.store.notifiedCount("cold-start-v1", TestCatalog.EVT_OVERHEAT);
        }
    }

    private static void writeResultsMarkdown(List<ReplayRunner.Run> runs, String fileName) {
        try {
            File dir = new File("target");
            dir.mkdirs();
            try (PrintWriter w = new PrintWriter(new File(dir, fileName), StandardCharsets.UTF_8)) {
                w.print(ReplayRunner.markdown(runs));
            }
        } catch (Exception ignored) { /* non-fatal */ }
    }

    // ── Helpers ─────────────────────────────────────────────────────────────

    private static void assertNoLocationKeys(String profile, JsonNode node) {
        if (node.isObject()) {
            Iterator<Map.Entry<String, JsonNode>> it = node.fields();
            while (it.hasNext()) {
                Map.Entry<String, JsonNode> e = it.next();
                String key = e.getKey();
                String lower = key.toLowerCase();
                for (String exact : LOCATION_EXACT) {
                    assertFalse("profile " + profile + " has location key \"" + key + "\"",
                            exact.equals(lower));
                }
                for (String sub : LOCATION_CONTAINS) {
                    assertFalse("profile " + profile + " has location-related key \"" + key + "\"",
                            lower.contains(sub));
                }
                assertNoLocationKeys(profile, e.getValue());
            }
        } else if (node.isArray()) {
            for (JsonNode child : node) {
                assertNoLocationKeys(profile, child);
            }
        }
    }
}
