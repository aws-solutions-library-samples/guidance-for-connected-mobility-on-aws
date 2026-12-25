package com.cms.fwelakewriter;

import org.junit.jupiter.api.Test;

import java.util.Properties;

import static org.junit.jupiter.api.Assertions.*;

/**
 * Unit tests for {@link FweSampleLakeWriter.Settings}: fail-fast validation of every
 * required property key.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T7.1c ("Settings class that fails fast
 * on a missing or invalid key")
 *
 * <p>Mutation log (testing.md § "Mutation testing at the green boundary"):
 * <pre>
 * M-SETTINGS-MISSING (remove null/blank check for bootstrap.servers):
 *   Change: req() returns empty string instead of throwing when property is absent
 *   → test_missing_bootstrap_servers_throws FAIL ✓ caught
 *     (no exception thrown; test fails)
 *
 * M-SETTINGS-RANGE (remove range check for plausibility.max.age.seconds):
 *   Change: reqLong() skips the range guard
 *   → test_plausibility_age_zero_throws FAIL ✓ caught
 *     (0 is accepted; test fails expecting exception)
 *
 * Both mutations were applied and confirmed to break the respective tests.
 * </pre>
 */
class SettingsTest {

    // ── Helper ────────────────────────────────────────────────────────────────

    /** Returns a Properties with all required keys present and valid. */
    private static Properties valid() {
        Properties p = new Properties();
        p.setProperty("bootstrap.servers",             "b-1.msk.example.com:9092");
        p.setProperty("security.protocol",             "SASL_SSL");
        p.setProperty("sasl.mechanism",                "AWS_MSK_IAM");
        p.setProperty("sasl.jaas.config",
                "software.amazon.msk.auth.iam.IAMLoginModule required;");
        p.setProperty("sasl.client.callback.handler.class",
                "software.amazon.msk.auth.iam.IAMClientCallbackHandler");
        p.setProperty("input.topic",                   "fw-telemetry-raw");
        p.setProperty("group.id",                      "fwe-sample-lake-writer");
        p.setProperty("glue.database",                 "cms_staging_fwe_lake");
        p.setProperty("warehouse",                     "s3://bucket/warehouse");
        p.setProperty("decoder.table",                 "cms-staging-decoder-manifest");
        p.setProperty("vehicles.table",                "cms-staging-vehicles");
        p.setProperty("location.prefixes",             "Vehicle.CurrentLocation.,Vehicle.Fleet.Geofence.Center.");
        p.setProperty("location.signal.ids",           "219,220,233,234");
        p.setProperty("plausibility.max.age.seconds",  "604800");   // 7 days
        p.setProperty("plausibility.max.ahead.seconds","300");      // 5 min
        return p;
    }

    private static Properties without(String key) {
        Properties p = valid();
        p.remove(key);
        return p;
    }

    // ── Missing key tests ──────────────────────────────────────────────────────

    @Test
    void test_missing_bootstrap_servers_throws() {
        // Mutation M-SETTINGS-MISSING: without the null/blank check, no exception is thrown.
        IllegalArgumentException ex = assertThrows(IllegalArgumentException.class,
                () -> new FweSampleLakeWriter.Settings(without("bootstrap.servers")));
        assertTrue(ex.getMessage().contains("bootstrap.servers"), ex.getMessage());
    }

    // ── F11.2: SASL/security keys required ────────────────────────────────────

    @Test
    void test_missing_security_protocol_throws() {
        IllegalArgumentException ex = assertThrows(IllegalArgumentException.class,
                () -> new FweSampleLakeWriter.Settings(without("security.protocol")));
        assertTrue(ex.getMessage().contains("security.protocol"), ex.getMessage());
    }

    @Test
    void test_missing_sasl_mechanism_throws() {
        IllegalArgumentException ex = assertThrows(IllegalArgumentException.class,
                () -> new FweSampleLakeWriter.Settings(without("sasl.mechanism")));
        assertTrue(ex.getMessage().contains("sasl.mechanism"), ex.getMessage());
    }

    @Test
    void test_missing_sasl_jaas_config_throws() {
        IllegalArgumentException ex = assertThrows(IllegalArgumentException.class,
                () -> new FweSampleLakeWriter.Settings(without("sasl.jaas.config")));
        assertTrue(ex.getMessage().contains("sasl.jaas.config"), ex.getMessage());
    }

    @Test
    void test_missing_sasl_client_callback_handler_class_throws() {
        IllegalArgumentException ex = assertThrows(IllegalArgumentException.class,
                () -> new FweSampleLakeWriter.Settings(without("sasl.client.callback.handler.class")));
        assertTrue(ex.getMessage().contains("sasl.client.callback.handler.class"), ex.getMessage());
    }

    @Test
    void test_missing_input_topic_throws() {
        IllegalArgumentException ex = assertThrows(IllegalArgumentException.class,
                () -> new FweSampleLakeWriter.Settings(without("input.topic")));
        assertTrue(ex.getMessage().contains("input.topic"), ex.getMessage());
    }

    @Test
    void test_missing_group_id_throws() {
        IllegalArgumentException ex = assertThrows(IllegalArgumentException.class,
                () -> new FweSampleLakeWriter.Settings(without("group.id")));
        assertTrue(ex.getMessage().contains("group.id"), ex.getMessage());
    }

    @Test
    void test_missing_glue_database_throws() {
        IllegalArgumentException ex = assertThrows(IllegalArgumentException.class,
                () -> new FweSampleLakeWriter.Settings(without("glue.database")));
        assertTrue(ex.getMessage().contains("glue.database"), ex.getMessage());
    }

    @Test
    void test_missing_warehouse_throws() {
        IllegalArgumentException ex = assertThrows(IllegalArgumentException.class,
                () -> new FweSampleLakeWriter.Settings(without("warehouse")));
        assertTrue(ex.getMessage().contains("warehouse"), ex.getMessage());
    }

    @Test
    void test_missing_decoder_table_throws() {
        IllegalArgumentException ex = assertThrows(IllegalArgumentException.class,
                () -> new FweSampleLakeWriter.Settings(without("decoder.table")));
        assertTrue(ex.getMessage().contains("decoder.table"), ex.getMessage());
    }

    @Test
    void test_missing_vehicles_table_throws() {
        IllegalArgumentException ex = assertThrows(IllegalArgumentException.class,
                () -> new FweSampleLakeWriter.Settings(without("vehicles.table")));
        assertTrue(ex.getMessage().contains("vehicles.table"), ex.getMessage());
    }

    @Test
    void test_missing_location_prefixes_throws() {
        IllegalArgumentException ex = assertThrows(IllegalArgumentException.class,
                () -> new FweSampleLakeWriter.Settings(without("location.prefixes")));
        assertTrue(ex.getMessage().contains("location.prefixes"), ex.getMessage());
    }

    @Test
    void test_empty_location_prefixes_throws() {
        Properties p = valid();
        p.setProperty("location.prefixes", "   ");  // blank after split
        IllegalArgumentException ex = assertThrows(IllegalArgumentException.class,
                () -> new FweSampleLakeWriter.Settings(p));
        assertTrue(ex.getMessage().contains("location.prefixes"), ex.getMessage());
    }

    @Test
    void test_missing_plausibility_age_throws() {
        IllegalArgumentException ex = assertThrows(IllegalArgumentException.class,
                () -> new FweSampleLakeWriter.Settings(without("plausibility.max.age.seconds")));
        assertTrue(ex.getMessage().contains("plausibility.max.age.seconds"), ex.getMessage());
    }

    @Test
    void test_missing_plausibility_ahead_throws() {
        IllegalArgumentException ex = assertThrows(IllegalArgumentException.class,
                () -> new FweSampleLakeWriter.Settings(without("plausibility.max.ahead.seconds")));
        assertTrue(ex.getMessage().contains("plausibility.max.ahead.seconds"), ex.getMessage());
    }

    // ── Invalid value tests ────────────────────────────────────────────────────

    @Test
    void test_non_numeric_plausibility_age_throws() {
        Properties p = valid();
        p.setProperty("plausibility.max.age.seconds", "not-a-number");
        IllegalArgumentException ex = assertThrows(IllegalArgumentException.class,
                () -> new FweSampleLakeWriter.Settings(p));
        assertTrue(ex.getMessage().contains("plausibility.max.age.seconds"), ex.getMessage());
    }

    @Test
    void test_plausibility_age_zero_throws() {
        // Mutation M-SETTINGS-RANGE: without the range check, 0 is accepted.
        Properties p = valid();
        p.setProperty("plausibility.max.age.seconds", "0");
        IllegalArgumentException ex = assertThrows(IllegalArgumentException.class,
                () -> new FweSampleLakeWriter.Settings(p));
        assertTrue(ex.getMessage().contains("plausibility.max.age.seconds"), ex.getMessage());
    }

    @Test
    void test_plausibility_age_over_limit_throws() {
        Properties p = valid();
        // MAX_AGE_SECONDS_LIMIT = 63_072_000; one more should fail
        p.setProperty("plausibility.max.age.seconds",
                String.valueOf(Plausibility.MAX_AGE_SECONDS_LIMIT + 1));
        assertThrows(IllegalArgumentException.class,
                () -> new FweSampleLakeWriter.Settings(p));
    }

    @Test
    void test_plausibility_ahead_over_limit_throws() {
        Properties p = valid();
        p.setProperty("plausibility.max.ahead.seconds",
                String.valueOf(Plausibility.MAX_AHEAD_SECONDS_LIMIT + 1));
        assertThrows(IllegalArgumentException.class,
                () -> new FweSampleLakeWriter.Settings(p));
    }

    @Test
    void test_plausibility_ahead_zero_throws() {
        Properties p = valid();
        p.setProperty("plausibility.max.ahead.seconds", "0");
        assertThrows(IllegalArgumentException.class,
                () -> new FweSampleLakeWriter.Settings(p));
    }

    // ── Happy-path tests ────────────────────────────────────────────────────────

    @Test
    void test_valid_settings_created_correctly() {
        FweSampleLakeWriter.Settings s = new FweSampleLakeWriter.Settings(valid());
        assertEquals("b-1.msk.example.com:9092", s.bootstrapServers);
        assertEquals("fw-telemetry-raw",          s.inputTopic);
        assertEquals("fwe-sample-lake-writer",     s.groupId);
        assertEquals("cms_staging_fwe_lake",       s.glueDatabase);
        assertEquals("s3://bucket/warehouse",      s.warehouse);
        assertEquals("cms-staging-decoder-manifest", s.decoderTable);
        assertEquals("cms-staging-vehicles",       s.vehiclesTable);
        assertEquals(2,                            s.locationPrefixes.size());
        assertEquals("Vehicle.CurrentLocation.",   s.locationPrefixes.get(0));
        assertEquals(604_800L,                     s.plausibilityMaxAgeSec);
        assertEquals(300L,                         s.plausibilityMaxAheadSec);
        assertEquals(4,                            s.locationSignalIds.size());
        assertTrue(s.locationSignalIds.containsAll(java.util.Set.of(219, 220, 233, 234)),
                "locationSignalIds must contain {219, 220, 233, 234}");
    }

    @Test
    void test_sasl_keys_forwarded_to_kafka_properties() {
        FweSampleLakeWriter.Settings s = new FweSampleLakeWriter.Settings(valid());
        assertEquals("AWS_MSK_IAM",  s.kafkaProperties.getProperty("sasl.mechanism"));
        assertEquals("SASL_SSL",     s.kafkaProperties.getProperty("security.protocol"));
        assertEquals("b-1.msk.example.com:9092",
                s.kafkaProperties.getProperty("bootstrap.servers"));
        assertNotNull(s.kafkaProperties.getProperty("sasl.jaas.config"),
                "sasl.jaas.config must be forwarded");
        assertNotNull(s.kafkaProperties.getProperty("sasl.client.callback.handler.class"),
                "sasl.client.callback.handler.class must be forwarded");
    }

    @Test
    void test_location_prefixes_trimmed_on_whitespace() {
        Properties p = valid();
        p.setProperty("location.prefixes", " Vehicle.CurrentLocation. , Vehicle.Fleet.Geofence.Center. ");
        FweSampleLakeWriter.Settings s = new FweSampleLakeWriter.Settings(p);
        assertEquals("Vehicle.CurrentLocation.",        s.locationPrefixes.get(0));
        assertEquals("Vehicle.Fleet.Geofence.Center.",  s.locationPrefixes.get(1));
    }

    @Test
    void test_plausibility_max_values_accepted() {
        Properties p = valid();
        p.setProperty("plausibility.max.age.seconds",
                String.valueOf(Plausibility.MAX_AGE_SECONDS_LIMIT));
        p.setProperty("plausibility.max.ahead.seconds",
                String.valueOf(Plausibility.MAX_AHEAD_SECONDS_LIMIT));
        assertDoesNotThrow(() -> new FweSampleLakeWriter.Settings(p));
    }

    // ── location.signal.ids (optional property, spec D8) ─────────────────────

    /**
     * When {@code location.signal.ids} is present as a comma-separated integer list,
     * Settings must parse it into an immutable Set.
     */
    @Test
    void test_settings_loads_location_signal_ids_csv() {
        // Props already has location.signal.ids=219,220,233,234 (see valid()).
        FweSampleLakeWriter.Settings s = new FweSampleLakeWriter.Settings(valid());
        assertEquals(java.util.Set.of(219, 220, 233, 234), s.locationSignalIds,
                "locationSignalIds must equal {219, 220, 233, 234} from the CSV property.");
    }

    /**
     * When {@code location.signal.ids} is absent from props, Settings must return an
     * empty (non-null) Set.  A null Set would cause NullPointerException in SampleRouter
     * and is never an acceptable default.
     *
     * <p>Mutation M-DEFAULT-NULL: changing the default to {@code null} in
     * {@code optCsvIntSet} → {@code s.locationSignalIds} is null →
     * {@code assertNotNull} fails → test FAIL ✓ caught.
     */
    @Test
    void test_settings_missing_location_signal_ids_is_empty_set() {
        // Remove the optional key — Settings must still construct without error.
        Properties p = without("location.signal.ids");
        FweSampleLakeWriter.Settings s = assertDoesNotThrow(
                () -> new FweSampleLakeWriter.Settings(p),
                "Settings must construct without error when location.signal.ids is absent.");
        // Must be non-null: a null Set would cause SampleRouter to throw at open() time.
        // Mutation M-DEFAULT-NULL: default to null → assertNotNull fails → FAIL ✓.
        assertNotNull(s.locationSignalIds,
                "locationSignalIds must not be null when the property is absent "
                + "(Mutation M-DEFAULT-NULL: null default → NPE in SampleRouter).");
        assertTrue(s.locationSignalIds.isEmpty(),
                "locationSignalIds must be empty (not null) when the property is absent.");
    }

    // ── retired.ids.remap (optional, review g3d2 W1) ─────────────────────────

    @Test
    void test_retired_ids_remap_defaults_false() {
        assertFalse(new FweSampleLakeWriter.Settings(valid()).retiredIdsRemap);
        Properties blank = valid();
        blank.setProperty("retired.ids.remap", " ");
        assertFalse(new FweSampleLakeWriter.Settings(blank).retiredIdsRemap);
    }

    @Test
    void test_retired_ids_remap_true_and_false_parsed() {
        Properties on = valid();
        on.setProperty("retired.ids.remap", "true");
        assertTrue(new FweSampleLakeWriter.Settings(on).retiredIdsRemap);
        Properties off = valid();
        off.setProperty("retired.ids.remap", "False");
        assertFalse(new FweSampleLakeWriter.Settings(off).retiredIdsRemap);
    }

    @Test
    void test_retired_ids_remap_invalid_throws() {
        Properties bad = valid();
        bad.setProperty("retired.ids.remap", "yes");
        IllegalArgumentException ex = assertThrows(IllegalArgumentException.class,
                () -> new FweSampleLakeWriter.Settings(bad));
        assertTrue(ex.getMessage().contains("retired.ids.remap"), ex.getMessage());
    }

    @Test
    void test_name_resolver_wrapped_only_when_remap_on() {
        com.cms.fwedecode.SignalNameResolver base = id -> java.util.Map.of(67, "Vehicle.Old", 196, "Vehicle.New");
        assertSame(base, FweSampleLakeWriter.nameResolver(new FweSampleLakeWriter.Settings(valid()), base));
        Properties on = valid();
        on.setProperty("retired.ids.remap", "true");
        com.cms.fwedecode.SignalNameResolver wrapped =
                FweSampleLakeWriter.nameResolver(new FweSampleLakeWriter.Settings(on), base);
        assertEquals("Vehicle.New", wrapped.resolve("d").get(67));
    }
}
