package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.CapturedSignal;
import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.VehicleData;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.Before;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.io.InputStream;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.util.*;

import static org.junit.Assert.*;

/**
 * Old-name aliases for the name-keyed CMS_FIELDS fallback (spec 2026-12-07-vss-6-1-signal-alignment D8).
 * After the VSS 6.1 rename the catalog carries new paths; a {@code signalId <= 0} sample that still
 * carries the old path must resolve to the same JSON field as the new path.
 *
 * <p>Mutation log (C1.4):
 * <pre>
 * (a) alias loop removed from addOldNameAliases → test_old_name_resolves_like_new_name fails
 * (b) alias loop overwrites existing keys      → test_alias_does_not_overwrite_existing_key fails
 * (c) bundled resource changed by one byte     → test_bundled_renames_byte_equal_to_deployment_config fails
 * </pre>
 * <p>Mutation log (review g3c1 cycle 1 W2):
 * <pre>
 * (C) addOldNameAliases(CMS_FIELDS) deleted in the catalog-load-failure branch
 *                                              → test_old_name_resolves_when_catalog_load_fails fails
 * (D) one CMS_FIELDS_DEFAULTS key misspelled   → test_defaults_keys_equal_seed_vss_paths fails
 * </pre>
 */
public class FWTelemetryProcessorOldNameAliasTest {

    private static final String VEHICLES_TABLE = "cms-staging-storage-vehicles";
    private static final String DECODER_TABLE  = "cms-staging-decoder-manifest";
    private static final String REGION         = "us-west-2";
    private static final ObjectMapper MAPPER   = new ObjectMapper();
    private static final Path DEPLOYMENT_RENAMES =
            Paths.get("..", "..", "deployment", "config", "vss", "renames-6.1.json");
    private static final Path SEED =
            Paths.get("..", "..", "deployment", "scripts", "signal_catalog_seed.json");
    /** Retired IDs among the defaults' keys: none since D2.2 (the defaults hold canonicals 257, 243). */
    private static final Set<Integer> RETIRED_DEFAULT_IDS = Set.of();

    @Before
    public void setUp() {
        FWTelemetryProcessor.setDdbForTest(null);
    }

    /** First old → new pair from the renames file in the deployment config (never a literal). */
    private static Map.Entry<String, String> firstRename() throws Exception {
        JsonNode root = MAPPER.readTree(Files.readAllBytes(DEPLOYMENT_RENAMES));
        Iterator<Map.Entry<String, JsonNode>> it = root.fields();
        while (it.hasNext()) {
            Map.Entry<String, JsonNode> e = it.next();
            if (e.getValue().isTextual() && !e.getKey().equals(e.getValue().asText())) {
                return new AbstractMap.SimpleEntry<>(e.getKey(), e.getValue().asText());
            }
        }
        fail("renames-6.1.json has no old → new pair");
        return null;
    }

    @Test
    public void test_old_name_resolves_like_new_name() throws Exception {
        Map.Entry<String, String> rename = firstRename();
        String oldPath = rename.getKey();
        String newPath = rename.getValue();

        // Catalog knows only the new path. Decoder snapshot maps id 0 to the old path.
        JsonNode out = decodeSignalIdZero(oldPath, List.of(catalogRow(900, newPath, "aliasField")), 12.5);

        assertTrue("old path '" + oldPath + "' must resolve to the field of new path '" + newPath + "'",
                out.has("aliasField"));
        assertEquals(12.5, out.path("aliasField").asDouble(), 1e-9);
    }

    @Test
    public void test_alias_does_not_overwrite_existing_key() throws Exception {
        Map.Entry<String, String> rename = firstRename();
        String oldPath = rename.getKey();
        String newPath = rename.getValue();

        // Catalog has both paths with different fields; the old path's own row must win.
        // Row order puts the old-path row first so a later overwrite would be visible.
        JsonNode out = decodeSignalIdZero(oldPath, List.of(
                catalogRow(901, oldPath, "oldOwnField"),
                catalogRow(902, newPath, "newField")), 7.0);

        assertTrue("existing CMS_FIELDS key must keep its own field", out.has("oldOwnField"));
        assertFalse("alias must not overwrite an existing key", out.has("newField"));
    }

    @Test
    public void test_bundled_renames_byte_equal_to_deployment_config() throws Exception {
        byte[] expected = Files.readAllBytes(DEPLOYMENT_RENAMES);
        byte[] bundled;
        try (InputStream is = FWTelemetryProcessor.class.getResourceAsStream("/vss/renames-6.1.json")) {
            assertNotNull("bundled /vss/renames-6.1.json must be on the classpath", is);
            bundled = is.readAllBytes();
        }
        assertArrayEquals("bundled renames-6.1.json must be byte-equal to deployment/config/vss/renames-6.1.json",
                expected, bundled);
        assertFalse("rename map must load at class init", FWTelemetryProcessor.OLD_TO_NEW_PATH.isEmpty());
    }

    @Test
    public void test_old_name_resolves_when_catalog_load_fails() throws Exception {
        String newPath = seedPaths().get(56);
        assertNotNull("seed must carry signal 56", newPath);
        String oldPath = null;
        JsonNode root = MAPPER.readTree(Files.readAllBytes(DEPLOYMENT_RENAMES));
        for (Iterator<Map.Entry<String, JsonNode>> it = root.fields(); it.hasNext(); ) {
            Map.Entry<String, JsonNode> e = it.next();
            if (e.getValue().isTextual() && e.getValue().asText().equals(newPath)
                    && !e.getKey().equals(newPath)) {
                oldPath = e.getKey();
            }
        }
        assertNotNull("renames-6.1.json must map an old path to 56's new path " + newPath, oldPath);

        // Catalog scan throws → defaults (new paths) plus old-name aliases.
        JsonNode out = decodeSignalIdZero(oldPath, null, true, 2100.0);
        assertTrue("old path '" + oldPath + "' must resolve to engineRPM when the catalog load fails",
                out.has("engineRPM"));
        assertEquals(2100.0, out.path("engineRPM").asDouble(), 1e-9);
    }

    @Test
    @SuppressWarnings("unchecked")
    public void test_defaults_keys_equal_seed_vss_paths() throws Exception {
        Map<String, String> defaults = (Map<String, String>) staticField("CMS_FIELDS_DEFAULTS");
        Map<Integer, String> byId = (Map<Integer, String>) staticField("CMS_FIELDS_DEFAULTS_BY_ID");
        Map<Integer, String> seed = seedPaths();

        // Each kept default ID's seed vss_path must be a default key with the same JSON field.
        for (Map.Entry<Integer, String> e : byId.entrySet()) {
            if (RETIRED_DEFAULT_IDS.contains(e.getKey())) continue; // T3.9: retired, keeps its old path
            String path = seed.get(e.getKey());
            assertNotNull("seed has no non-alias row for signal " + e.getKey(), path);
            assertEquals("CMS_FIELDS_DEFAULTS[" + path + "] (seed vss_path of " + e.getKey() + ")",
                    e.getValue(), defaults.get(path));
        }
        // No extra keys: per JSON field, as many default keys as default IDs (retired IDs count one each).
        Map<String, Integer> keysPerField = new HashMap<>();
        Map<String, Integer> idsPerField = new HashMap<>();
        for (String f : defaults.values()) keysPerField.merge(f, 1, Integer::sum);
        for (String f : byId.values()) idsPerField.merge(f, 1, Integer::sum);
        for (String f : idsPerField.keySet()) {
            assertEquals("default keys for field " + f, idsPerField.get(f), keysPerField.get(f));
        }
    }

    // ── Helpers ───────────────────────────────────────────────────────────────

    private static Object staticField(String name) throws Exception {
        java.lang.reflect.Field f = FWTelemetryProcessor.class.getDeclaredField(name);
        f.setAccessible(true);
        return f.get(null);
    }

    /** signal_id → vss_path for the seed's non-alias rows. */
    private static Map<Integer, String> seedPaths() throws Exception {
        Map<Integer, String> m = new HashMap<>();
        for (JsonNode r : MAPPER.readTree(Files.readAllBytes(SEED))) {
            if (r.has("alias_of_signal_id") || !r.hasNonNull("signal_id") || !r.hasNonNull("vss_path")) continue;
            m.put(Integer.parseInt(r.get("signal_id").asText()), r.get("vss_path").asText());
        }
        return m;
    }

    private static JsonNode decodeSignalIdZero(String decoderName,
                                               List<Map<String, AttributeValue>> catalog,
                                               double value) throws Exception {
        return decodeSignalIdZero(decoderName, catalog, false, value);
    }

    private static JsonNode decodeSignalIdZero(String decoderName,
                                               List<Map<String, AttributeValue>> catalog,
                                               boolean catalogThrows,
                                               double value) throws Exception {
        FWTelemetryProcessorIdKeyingTest.IdKeyingTestDdb fake =
                new FWTelemetryProcessorIdKeyingTest.IdKeyingTestDdb(Map.of(0, decoderName), catalog, catalogThrows);
        FWTelemetryProcessor.setDdbForTest(fake);

        VehicleData vd = VehicleData.newBuilder()
                .setDecoderSyncId("dm")
                .addCapturedSignals(CapturedSignal.newBuilder().setDoubleValue(value).build()) // signalId 0
                .build();
        String b64 = Base64.getEncoder().encodeToString(vd.toByteArray());
        String iot = "{\"vehicleId\":\"VIN_ALIAS_OLD\",\"ts\":1000,\"data\":\"" + b64 + "\"}";
        List<String> recs = FWTelemetryProcessor.decodeFWTelemetry(iot, VEHICLES_TABLE, DECODER_TABLE, REGION);
        assertFalse("must emit a record", recs.isEmpty());
        return MAPPER.readTree(recs.get(0));
    }

    private static Map<String, AttributeValue> catalogRow(int signalId, String vssPath, String jsonField) {
        Map<String, AttributeValue> m = new HashMap<>();
        m.put("signal_id", AttributeValue.builder().n(String.valueOf(signalId)).build());
        m.put("vss_path", AttributeValue.builder().s(vssPath).build());
        m.put("json_field", AttributeValue.builder().s(jsonField).build());
        return m;
    }
}
