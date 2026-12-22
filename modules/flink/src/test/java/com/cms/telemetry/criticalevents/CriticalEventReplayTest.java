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

    // ── Stage 2a replay (spec 2026-12-10-critical-events-stage-2 T1.4 quiet + T3.8 positive) ──────────

    /**
     * Every {@code ce2a_*} fixture, one test method each below. Positive fixtures (manifest {@code expect_once}) must
     * notify exactly once with that alert code; quiet fixtures (manifest {@code expect_none}) must notify none of the
     * named codes. Both run the stage 1 and stage 2a VSS rows together through the engine with a fake
     * {@link PowertrainLookup} (manifest {@code powertrain}) and a fake {@link KnownPlaceLookup}: the fixtures carry no
     * location, so the run puts the car at a synthetic position (the {@code CriticalEventEngineStage2Test} home point)
     * and a fleet depot either there ({@code known_place} inside_depot) or 0.1° north (outside_depot).
     */
    private static final List<String> CE2A_PROFILES = List.of(
            "ce2a_charging_system_failed_fwe", "ce2a_charging_system_failed_mqtt",
            "ce2a_dead_12v_parked_fwe",
            "ce2a_drive_overheat_motor_fwe", "ce2a_drive_overheat_motor_mqtt",
            "ce2a_drive_overheat_transmission_fwe", "ce2a_drive_overheat_transmission_mqtt",
            "ce2a_ev_battery_heating_fast_fwe", "ce2a_ev_battery_heating_fast_mqtt",
            "ce2a_oil_pressure_lost_mqtt",
            "ce2a_quiet_12v_low_short_park_fwe",
            "ce2a_quiet_12v_steady_driving_fwe", "ce2a_quiet_12v_steady_driving_mqtt",
            "ce2a_quiet_cool_tire_slow_drop_fwe", "ce2a_quiet_cool_tire_slow_drop_mqtt",
            "ce2a_quiet_hot_engine_fwe", "ce2a_quiet_hot_engine_mqtt",
            "ce2a_quiet_hot_tires_steady_fwe", "ce2a_quiet_hot_tires_steady_mqtt",
            "ce2a_quiet_soc_4pct_moving_fwe", "ce2a_quiet_soc_4pct_moving_mqtt",
            "ce2a_quiet_stranded_depot_fwe", "ce2a_quiet_stranded_depot_mqtt",
            "ce2a_running_dry_fuel_mqtt",
            "ce2a_running_dry_soc_fwe", "ce2a_running_dry_soc_mqtt",
            "ce2a_stranded_fwe", "ce2a_stranded_mqtt");

    private static final double CE2A_CAR_LAT = 47.6000, CE2A_CAR_LON = -122.3000;
    /** About 11 km north of the car: outside the 2a depot radius. */
    private static final double CE2A_FAR_LAT = 47.7000;

    @Test
    public void ce2aFixturesAreListed() {
        List<String> found = new ArrayList<>();
        for (String p : ReplayFixtures.profiles()) if (p.startsWith("ce2a_")) found.add(p);
        assertEquals("every ce2a fixture has a replay test (and none is missing)", CE2A_PROFILES, found);
    }

    @Test
    public void ce2aManifestsNameTheirExpectation() throws Exception {
        for (String p : CE2A_PROFILES) {
            JsonNode m = ReplayFixtures.manifest(p);
            assertTrue(p + ": manifest names expect_once or expect_none", m.has("expect_once") ^ m.has("expect_none"));
            assertTrue(p + ": manifest names a powertrain", m.has("powertrain"));
        }
    }

    /**
     * Every {@code ce2b_*} fixture (stage 2b, T7.4): FWE-shaped car-trigger streams, one positive per compiled car
     * form and three quiet ones (an unconfirmed trigger, a forged trigger flood, a forged sample burst). VSS units
     * (manifest {@code units}); T7.5 replays them through the engine.
     */
    private static final List<String> CE2B_PROFILES = List.of(
            "ce2b_crash_stopped_fwe", "ce2b_engine_stalled_moving_fwe",
            "ce2b_quiet_forged_sample_burst_fwe", "ce2b_quiet_forged_trigger_flood_fwe",
            "ce2b_quiet_tire_sensor_fault_fwe", "ce2b_tire_blowout_fwe", "ce2b_wheel_vibration_severe_fwe");

    @Test
    public void ce2bFixturesAreListed() {
        List<String> found = new ArrayList<>();
        for (String p : ReplayFixtures.profiles()) if (p.startsWith("ce2b_")) found.add(p);
        assertEquals("every ce2b fixture is listed (and none is missing)", CE2B_PROFILES, found);
    }

    @Test
    public void ce2bManifestsNameTheirExpectation() throws Exception {
        for (String p : CE2B_PROFILES) {
            JsonNode m = ReplayFixtures.manifest(p);
            assertTrue(p + ": manifest names expect_once or expect_none", m.has("expect_once") ^ m.has("expect_none"));
            assertEquals(p + ": VSS units", "vss", m.path("units").asText());
            assertTrue(p + ": manifest names a powertrain", m.has("powertrain"));
            assertEquals(p + ": variant", "fwe", m.path("variant").asText());
        }
    }

    /** Each fixture has a car-trigger record; every sample list is in car-time order and its newest is the scalar. */
    @Test
    public void ce2bTriggerRecordsCarrySamples() throws Exception {
        for (String p : CE2B_PROFILES) {
            int triggers = 0;
            for (JsonNode rec : ReplayFixtures.records(p)) {
                if (!rec.path("campaignSyncId").asText().startsWith("cms-critical-")) {
                    assertFalse(p + ": samples only on car-trigger records", rec.has("samples"));
                    continue;
                }
                JsonNode samples = rec.get("samples");
                assertTrue(p + ": trigger record carries samples", samples != null && samples.size() > 0);
                triggers++;
                Iterator<Map.Entry<String, JsonNode>> it = samples.fields();
                while (it.hasNext()) {
                    Map.Entry<String, JsonNode> e = it.next();
                    JsonNode list = e.getValue();
                    assertTrue(p + "/" + e.getKey() + ": non-empty sample list", list.isArray() && list.size() > 0);
                    long prev = Long.MIN_VALUE;
                    for (JsonNode s : list) {
                        long t = s.get("t").asLong();
                        assertTrue(p + "/" + e.getKey() + ": car-time order", t >= prev);
                        prev = t;
                    }
                    JsonNode newest = list.get(list.size() - 1);
                    assertEquals(p + "/" + e.getKey() + ": scalar = newest sample", newest.get("v").asDouble(),
                            rec.path(e.getKey()).asDouble(Double.NaN), 0.0);
                    assertEquals(p + "/" + e.getKey() + ": signalTimes = newest sample time",
                            newest.get("t").asLong(), rec.path("signalTimes").path(e.getKey()).asLong(-1));
                }
            }
            assertTrue(p + ": at least one car-trigger record", triggers >= 1);
            assertEquals(p + ": trigger_count", ReplayFixtures.manifest(p).path("trigger_count").asInt(), triggers);
        }
    }

    /** VSS catalog of {@link TestCatalog#vssCatalog} plus the stage 2a inputs (catalog json fields, VSS units). */
    private static SignalCatalog ce2aCatalog() {
        List<SignalCatalog.Entry> e = new ArrayList<>();
        SignalCatalog vss = TestCatalog.vssCatalog();
        for (int id : vss.ids()) {
            if (id >= 900) continue; // test-only IDs
            List<String> f = vss.fieldsFor(id);
            e.add(new SignalCatalog.Entry(id, f.get(0), new ArrayList<>(f.subList(1, f.size())), vss.unitOf(id),
                    null, null));
        }
        e.add(new SignalCatalog.Entry(45, "batteryVoltage", List.of(), "V", null, null));
        e.add(new SignalCatalog.Entry(55, "oilPressure", List.of(), "kPa", null, null));
        e.add(new SignalCatalog.Entry(56, "engineRPM", List.of(), "rpm", null, null));
        e.add(new SignalCatalog.Entry(59, "fuelLevel", List.of(), "percent", null, null));
        e.add(new SignalCatalog.Entry(60, "ignitionOn", List.of(), "bool", null, null));
        e.add(new SignalCatalog.Entry(64, "trans_temp", List.of(), "Celsius", null, null));
        e.add(new SignalCatalog.Entry(66, "speed", List.of(), "km/h", null, null));
        e.add(new SignalCatalog.Entry(139, "hazard_on", List.of(), "", null, null));
        e.add(new SignalCatalog.Entry(255, "ev_motor_temp", List.of(), "Celsius", null, null));
        e.add(new SignalCatalog.Entry(276, "ev_soc", List.of(), "percent", null, null));
        e.add(new SignalCatalog.Entry(278, "ev_battery_temp", List.of(), "Celsius", null, null));
        e.add(new SignalCatalog.Entry(279, "ev_battery_temp_max", List.of(), "Celsius", null, null));
        // Stage 2b inputs (signal_catalog_seed.json json_field, unit).
        e.add(new SignalCatalog.Entry(1401, "wheel_vibration", List.of(), "g", null, null));
        e.add(new SignalCatalog.Entry(1407, "crash_detected", List.of(), "bool", null, null));
        return SignalCatalog.of(e);
    }

    private static List<JsonNode> ce2aRuleRows() throws Exception {
        List<JsonNode> rows = new ArrayList<>(ReplayRules.fileRows());
        try (java.io.InputStream in = CriticalEventReplayTest.class.getResourceAsStream(
                "/critical-events/rules/stage2-rules.vss.json")) {
            assertNotNull("stage2-rules.vss.json on classpath", in);
            for (JsonNode n : new ObjectMapper().readTree(in)) rows.add(n);
        }
        return rows;
    }

    private static KnownPlaceLookup depotAt(double lat, double lon) {
        return new KnownPlaceLookup("vehicles", "geofences", "fleet-locations", "us-west-2",
                vehicleId -> "FLEET-REPLAY",
                fleetId -> List.of(KnownPlaceLookup.Place.point("depot", lat, lon)),
                vehicleId -> List.of());
    }

    /** Runs one ce2a fixture; returns alert code → notified-episode count. */
    private static Map<String, Integer> runCe2a(String profile, KnownPlaceLookup places) throws Exception {
        return runStage2(profile, places, true).notifiedByCode();
    }

    /** One stage 2 replay run: the store, the engine (its counters) and the rules it ran. */
    private static final class Stage2Run {
        final InMemoryEpisodeStore store;
        final CriticalEventEngine engine;
        final List<EventRule> rules;
        final String vehicleId;

        Stage2Run(InMemoryEpisodeStore store, CriticalEventEngine engine, List<EventRule> rules, String vehicleId) {
            this.store = store;
            this.engine = engine;
            this.rules = rules;
            this.vehicleId = vehicleId;
        }

        /** Alert code → notified-episode count, summed over every row with that code. */
        Map<String, Integer> notifiedByCode() {
            Map<String, Integer> byCode = new TreeMap<>();
            for (EventRule r : rules) byCode.merge(r.alertCode, store.notifiedCount(vehicleId, r.eventId), Integer::sum);
            return byCode;
        }
    }

    /**
     * Runs a fixture with the stage 1 + every stage 2 row ({@link #ce2aRuleRows}), the manifest powertrain (none →
     * unknown) and the car at the ce2a position. Processing time = record {@code timestamp}, never decreasing.
     * {@code convert}: CMS-unit fixtures go through {@link VssUnits#convert}; VSS-unit ones (ce2b) don't.
     */
    private static Stage2Run runStage2(String profile, KnownPlaceLookup places, boolean convert) throws Exception {
        JsonNode manifest = ReplayFixtures.manifest(profile);
        SignalCatalog catalog = ce2aCatalog();
        List<EventRule> rules = EngineHarness.rules(ce2aRuleRows(), catalog);
        List<JsonNode> recs = ReplayFixtures.records(profile);
        String vehicleId = recs.get(0).get("vehicleId").asText();
        String id = "ce2-" + profile + "-" + System.nanoTime();
        InMemoryEpisodeStore store = InMemoryEpisodeStore.register(id);
        HashMap<String, String> pt = new HashMap<>();
        if (manifest.has("powertrain")) pt.put(vehicleId, manifest.get("powertrain").asText());
        CriticalEventEngine engine = new CriticalEventEngine(FixedRuleSource.of(id, catalog, rules),
                InMemoryEpisodeStore.factory(id), (PowertrainLookup.Source) pt::get, places);
        org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness<String, String, String> h =
                new org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness<>(
                        new org.apache.flink.streaming.api.operators.KeyedProcessOperator<>(engine),
                        CriticalEventEngine.VEHICLE_ID, org.apache.flink.api.common.typeinfo.Types.STRING);
        VssUnits vss = VssUnits.forCatalog(catalog);
        try {
            h.open();
            long ptMs = Long.MIN_VALUE;
            for (JsonNode rec : recs) {
                ptMs = Math.max(ptMs, rec.get("timestamp").asLong());
                com.fasterxml.jackson.databind.node.ObjectNode converted =
                        (com.fasterxml.jackson.databind.node.ObjectNode) (convert ? vss.convert(rec) : rec.deepCopy());
                converted.put("lat", CE2A_CAR_LAT).put("lng", CE2A_CAR_LON);
                h.setStateTtlProcessingTime(ptMs);
                h.setProcessingTime(ptMs);
                h.processElement(converted.toString(), ptMs);
            }
        } finally {
            h.close();
        }
        return new Stage2Run(store, engine, rules, vehicleId);
    }

    private static KnownPlaceLookup placesFor(JsonNode manifest) {
        String kp = manifest.path("known_place").asText("");
        return "inside_depot".equals(kp) ? depotAt(CE2A_CAR_LAT, CE2A_CAR_LON) : depotAt(CE2A_FAR_LAT, CE2A_CAR_LON);
    }

    private static void assertCe2a(String profile) throws Exception {
        JsonNode m = ReplayFixtures.manifest(profile);
        Map<String, Integer> got = runCe2a(profile, placesFor(m));
        if (m.has("expect_once")) {
            String code = m.get("expect_once").asText();
            assertEquals(profile + ": " + code + " notified exactly once (all codes: " + got + ")",
                    1, (int) got.getOrDefault(code, 0));
        } else {
            for (JsonNode c : m.get("expect_none")) {
                assertEquals(profile + ": " + c.asText() + " must not notify (all codes: " + got + ")",
                        0, (int) got.getOrDefault(c.asText(), 0));
            }
        }
    }

    // T3.8 positives
    @Test public void ce2a_oil_pressure_lost_mqtt() throws Exception { assertCe2a("ce2a_oil_pressure_lost_mqtt"); }
    /** MQTT {@code "ignitionOn": true} reads as 1 (unit {@code bool}, RecordReader). */
    @Test public void ce2a_charging_system_failed_mqtt() throws Exception { assertCe2a("ce2a_charging_system_failed_mqtt"); }
    @Test public void ce2a_charging_system_failed_fwe() throws Exception { assertCe2a("ce2a_charging_system_failed_fwe"); }
    @Test public void ce2a_ev_battery_heating_fast_mqtt() throws Exception { assertCe2a("ce2a_ev_battery_heating_fast_mqtt"); }
    @Test public void ce2a_ev_battery_heating_fast_fwe() throws Exception { assertCe2a("ce2a_ev_battery_heating_fast_fwe"); }
    @Test public void ce2a_drive_overheat_motor_mqtt() throws Exception { assertCe2a("ce2a_drive_overheat_motor_mqtt"); }
    @Test public void ce2a_drive_overheat_motor_fwe() throws Exception { assertCe2a("ce2a_drive_overheat_motor_fwe"); }
    @Test public void ce2a_drive_overheat_transmission_mqtt() throws Exception { assertCe2a("ce2a_drive_overheat_transmission_mqtt"); }
    @Test public void ce2a_drive_overheat_transmission_fwe() throws Exception { assertCe2a("ce2a_drive_overheat_transmission_fwe"); }
    @Test public void ce2a_stranded_mqtt() throws Exception { assertCe2a("ce2a_stranded_mqtt"); }
    @Test public void ce2a_stranded_fwe() throws Exception { assertCe2a("ce2a_stranded_fwe"); }
    @Test public void ce2a_running_dry_fuel_mqtt() throws Exception { assertCe2a("ce2a_running_dry_fuel_mqtt"); }
    @Test public void ce2a_running_dry_soc_mqtt() throws Exception { assertCe2a("ce2a_running_dry_soc_mqtt"); }
    @Test public void ce2a_running_dry_soc_fwe() throws Exception { assertCe2a("ce2a_running_dry_soc_fwe"); }
    @Test public void ce2a_dead_12v_parked_fwe() throws Exception { assertCe2a("ce2a_dead_12v_parked_fwe"); }

    // T1.4 quiet near-misses
    @Test public void ce2a_quiet_hot_engine_mqtt() throws Exception { assertCe2a("ce2a_quiet_hot_engine_mqtt"); }
    @Test public void ce2a_quiet_hot_engine_fwe() throws Exception { assertCe2a("ce2a_quiet_hot_engine_fwe"); }
    @Test public void ce2a_quiet_hot_tires_steady_mqtt() throws Exception { assertCe2a("ce2a_quiet_hot_tires_steady_mqtt"); }
    @Test public void ce2a_quiet_hot_tires_steady_fwe() throws Exception { assertCe2a("ce2a_quiet_hot_tires_steady_fwe"); }
    @Test public void ce2a_quiet_cool_tire_slow_drop_mqtt() throws Exception { assertCe2a("ce2a_quiet_cool_tire_slow_drop_mqtt"); }
    @Test public void ce2a_quiet_cool_tire_slow_drop_fwe() throws Exception { assertCe2a("ce2a_quiet_cool_tire_slow_drop_fwe"); }
    @Test public void ce2a_quiet_stranded_depot_mqtt() throws Exception { assertCe2a("ce2a_quiet_stranded_depot_mqtt"); }
    @Test public void ce2a_quiet_stranded_depot_fwe() throws Exception { assertCe2a("ce2a_quiet_stranded_depot_fwe"); }
    @Test public void ce2a_quiet_12v_steady_driving_mqtt() throws Exception { assertCe2a("ce2a_quiet_12v_steady_driving_mqtt"); }
    @Test public void ce2a_quiet_12v_steady_driving_fwe() throws Exception { assertCe2a("ce2a_quiet_12v_steady_driving_fwe"); }
    @Test public void ce2a_quiet_soc_4pct_moving_mqtt() throws Exception { assertCe2a("ce2a_quiet_soc_4pct_moving_mqtt"); }
    @Test public void ce2a_quiet_soc_4pct_moving_fwe() throws Exception { assertCe2a("ce2a_quiet_soc_4pct_moving_fwe"); }
    @Test public void ce2a_quiet_12v_low_short_park_fwe() throws Exception { assertCe2a("ce2a_quiet_12v_low_short_park_fwe"); }

    /**
     * The depot quiet fixture's guard is the known-place check, not the data: with the depot moved 11 km away the
     * same stop notifies {@code EVT_STRANDED} once.
     */
    @Test
    public void ce2a_strandedDepotFixtureFiresWhenDepotIsElsewhere() throws Exception {
        for (String p : List.of("ce2a_quiet_stranded_depot_mqtt", "ce2a_quiet_stranded_depot_fwe")) {
            Map<String, Integer> got = runCe2a(p, depotAt(CE2A_FAR_LAT, CE2A_CAR_LON));
            assertEquals(p + " outside the depot: EVT_STRANDED once (" + got + ")", 1,
                    (int) got.getOrDefault("EVT_STRANDED", 0));
        }
    }

    // ── Stage 2b replay (spec 2026-12-10-critical-events-stage-2 T7.5) ─────────────────────────────────────────

    /**
     * Per alert code: notified count and the notified episode's trigger; per event: unconfirmed-trigger history writes
     * ({@link InMemoryEpisodeStore#unconfirmedCarTriggers}, one entry per write) and the triggers they account for
     * (sum of {@code countIncrement}); the engine's {@code CarTriggerStale} and {@code CarTriggerNotConfirmed}.
     */
    private static final class Ce2bResult {
        final Map<String, Integer> notified;
        final Map<String, String> trigger = new TreeMap<>();
        /** Per alert code, the notified episode's opening attributes (the last one, if several). */
        final Map<String, Map<String, Object>> attributes = new TreeMap<>();
        final Map<String, Integer> historyWrites = new TreeMap<>();
        final Map<String, Long> unconfirmed = new TreeMap<>();
        final long stale, notConfirmed;

        Ce2bResult(Stage2Run run) {
            notified = run.notifiedByCode();
            for (EventRule r : run.rules) {
                for (InMemoryEpisodeStore.Stored s : run.store.episodes(run.vehicleId, r.eventId)) {
                    if (s.notified) trigger.merge(r.alertCode, s.opened.trigger, (a, b) -> a + "," + b);
                    if (s.notified) attributes.put(r.alertCode, s.opened.attributes);
                }
            }
            for (EpisodeStore.UnconfirmedCarTrigger u : run.store.unconfirmedCarTriggers()) {
                historyWrites.merge(u.eventId, 1, Integer::sum);
                unconfirmed.merge(u.eventId, u.countIncrement, Long::sum);
            }
            stale = run.engine.carTriggerStale();
            notConfirmed = run.engine.carTriggerNotConfirmed();
            refused = run.engine.carTriggerRefused();
            unknownCampaign = run.engine.carTriggerUnknownCampaign();
            for (EventRule r : run.rules) {
                for (InMemoryEpisodeStore.Stored s : run.store.episodes(run.vehicleId, r.eventId)) {
                    episodes.add(r.eventId + "/" + s.opened.trigger + "/notified=" + s.notified + "/openedCar="
                            + s.opened.openedAtCarMs);
                }
            }
        }

        final long refused, unknownCampaign;
        final List<String> episodes = new ArrayList<>();

        @Override
        public String toString() {
            return "notified=" + notified + " trigger=" + trigger + " historyWrites=" + historyWrites
                    + " unconfirmed=" + unconfirmed + " stale=" + stale + " notConfirmed=" + notConfirmed
                    + " refused=" + refused + " unknownCampaign=" + unknownCampaign + " episodes=" + episodes;
        }
    }

    /** Runs one ce2b fixture (VSS units: fed as recorded, no {@link VssUnits#convert}). */
    private static Ce2bResult runCe2b(String profile) throws Exception {
        return new Ce2bResult(runStage2(profile, placesFor(ReplayFixtures.manifest(profile)), false));
    }

    private static Ce2bResult assertCe2b(String profile) throws Exception {
        return assertCe2b(profile, null);
    }

    /** {@code triggerToday}: non-null where the engine's trigger differs from the manifest (a T7.5 finding). */
    private static Ce2bResult assertCe2b(String profile, String triggerToday) throws Exception {
        JsonNode m = ReplayFixtures.manifest(profile);
        Ce2bResult got = runCe2b(profile);
        if (m.has("expect_once")) {
            String code = m.get("expect_once").asText();
            assertEquals(profile + ": " + code + " notified exactly once (" + got + ")",
                    1, (int) got.notified.getOrDefault(code, 0));
            assertEquals(profile + ": " + code + " trigger (" + got + ")",
                    triggerToday != null ? triggerToday : m.get("expect_trigger").asText(), got.trigger.get(code));
        }
        for (JsonNode c : m.path("expect_none")) {
            assertEquals(profile + ": " + c.asText() + " must not notify (" + got + ")",
                    0, (int) got.notified.getOrDefault(c.asText(), 0));
        }
        Iterator<Map.Entry<String, JsonNode>> it = m.path("expect_unconfirmed").fields();
        while (it.hasNext()) {
            Map.Entry<String, JsonNode> e = it.next();
            assertEquals(profile + ": " + e.getKey() + " unconfirmed history writes == " + e.getValue() + " (" + got + ")",
                    e.getValue().asInt(), (int) got.historyWrites.getOrDefault(e.getKey(), 0));
        }
        it = m.path("expect_history_writes_max").fields();
        while (it.hasNext()) {
            Map.Entry<String, JsonNode> e = it.next();
            assertTrue(profile + ": " + e.getKey() + " history writes <= " + e.getValue() + " (" + got + ")",
                    got.historyWrites.getOrDefault(e.getKey(), 0) <= e.getValue().asInt());
        }
        return got;
    }

    @Test public void ce2b_engine_stalled_moving_fwe() throws Exception { assertCe2b("ce2b_engine_stalled_moving_fwe"); }
    @Test public void ce2b_tire_blowout_fwe() throws Exception { assertCe2b("ce2b_tire_blowout_fwe"); }
    @Test public void ce2b_wheel_vibration_severe_fwe() throws Exception { assertCe2b("ce2b_wheel_vibration_severe_fwe"); }
    @Test public void ce2b_quiet_forged_sample_burst_fwe() throws Exception { assertCe2b("ce2b_quiet_forged_sample_burst_fwe"); }
    @Test public void ce2b_quiet_tire_sensor_fault_fwe() throws Exception { assertCe2b("ce2b_quiet_tire_sensor_fault_fwe"); }

    /**
     * The flood's out-of-bounds triggers (newest input sample kept after the per-sample future drop more than
     * {@link CriticalEventEngine#FRESHNESS_CUTOFF_MS} behind the receive time, or no sample kept; T7.5b: the gate reads
     * the samples, not {@code vehicleTime}) are refused before the re-check ({@code CarTriggerStale}); only the rest
     * are re-checked and counted {@code CarTriggerNotConfirmed}. The expected split is derived from the fixture's
     * records (every {@code samples} field is a rule input).
     */
    @Test
    public void ce2b_quiet_forged_trigger_flood_fwe() throws Exception {
        String p = "ce2b_quiet_forged_trigger_flood_fwe";
        Ce2bResult got = assertCe2b(p);
        long stale = 0, triggers = 0, ptMs = Long.MIN_VALUE;
        for (JsonNode rec : ReplayFixtures.records(p)) {
            ptMs = Math.max(ptMs, rec.get("timestamp").asLong());
            if (!rec.path("campaignSyncId").asText().startsWith(CriticalEventEngine.CAR_CAMPAIGN_PREFIX)) continue;
            triggers++;
            long newestKept = Long.MIN_VALUE;
            for (JsonNode field : rec.path("samples")) {
                for (JsonNode s : field) {
                    long t = s.get("t").asLong();
                    if (t - ptMs <= CriticalEventEngine.FUTURE_TOLERANCE_MS) newestKept = Math.max(newestKept, t);
                }
            }
            if (newestKept == Long.MIN_VALUE || ptMs - newestKept > CriticalEventEngine.FRESHNESS_CUTOFF_MS) stale++;
        }
        assertTrue(p + ": the flood has out-of-bounds triggers (" + stale + ")", stale > 0);
        assertEquals(p + ": CarTriggerStale (" + got + ")", stale, got.stale);
        assertEquals(p + ": CarTriggerNotConfirmed (" + got + ")", triggers - stale, got.notConfirmed);
    }

    /**
     * One marker across car and cloud: crash_stopped (car) and crash_silent (cloud) share EVT_CRASH_STOPPED.
     *
     * <p>T7.5b: the re-check runs before step 8's open/promote for the trigger's own rule, so the car's samples open
     * and notify the episode ({@code trigger: car}, with the campaign attributes); the trigger record's scalars
     * (crash_detected 1, speed 2.04) still go into the live windows and step 8 then meets the notified episode (the
     * one marker). Before T7.5b the cloud path opened it first ({@code trigger: cloud}, no campaign attributes).
     */
    @Test
    public void ce2b_crash_stopped_fwe() throws Exception {
        Ce2bResult got = assertCe2b("ce2b_crash_stopped_fwe");
        assertEquals("trigger: car (" + got + ")", CriticalEventEngine.TRIGGER_CAR, got.trigger.get("EVT_CRASH_STOPPED"));
        Map<String, Object> attrs = got.attributes.get("EVT_CRASH_STOPPED");
        assertEquals("campaignSyncId (" + attrs + ")", "cms-critical-crash_stopped", attrs.get("campaignSyncId"));
        assertEquals("carTriggerSampleCount (" + attrs + ")", 2, ((Number) attrs.get("carTriggerSampleCount")).intValue());
        assertEquals("EVT_CRASH_STOPPED summed over crash_stopped and crash_silent (" + got + ")",
                1, (int) got.notified.getOrDefault("EVT_CRASH_STOPPED", 0));
    }

    /** {@code target/critical-events-replay-results-2b.md}: one line per ce2b fixture. */
    @Test
    public void ce2bResultsMarkdown() throws Exception {
        StringBuilder sb = new StringBuilder("# Stage 2b car-trigger replay\n\n"
                + "| Fixture | Notified | Trigger | Unconfirmed | History writes | CarTriggerStale | CarTriggerNotConfirmed |\n"
                + "|---|---|---|---|---|---|---|\n");
        for (String p : CE2B_PROFILES) {
            Ce2bResult r = runCe2b(p);
            Map<String, Integer> nonZero = new TreeMap<>();
            r.notified.forEach((k, v) -> { if (v != 0) nonZero.put(k, v); });
            sb.append("| ").append(p).append(" | ").append(nonZero).append(" | ").append(r.trigger).append(" | ")
                    .append(r.unconfirmed).append(" | ").append(r.historyWrites).append(" | ").append(r.stale)
                    .append(" | ").append(r.notConfirmed).append(" |\n");
        }
        File dir = new File("target");
        dir.mkdirs();
        try (PrintWriter w = new PrintWriter(new File(dir, "critical-events-replay-results-2b.md"),
                StandardCharsets.UTF_8)) {
            w.print(sb);
        }
        assertTrue(new File(dir, "critical-events-replay-results-2b.md").length() > 0);
    }

    /** Alert codes of every stage 2 row (2a and 2b). */
    private static Set<String> stage2Codes() throws Exception {
        Set<String> codes = new TreeSet<>();
        try (java.io.InputStream in = CriticalEventReplayTest.class.getResourceAsStream(
                "/critical-events/rules/stage2-rules.vss.json")) {
            for (JsonNode n : new ObjectMapper().readTree(in)) codes.add(n.get("alert_code").asText());
        }
        return codes;
    }

    /**
     * T4.1 gap: the normal drives (every variant) and every ce2a quiet near-miss, run with stage 1 + every stage 2 row
     * (2b included): no stage 2 code notifies. A failure names the profile.
     */
    @Test
    public void stage2QuietSet_normalDrivesAndCe2aQuiet_noStage2CodeNotifies() throws Exception {
        Set<String> codes = stage2Codes();
        assertTrue("stage 2 codes include 2b", codes.contains("EVT_TIRE_BLOWOUT"));
        List<String> profiles = new ArrayList<>();
        for (String base : normalBases()) profiles.addAll(scenarioVariants(base));
        for (String p : CE2A_PROFILES) if (p.startsWith("ce2a_quiet_")) profiles.add(p);
        assertEquals("80 normal drives + 13 ce2a quiet", 93, profiles.size());
        List<String> failures = new ArrayList<>();
        for (String p : profiles) {
            JsonNode m = ReplayFixtures.manifest(p);
            Map<String, Integer> got = runStage2(p, placesFor(m), true).notifiedByCode();
            for (String c : codes) {
                int n = got.getOrDefault(c, 0);
                if (n != 0) failures.add(p + ": " + c + " notified " + n);
            }
        }
        assertTrue("stage 2 codes on the quiet set:\n" + String.join("\n", failures), failures.isEmpty());
    }

    // ── Stage 3 geofence replay (spec 2026-12-12-geofencing T5.1) ─────────────────────────────────────────────

    /*
     * Fence input carries coordinates, so it comes from the code-built FenceReplayFixtures, never from the
     * location-free critical-events/replay set (noLocationKeysInAnyRecord still guards that set). Every run loads the
     * stage 1 + 2a VSS rows (ce2aRuleRows) and the six geofence catalog rows. Missed arrival is not replayed: the
     * engine's ArrivalEvaluator is a 2b stub (spec D6, tasks Group 7).
     */

    /** How the run loads fences: no FenceSource (stage 2 engine), a loaded empty list, or the six fixture fences. */
    private enum FenceMode { NO_SOURCE, EMPTY_LIST, FENCES }

    private static final class FenceRun {
        final InMemoryEpisodeStore store;
        final String vehicleId;
        final List<EventRule> rules;

        FenceRun(InMemoryEpisodeStore store, String vehicleId, List<EventRule> rules) {
            this.store = store;
            this.vehicleId = vehicleId;
            this.rules = rules;
        }

        /** Fence subject (or vehicle_moved) → opened episodes; only non-zero entries. */
        Map<String, Integer> fenceEpisodes() {
            Map<String, Integer> out = new TreeMap<>();
            for (String gf : FenceReplayFixtures.FENCE_IDS) {
                for (String eventId : FenceReplayFixtures.FENCE_EVENT_IDS) {
                    int n = store.episodes(vehicleId, eventId + "@" + gf).size();
                    if (n > 0) out.put(eventId + "@" + gf, n);
                }
            }
            int moved = store.episodes(vehicleId, FenceReplayFixtures.MOVED).size();
            if (moved > 0) out.put(FenceReplayFixtures.MOVED, moved);
            return out;
        }

        InMemoryEpisodeStore.Stored only(String subject) {
            List<InMemoryEpisodeStore.Stored> eps = store.episodes(vehicleId, subject);
            assertEquals(subject + " episodes", 1, eps.size());
            return eps.get(0);
        }
    }

    /**
     * Replays {@code recs} (already in VSS units) through an engine with the stage 1 + 2a rows and the geofence
     * catalog rows. Processing time is the record's {@code timestamp}, never decreasing, as in {@link #runCe2a}.
     */
    private static FenceRun runFenced(String name, List<JsonNode> recs, FenceMode mode, String powertrain)
            throws Exception {
        SignalCatalog catalog = ce2aCatalog();
        List<EventRule> rules = EngineHarness.rules(ce2aRuleRows(), catalog);
        String vehicleId = recs.get(0).get("vehicleId").asText();
        String id = "fence-replay-" + name + "-" + mode + "-" + System.nanoTime();
        InMemoryEpisodeStore store = InMemoryEpisodeStore.register(id);
        FenceReplayFixtures.Scanner.RULES.put(id, FenceReplayFixtures.catalogRows());
        FenceReplayFixtures.Scanner.FENCES.put(id,
                mode == FenceMode.FENCES ? FenceReplayFixtures.fences(vehicleId) : List.of());
        com.cms.telemetry.criticalevents.geofence.FenceSource fences = mode == FenceMode.NO_SOURCE ? null
                : com.cms.telemetry.criticalevents.geofence.FenceSource.reloadingBounds("fences",
                        new FenceReplayFixtures.Scanner(id), "rules",
                com.cms.telemetry.criticalevents.geofence.FenceSource.DirectExecutor.INSTANCE);
        HashMap<String, String> pt = new HashMap<>();
        if (powertrain != null) pt.put(vehicleId, powertrain);
        CriticalEventEngine engine = new CriticalEventEngine(FixedRuleSource.of(id, catalog, rules),
                InMemoryEpisodeStore.factory(id), (PowertrainLookup.Source) pt::get,
                depotAt(CE2A_CAR_LAT, CE2A_CAR_LON), fences, null);
        org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness<String, String, String> h =
                new org.apache.flink.streaming.util.KeyedOneInputStreamOperatorTestHarness<>(
                        new org.apache.flink.streaming.api.operators.KeyedProcessOperator<>(engine),
                        CriticalEventEngine.VEHICLE_ID, org.apache.flink.api.common.typeinfo.Types.STRING);
        try {
            h.open();
            long ptMs = Long.MIN_VALUE;
            for (JsonNode rec : recs) {
                ptMs = Math.max(ptMs, rec.get("timestamp").asLong());
                h.setStateTtlProcessingTime(ptMs);
                h.setProcessingTime(ptMs);
                h.processElement(rec.toString(), ptMs);
            }
        } finally {
            h.close();
        }
        return new FenceRun(store, vehicleId, rules);
    }

    private static FenceRun runDrive(FenceReplayFixtures.Drive d) throws Exception {
        return runFenced(d.name, d.records, FenceMode.FENCES, null);
    }

    /** A replay profile in VSS units with a location added to every record by {@code where(i)}. */
    private static List<JsonNode> withLocation(String profile, java.util.function.IntFunction<double[]> where)
            throws Exception {
        VssUnits vss = VssUnits.forCatalog(ce2aCatalog());
        List<JsonNode> out = new ArrayList<>();
        int i = 0;
        for (JsonNode rec : ReplayFixtures.records(profile)) {
            com.fasterxml.jackson.databind.node.ObjectNode c =
                    (com.fasterxml.jackson.databind.node.ObjectNode) vss.convert(rec);
            double[] p = where.apply(i++);
            c.put("lat", p[0]).put("lng", p[1]);
            out.add(c);
        }
        return out;
    }

    /** Path A: west to east along lat 47.620 from lng -122.405, 0.0005 deg per record: 3.3 km south of every fence. */
    private static double[] pathNoCrossings(int i) {
        return new double[]{47.620, -122.405 + 0.0005 * i};
    }

    /** Path B: 6 records each at gf-enter's centre, south of it, gf-exit's centre, south of it, gf-speed, south. */
    private static double[] pathCrossing(int i) {
        double[][] cycle = {
            FenceReplayFixtures.ENTER_C, FenceReplayFixtures.ENTER_S, FenceReplayFixtures.EXIT_C,
            FenceReplayFixtures.EXIT_S, FenceReplayFixtures.SPEED_C, FenceReplayFixtures.SPEED_S};
        return cycle[(i / 6) % cycle.length];
    }

    private static String powertrainOf(String profile) throws Exception {
        JsonNode m = ReplayFixtures.manifest(profile);
        return m.has("powertrain") ? m.get("powertrain").asText() : null;
    }

    // Positive fixtures: each fence rule fires exactly once, at the reading the spec says, and nothing else does.

    @Test
    public void fence_enterPositive_firesOnceOnSecondInsideReading() throws Exception {
        FenceReplayFixtures.Drive d = FenceReplayFixtures.enterPositive();
        FenceRun r = runDrive(d);
        assertEquals(Map.of("critical_event.geofence_enter@gf-enter", 1), r.fenceEpisodes());
        InMemoryEpisodeStore.Stored s = r.only("critical_event.geofence_enter@gf-enter");
        assertTrue(s.notified);
        assertEquals("EVT_GEOFENCE_ENTER", s.opened.alertCode);
        assertEquals("hysteresis: opens on the 2nd inside reading (record 5)", d.carTimeOf(5), s.opened.openedAtCarMs);
    }

    @Test
    public void fence_exitPositive_firesOnceAfterColdStartInside() throws Exception {
        FenceReplayFixtures.Drive d = FenceReplayFixtures.exitPositive();
        FenceRun r = runDrive(d);
        assertEquals(Map.of("critical_event.geofence_exit@gf-exit", 1), r.fenceEpisodes());
        InMemoryEpisodeStore.Stored s = r.only("critical_event.geofence_exit@gf-exit");
        assertTrue(s.notified);
        assertEquals("EVT_GEOFENCE_EXIT", s.opened.alertCode);
        assertEquals(d.carTimeOf(5), s.opened.openedAtCarMs);
    }

    @Test
    public void fence_dwellPositive_firesOnceAtTenMinutes() throws Exception {
        FenceReplayFixtures.Drive d = FenceReplayFixtures.dwellPositive();
        FenceRun r = runDrive(d);
        assertEquals(Map.of("critical_event.geofence_dwell@gf-dwell", 1), r.fenceEpisodes());
        InMemoryEpisodeStore.Stored s = r.only("critical_event.geofence_dwell@gf-dwell");
        assertTrue(s.notified);
        assertEquals("EVT_GEOFENCE_DWELL", s.opened.alertCode);
        assertEquals("dwell opens 600 000 ms after the side became INSIDE (record 5 → 45)",
                d.carTimeOf(5) + 600_000L, s.opened.openedAtCarMs);
        assertEquals(10, ((Number) s.opened.attributes.get("minutes")).intValue());
        assertEquals("leaving clears it", Episode.Status.CLEARED, s.status);
    }

    @Test
    public void fence_speedPositive_firesOnceAndClears() throws Exception {
        FenceReplayFixtures.Drive d = FenceReplayFixtures.speedPositive();
        FenceRun r = runDrive(d);
        assertEquals(Map.of("critical_event.geofence_speed@gf-speed", 1), r.fenceEpisodes());
        InMemoryEpisodeStore.Stored s = r.only("critical_event.geofence_speed@gf-speed");
        assertTrue(s.notified);
        assertEquals("EVT_GEOFENCE_SPEEDING", s.opened.alertCode);
        assertEquals("10 s over the limit: the 2nd 80 km/h reading (record 9)", d.carTimeOf(9), s.opened.openedAtCarMs);
        assertEquals(50.0, ((Number) s.opened.attributes.get("limitKph")).doubleValue(), 0.0);
        assertEquals(Episode.Status.CLEARED, s.status);
    }

    @Test
    public void fence_activeHoursPositive_firesOnceInsideHours() throws Exception {
        FenceReplayFixtures.Drive d = FenceReplayFixtures.hoursPositive();
        FenceRun r = runDrive(d);
        assertEquals(Map.of("critical_event.geofence_enter@gf-hours", 1), r.fenceEpisodes());
        InMemoryEpisodeStore.Stored s = r.only("critical_event.geofence_enter@gf-hours");
        assertTrue(s.notified);
        assertEquals("08:00-18:00", s.opened.attributes.get("activeHours"));
        assertEquals(d.carTimeOf(5), s.opened.openedAtCarMs);
    }

    @Test
    public void fence_polygonPositive_firesOnceInsideTheL() throws Exception {
        FenceReplayFixtures.Drive d = FenceReplayFixtures.polygonPositive();
        FenceRun r = runDrive(d);
        assertEquals(Map.of("critical_event.geofence_enter@gf-poly", 1), r.fenceEpisodes());
        InMemoryEpisodeStore.Stored s = r.only("critical_event.geofence_enter@gf-poly");
        assertTrue(s.notified);
        assertEquals("L Lot", s.opened.attributes.get("fenceName"));
        assertEquals(d.carTimeOf(5), s.opened.openedAtCarMs);
    }

    @Test
    public void fence_vehicleMovedPositive_firesOnceOnTowAndClearsStationary() throws Exception {
        FenceReplayFixtures.Drive d = FenceReplayFixtures.movedPositive();
        FenceRun r = runDrive(d);
        assertEquals(Map.of("critical_event.vehicle_moved", 1), r.fenceEpisodes());
        InMemoryEpisodeStore.Stored s = r.only("critical_event.vehicle_moved");
        assertTrue(s.notified);
        assertEquals("EVT_VEHICLE_MOVED", s.opened.alertCode);
        assertEquals("moving_ignition_off", s.opened.form);
        assertEquals("60 s hold from the first tow reading (record 6 → 10)", d.carTimeOf(10), s.opened.openedAtCarMs);
        assertEquals("10 min still clears it", Episode.Status.CLEARED, s.status);
    }

    // Quiet fixtures: no fence event of any kind.

    private static void assertQuiet(FenceReplayFixtures.Drive d) throws Exception {
        assertEquals(d.name + ": no fence or vehicle_moved episode", Map.of(), runDrive(d).fenceEpisodes());
    }

    @Test public void fence_quietNormalDriveNoCrossings() throws Exception { assertQuiet(FenceReplayFixtures.normalDriveNoCrossings()); }
    @Test public void fence_quietGpsJumpIntoEnterFence() throws Exception { assertQuiet(FenceReplayFixtures.gpsJumpIntoEnterFence()); }
    @Test public void fence_quietDwellShortStay() throws Exception { assertQuiet(FenceReplayFixtures.dwellShortStay()); }
    @Test public void fence_quietSpeedAtLimit() throws Exception { assertQuiet(FenceReplayFixtures.speedAtLimit()); }
    @Test public void fence_quietOutsideActiveHours() throws Exception { assertQuiet(FenceReplayFixtures.hoursOutside()); }
    @Test public void fence_quietPolygonNotch() throws Exception { assertQuiet(FenceReplayFixtures.polygonNotch()); }
    @Test public void fence_quietVehicleParkedJitter() throws Exception { assertQuiet(FenceReplayFixtures.parkedJitter()); }

    /** Stage 1's quiet set (normal drives, gradual leak; all variants) on path A with every fence loaded. */
    @Test
    public void fence_stage1QuietFixturesOpenNoFenceEvent() throws Exception {
        List<String> failures = new ArrayList<>();
        for (String base : gradualAndNormalBases()) {
            for (String p : scenarioVariants(base)) {
                FenceRun r = runFenced(p, withLocation(p, CriticalEventReplayTest::pathNoCrossings),
                        FenceMode.FENCES, powertrainOf(p));
                if (!r.fenceEpisodes().isEmpty()) failures.add(p + ": " + r.fenceEpisodes());
            }
        }
        assertTrue("fence episodes on stage 1 quiet fixtures:\n" + String.join("\n", failures), failures.isEmpty());
    }

    /** Stage 2a's quiet near-misses at their fixed position (the ce2a convention) with every fence loaded. */
    @Test
    public void fence_stage2QuietFixturesOpenNoFenceEvent() throws Exception {
        List<String> failures = new ArrayList<>();
        int n = 0;
        for (String p : CE2A_PROFILES) {
            if (!p.startsWith("ce2a_quiet_")) continue;
            n++;
            FenceRun r = runFenced(p, withLocation(p, i -> new double[]{CE2A_CAR_LAT, CE2A_CAR_LON}),
                    FenceMode.FENCES, powertrainOf(p));
            if (!r.fenceEpisodes().isEmpty()) failures.add(p + ": " + r.fenceEpisodes());
        }
        assertEquals("13 stage 2a quiet fixtures", 13, n);
        assertTrue("fence episodes on stage 2a quiet fixtures:\n" + String.join("\n", failures), failures.isEmpty());
    }

    private static final ObjectMapper CANONICAL = new ObjectMapper()
            .setVisibility(com.fasterxml.jackson.annotation.PropertyAccessor.ALL,
                    com.fasterxml.jackson.annotation.JsonAutoDetect.Visibility.NONE)
            .setVisibility(com.fasterxml.jackson.annotation.PropertyAccessor.FIELD,
                    com.fasterxml.jackson.annotation.JsonAutoDetect.Visibility.ANY)
            .configure(com.fasterxml.jackson.databind.SerializationFeature.ORDER_MAP_ENTRIES_BY_KEYS, true)
            .configure(com.fasterxml.jackson.databind.SerializationFeature.FAIL_ON_EMPTY_BEANS, false)
            .configure(com.fasterxml.jackson.databind.MapperFeature.SORT_PROPERTIES_ALPHABETICALLY, true);

    /** Every non-fence episode (canonical JSON + lifecycle) and coverage write of the run, in write order. */
    private static List<String> nonFenceOutput(FenceRun r) throws Exception {
        Set<String> ids = new TreeSet<>();
        for (EventRule rule : r.rules) ids.add(rule.eventId);
        List<String> out = new ArrayList<>();
        for (String eventId : ids) {
            for (InMemoryEpisodeStore.Stored s : r.store.episodes(r.vehicleId, eventId)) {
                out.add("EP " + CANONICAL.writeValueAsString(s.opened) + " notified=" + s.notified + " at="
                        + s.notifiedAtMs + " status=" + s.status + " closedCar=" + s.closedAtCarMs + " closed="
                        + s.closedAtMs);
            }
        }
        for (EpisodeStore.CoverageItem c : r.store.coverageWrites()) {
            if (ids.contains(c.eventId)) out.add("COV " + CANONICAL.writeValueAsString(c));
        }
        return out;
    }

    /** Java-serialized bytes of every non-fence {@link Episode}, in the order {@link #nonFenceOutput} lists them. */
    private static List<byte[]> nonFenceEpisodeBytes(FenceRun r) throws Exception {
        Set<String> ids = new TreeSet<>();
        for (EventRule rule : r.rules) ids.add(rule.eventId);
        List<byte[]> out = new ArrayList<>();
        for (String eventId : ids) {
            for (InMemoryEpisodeStore.Stored s : r.store.episodes(r.vehicleId, eventId)) {
                out.add(org.apache.flink.util.InstantiationUtil.serializeObject(s.opened));
            }
        }
        return out;
    }

    /**
     * Every replay profile, on path B (crossing gf-enter, gf-exit and gf-speed every 6 records), run three ways: no
     * FenceSource, a loaded empty fence list, the six fences. Non-fence episodes (serialized bytes and canonical JSON
     * with lifecycle) and non-fence coverage writes are identical across the three. The fenced runs must open fence
     * episodes, or the comparison proves nothing.
     */
    @Test
    public void fence_nonFenceEpisodesIdenticalWithAndWithoutFences() throws Exception {
        List<String> failures = new ArrayList<>();
        int fenceEpisodes = 0, nonFenceEpisodes = 0;
        for (String p : ReplayFixtures.profiles()) {
            List<JsonNode> recs = withLocation(p, CriticalEventReplayTest::pathCrossing);
            String pt = powertrainOf(p);
            FenceRun none = runFenced(p, recs, FenceMode.NO_SOURCE, pt);
            FenceRun empty = runFenced(p, recs, FenceMode.EMPTY_LIST, pt);
            FenceRun fenced = runFenced(p, recs, FenceMode.FENCES, pt);
            for (int v : fenced.fenceEpisodes().values()) fenceEpisodes += v;
            List<String> base = nonFenceOutput(none);
            nonFenceEpisodes += base.stream().filter(x -> x.startsWith("EP ")).count();
            if (!base.equals(nonFenceOutput(empty))) failures.add(p + ": empty fence list differs");
            if (!base.equals(nonFenceOutput(fenced))) failures.add(p + ": six fences differ");
            List<byte[]> b0 = nonFenceEpisodeBytes(none);
            for (FenceRun other : List.of(empty, fenced)) {
                List<byte[]> b1 = nonFenceEpisodeBytes(other);
                boolean same = b0.size() == b1.size();
                for (int i = 0; same && i < b0.size(); i++) same = Arrays.equals(b0.get(i), b1.get(i));
                if (!same) failures.add(p + ": serialized episode bytes differ (" + (other == empty ? "empty" : "six")
                        + " fences)");
            }
        }
        assertTrue("non-fence output changed by fences:\n" + String.join("\n", failures), failures.isEmpty());
        assertTrue("the fenced runs opened fence episodes (" + fenceEpisodes + ")", fenceEpisodes > 0);
        assertTrue("the replay set opened non-fence episodes (" + nonFenceEpisodes + ")", nonFenceEpisodes > 0);
    }

    /** The code-built fixtures carry coordinates and are not part of the location-free replay set. */
    @Test
    public void fence_fixturesAreCodeBuiltAndOutsideTheReplaySet() throws Exception {
        List<String> profiles = ReplayFixtures.profiles();
        for (FenceReplayFixtures.Drive d : List.of(FenceReplayFixtures.enterPositive(),
                FenceReplayFixtures.normalDriveNoCrossings(), FenceReplayFixtures.movedPositive())) {
            assertFalse(d.name + " is not a file in critical-events/replay", profiles.contains(d.name));
            assertTrue(d.name + " carries lat", d.records.get(0).has("lat"));
        }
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
