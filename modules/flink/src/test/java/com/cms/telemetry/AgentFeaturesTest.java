// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry;

import org.apache.flink.api.java.utils.ParameterTool;
import org.junit.Test;

import java.util.HashMap;
import java.util.Map;

import static org.junit.Assert.*;

/**
 * Tests for {@link AgentFeatures#fromParams} (T5.1b).
 *
 * <p>Mutant M3: "false" parsed as on — the {@code falseValues_allOff} test catches it.
 */
public class AgentFeaturesTest {

    private static ParameterTool paramsOf(Map<String, String> m) {
        return ParameterTool.fromMap(m);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 1. All properties missing → all features off, spec D12 default caps
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void allMissing_allOff_defaultCaps() {
        AgentFeatures f = AgentFeatures.fromParams(paramsOf(new HashMap<>()));
        assertFalse(f.customFunctionExamples);
        assertFalse(f.namedSignalInterface);
        assertFalse(f.storeAndForward);
        assertEquals(104_857_600L, f.maxPartitionBytes);
        assertEquals(524_288_000L, f.maxCarBytes);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 2. All features set to "true" → all on
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void trueValues_allOn() {
        Map<String, String> m = new HashMap<>();
        m.put("fwe.feature.custom_function_examples", "true");
        m.put("fwe.feature.named_signal_interface",   "true");
        m.put("fwe.feature.store_and_forward",        "true");
        AgentFeatures f = AgentFeatures.fromParams(paramsOf(m));
        assertTrue(f.customFunctionExamples);
        assertTrue(f.namedSignalInterface);
        assertTrue(f.storeAndForward);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 3. M3-catching: "false" must NOT be treated as on
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void falseValues_allOff() {
        Map<String, String> m = new HashMap<>();
        m.put("fwe.feature.custom_function_examples", "false");
        m.put("fwe.feature.named_signal_interface",   "false");
        m.put("fwe.feature.store_and_forward",        "false");
        AgentFeatures f = AgentFeatures.fromParams(paramsOf(m));
        // M3 MUTANT: if "false" is parsed as on, all three would be true → test fails ✓
        assertFalse("\"false\" must be off, not on", f.customFunctionExamples);
        assertFalse("\"false\" must be off, not on", f.namedSignalInterface);
        assertFalse("\"false\" must be off, not on", f.storeAndForward);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 4. Custom byte caps are applied
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void customByteCaps_applied() {
        Map<String, String> m = new HashMap<>();
        m.put("fwe.snf.max_partition_bytes", "12345678");
        m.put("fwe.snf.max_car_bytes",       "98765432");
        AgentFeatures f = AgentFeatures.fromParams(paramsOf(m));
        assertEquals(12345678L, f.maxPartitionBytes);
        assertEquals(98765432L, f.maxCarBytes);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 5. Only partition bytes set → car bytes defaults
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void onlyPartitionBytesSet_carBytesDefault() {
        Map<String, String> m = new HashMap<>();
        m.put("fwe.snf.max_partition_bytes", "5000000");
        AgentFeatures f = AgentFeatures.fromParams(paramsOf(m));
        assertEquals(5_000_000L, f.maxPartitionBytes);
        assertEquals(524_288_000L, f.maxCarBytes);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 6. Non-numeric partition bytes → NumberFormatException at startup
    // ─────────────────────────────────────────────────────────────────────────

    @Test(expected = NumberFormatException.class)
    public void nonNumericPartitionBytes_throwsAtStartup() {
        Map<String, String> m = new HashMap<>();
        m.put("fwe.snf.max_partition_bytes", "not-a-number");
        AgentFeatures.fromParams(paramsOf(m));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 7. Non-numeric car bytes → NumberFormatException at startup
    // ─────────────────────────────────────────────────────────────────────────

    @Test(expected = NumberFormatException.class)
    public void nonNumericCarBytes_throwsAtStartup() {
        Map<String, String> m = new HashMap<>();
        m.put("fwe.snf.max_car_bytes", "not-a-number");
        AgentFeatures.fromParams(paramsOf(m));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 8. Neither "True" nor "1" is accepted — only exact "true"
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void nonExactTrue_treatedAsOff() {
        Map<String, String> m = new HashMap<>();
        m.put("fwe.feature.store_and_forward", "True");   // capital T
        AgentFeatures f = AgentFeatures.fromParams(paramsOf(m));
        assertFalse("\"True\" (capital T) is not exactly \"true\"", f.storeAndForward);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // TT.2: maxTimeToLiveSeconds defaults
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void threeArgConstructor_defaultTtlCap() {
        // M6-catch: 3-arg default changed to 2_592_001 → this test fails
        AgentFeatures f = new AgentFeatures(false, false, true);
        assertEquals("3-arg ctor must default maxTimeToLiveSeconds to 2_592_000",
                2_592_000L, f.maxTimeToLiveSeconds);
    }

    @Test
    public void fiveArgConstructor_defaultTtlCap() {
        AgentFeatures f = new AgentFeatures(false, false, true, 1_000L, 2_000L);
        assertEquals("5-arg ctor must default maxTimeToLiveSeconds to 2_592_000",
                2_592_000L, f.maxTimeToLiveSeconds);
    }

    @Test
    public void sixArgConstructor_explicitTtlCap() {
        AgentFeatures f = new AgentFeatures(false, false, true, 1_000L, 2_000L, 3_600L);
        assertEquals(3_600L, f.maxTimeToLiveSeconds);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // TT.2: fromParams TTL property handling
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void fromParams_ttlPresent_parsed() {
        // M5-catch: fromParams ignores property → returns 0 or default → test fails
        Map<String, String> m = new HashMap<>();
        m.put("fwe.snf.max_time_to_live_seconds", "7200");
        AgentFeatures f = AgentFeatures.fromParams(paramsOf(m));
        assertEquals("present TTL property must be parsed", 7_200L, f.maxTimeToLiveSeconds);
    }

    @Test
    public void fromParams_ttlMissing_zeroFailClosed() {
        // M5-catch: if missing returns non-zero, any TTL would be accepted → test fails
        AgentFeatures f = AgentFeatures.fromParams(paramsOf(new HashMap<>()));
        assertEquals("missing TTL property must give 0 (fail closed)", 0L, f.maxTimeToLiveSeconds);
    }

    @Test(expected = NumberFormatException.class)
    public void fromParams_ttlNonNumeric_throwsAtStartup() {
        Map<String, String> m = new HashMap<>();
        m.put("fwe.snf.max_time_to_live_seconds", "not-a-number");
        AgentFeatures.fromParams(paramsOf(m));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // TT.2: parity test — 3-arg defaults match fwe_agent.json
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void threeArgDefaults_matchFweAgentJson() throws Exception {
        // Path relative to modules/flink: ../../services/data_processing/lambda/fwe_agent.json
        java.io.File jsonFile = new java.io.File(
                "../../services/data_processing/lambda/fwe_agent.json");
        assertTrue("fwe_agent.json not found at: " + jsonFile.getAbsolutePath(),
                jsonFile.exists());

        com.fasterxml.jackson.databind.ObjectMapper mapper =
                new com.fasterxml.jackson.databind.ObjectMapper();
        com.fasterxml.jackson.databind.JsonNode root = mapper.readTree(jsonFile);
        com.fasterxml.jackson.databind.JsonNode snf = root.get("store_and_forward");

        long jsonMaxPartitionBytes     = snf.get("max_partition_bytes").longValue();
        long jsonMaxCarBytes           = snf.get("max_car_bytes").longValue();
        long jsonMaxTimeToLiveSeconds  = snf.get("max_time_to_live_seconds").longValue();

        AgentFeatures defaults = new AgentFeatures(false, false, false);

        assertEquals("3-arg maxPartitionBytes must match fwe_agent.json",
                jsonMaxPartitionBytes, defaults.maxPartitionBytes);
        assertEquals("3-arg maxCarBytes must match fwe_agent.json",
                jsonMaxCarBytes, defaults.maxCarBytes);
        assertEquals("3-arg maxTimeToLiveSeconds must match fwe_agent.json",
                jsonMaxTimeToLiveSeconds, defaults.maxTimeToLiveSeconds);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // T8.3: sampleBufferCap — fromParams and DEFAULT_SAMPLE_BUFFER_CAP parity
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void fromParams_sampleBufferCap_present_parsed() {
        // T8.3 Mutant catch: if property is ignored, 7 would not be returned → test fails
        Map<String, String> m = new HashMap<>();
        m.put("fwe.sample_buffer_cap", "7");
        AgentFeatures f = AgentFeatures.fromParams(paramsOf(m));
        assertEquals("present fwe.sample_buffer_cap property must be parsed", 7, f.sampleBufferCap);
    }

    @Test
    public void fromParams_sampleBufferCap_missing_givesDefault() {
        // T8.3 Mutant catch: if missing returns 0 or some other non-DEFAULT, test fails
        AgentFeatures f = AgentFeatures.fromParams(paramsOf(new HashMap<>()));
        assertEquals("missing fwe.sample_buffer_cap must give DEFAULT_SAMPLE_BUFFER_CAP",
                AgentFeatures.DEFAULT_SAMPLE_BUFFER_CAP, f.sampleBufferCap);
    }

    @Test(expected = NumberFormatException.class)
    public void fromParams_sampleBufferCap_nonNumeric_throwsAtStartup() {
        Map<String, String> m = new HashMap<>();
        m.put("fwe.sample_buffer_cap", "not-a-number");
        AgentFeatures.fromParams(paramsOf(m));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Stage-4 feature flags (spec 2026-12-02-fwe-edge-interfaces D3–D5, D9)
    // JM1 catch: "fwe.feature.someip_collectionX" typo → someipCollection stays false → trueValues_s4_allOn fails ✓
    // JM2 catch: "fwe.feature.condition_based_fetchX" typo → conditionBasedFetch stays false → trueValues_s4_allOn fails ✓
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void trueValues_s4_allOn() {
        Map<String, String> m = new HashMap<>();
        m.put("fwe.feature.obd_pids",              "true");
        m.put("fwe.feature.someip_collection",     "true");
        m.put("fwe.feature.uds_dtc_fetch",         "true");
        m.put("fwe.feature.condition_based_fetch", "true");
        m.put("fwe.feature.include_active_dtcs",   "true");
        AgentFeatures f = AgentFeatures.fromParams(paramsOf(m));
        // JM1: someip_collectionX → f.someipCollection == false → assertion fails ✓
        // JM2: condition_based_fetchX → f.conditionBasedFetch == false → assertion fails ✓
        assertTrue("obd_pids key must turn obdPids on",                   f.obdPids);
        assertTrue("someip_collection key must turn someipCollection on", f.someipCollection);
        assertTrue("uds_dtc_fetch key must turn udsDtcFetch on",          f.udsDtcFetch);
        assertTrue("condition_based_fetch key must turn conditionBasedFetch on", f.conditionBasedFetch);
        assertTrue("include_active_dtcs key must turn includeActiveDtcs on",    f.includeActiveDtcs);
    }

    @Test
    public void falseValues_s4_allOff() {
        Map<String, String> m = new HashMap<>();
        m.put("fwe.feature.obd_pids",              "false");
        m.put("fwe.feature.someip_collection",     "false");
        m.put("fwe.feature.uds_dtc_fetch",         "false");
        m.put("fwe.feature.condition_based_fetch", "false");
        m.put("fwe.feature.include_active_dtcs",   "false");
        AgentFeatures f = AgentFeatures.fromParams(paramsOf(m));
        assertFalse("\"false\" obd_pids must be off",              f.obdPids);
        assertFalse("\"false\" someip_collection must be off",     f.someipCollection);
        assertFalse("\"false\" uds_dtc_fetch must be off",         f.udsDtcFetch);
        assertFalse("\"false\" condition_based_fetch must be off", f.conditionBasedFetch);
        assertFalse("\"false\" include_active_dtcs must be off",   f.includeActiveDtcs);
    }

    @Test
    public void absentValues_s4_allOff() {
        // All five stage-4 keys absent → all five fields default off.
        AgentFeatures f = AgentFeatures.fromParams(paramsOf(new HashMap<>()));
        assertFalse("absent obd_pids must default off",              f.obdPids);
        assertFalse("absent someip_collection must default off",     f.someipCollection);
        assertFalse("absent uds_dtc_fetch must default off",         f.udsDtcFetch);
        assertFalse("absent condition_based_fetch must default off", f.conditionBasedFetch);
        assertFalse("absent include_active_dtcs must default off",   f.includeActiveDtcs);
    }

    @Test
    public void defaultConstant_matchesFweCollectionProfilesYaml() throws Exception {
        // Cross-language parity: DEFAULT_SAMPLE_BUFFER_CAP must equal
        // limits.cms_sample_buffer_cap in fwe_collection_profiles.yaml.
        // T8.3 Mutant catch: if DEFAULT is changed without updating YAML (or vice versa),
        // the validator and the estimator would use different caps → test fails.
        java.io.File yamlFile = new java.io.File(
                "../../deployment/config/fwe_collection_profiles.yaml");
        assertTrue("fwe_collection_profiles.yaml not found at: " + yamlFile.getAbsolutePath(),
                yamlFile.exists());

        // Parse the YAML manually — avoid a YAML library dependency by extracting the
        // "cms_sample_buffer_cap: <N>" line with a regex.
        String content = new String(java.nio.file.Files.readAllBytes(yamlFile.toPath()),
                java.nio.charset.StandardCharsets.UTF_8);
        java.util.regex.Matcher matcher = java.util.regex.Pattern
                .compile("cms_sample_buffer_cap:\\s*(\\d+)")
                .matcher(content);
        assertTrue("cms_sample_buffer_cap key not found in fwe_collection_profiles.yaml",
                matcher.find());
        int yamlCap = Integer.parseInt(matcher.group(1));

        assertEquals(
                "AgentFeatures.DEFAULT_SAMPLE_BUFFER_CAP must equal "
                + "limits.cms_sample_buffer_cap in fwe_collection_profiles.yaml",
                yamlCap, AgentFeatures.DEFAULT_SAMPLE_BUFFER_CAP);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // python_custom_functions (spec 2026-12-23-fwe-python-custom-functions D4)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void pythonCustomFunctions_onlyExactTrueIsOn() {
        assertFalse("missing must be off",
                AgentFeatures.fromParams(paramsOf(new HashMap<>())).pythonCustomFunctions);
        for (String v : new String[]{"false", "TRUE", "1", ""}) {
            Map<String, String> m = new HashMap<>();
            m.put("fwe.feature.python_custom_functions", v);
            assertFalse("'" + v + "' must be off", AgentFeatures.fromParams(paramsOf(m)).pythonCustomFunctions);
        }
        Map<String, String> on = new HashMap<>();
        on.put("fwe.feature.python_custom_functions", "true");
        AgentFeatures f = AgentFeatures.fromParams(paramsOf(on));
        assertTrue(f.pythonCustomFunctions);
        // python on does not switch custom_function_examples on
        assertFalse(f.customFunctionExamples);
    }

    @Test
    public void pythonCustomFunctions_offInExistingConstructorsAndBaselines() {
        assertFalse(new AgentFeatures(true, true, true).pythonCustomFunctions);
        assertFalse(new AgentFeatures(true, true, true, 1L, 2L, 3L, 4,
                true, true, true, true, true).pythonCustomFunctions);
        assertFalse(AgentFeatures.ALL_OFF.pythonCustomFunctions);
        assertFalse(AgentFeatures.CMS_BASELINE.pythonCustomFunctions);
        assertTrue(new AgentFeatures(false, false, false, 1L, 2L, 3L, 4,
                false, false, false, false, false, true).pythonCustomFunctions);
    }
}
