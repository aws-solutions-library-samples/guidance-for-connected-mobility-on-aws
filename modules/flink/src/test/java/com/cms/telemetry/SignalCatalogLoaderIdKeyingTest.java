package com.cms.telemetry;

import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;

import java.io.File;
import java.io.IOException;
import java.util.HashMap;
import java.util.Iterator;
import java.util.List;
import java.util.Map;

import static org.junit.Assert.*;

/**
 * Pins the LKS (last-known-state) ID-keying invariant required by spec D8:
 * "signal_catalog:reverse is keyed by the signal's numeric ID, not by its vss_path or json_field."
 *
 * <p>All tests use {@link SignalCatalogLoader#buildMaps} directly (static, no Redis pool needed).
 * {@code buildMaps} produces the two maps that {@code load()} writes verbatim to Redis:
 * <ul>
 *   <li>{@code hset("signal_catalog:map",    fieldToId)} — json_field → signal_id</li>
 *   <li>{@code hset("signal_catalog:reverse", idMeta)}  — signal_id → "field|vss_path|unit|dtype"</li>
 * </ul>
 * Testing the maps is therefore equivalent to asserting what Redis hash keys those calls would use.
 *
 * <p>Mutation guards:
 * <ul>
 *   <li>M1 (reverseHashKeyedBySignalId, reverseHashSurvivesVssPathRename):
 *       In {@code buildMaps}, change {@code maps.idMeta.put(signalId, ...)} to
 *       {@code maps.idMeta.put(str(item, "vss_path"), ...)}. Both tests fail because
 *       {@code containsKey("1")} returns false when the key is "Vehicle.Speed".</li>
 *   <li>M3 (mapHashKeysJsonFieldOnly):
 *       In {@code buildMaps}, change {@code maps.fieldToId.put(jsonField, signalId)} to
 *       {@code maps.fieldToId.put(str(item, "vss_path"), signalId)}. Test fails because
 *       {@code containsKey("speed")} returns false when the key is "Vehicle.Speed".</li>
 *   <li>M4 (catalogRebuildOnlyWritesCatalogSignalIdKeys):
 *       Any non-numeric key in idMeta fails {@code key.matches("\\d+")}. The assertion
 *       {@code assertFalse(key.startsWith("vehicle:"))} guards against a hypothetical injection
 *       of vehicle-data keys into the catalog hash. Full Redis isolation (load() never calls
 *       del/hset/etc. on "vehicle:*" keys) is confirmed by code inspection of
 *       SignalCatalogLoader.load() lines 102-120: the pipeline only references
 *       "signal_catalog:map", "signal_catalog:reverse", and "signal_catalog:version".</li>
 * </ul>
 *
 * <p>Spot-checks performed: M1 on reverseHashKeyedBySignalId (ran, confirmed FAIL, reverted);
 * M3 on mapHashKeysJsonFieldOnly (ran, confirmed FAIL, reverted).
 *
 * <p>spec 2026-12-07-vss-6-1-signal-alignment § D8
 */
public class SignalCatalogLoaderIdKeyingTest {

    // ---------------------------------------------------------------------------
    // Shared helper — mirrors the pattern in SignalCatalogLoaderIdTest but accepts
    // String signalId (builds the DDB Number AttributeValue internally).
    // ---------------------------------------------------------------------------

    private static Map<String, AttributeValue> row(String jsonField, String signalId,
                                                    String vssPath, String unit, String dataType) {
        Map<String, AttributeValue> m = new HashMap<>();
        m.put("json_field",  AttributeValue.builder().s(jsonField).build());
        m.put("signal_id",   AttributeValue.builder().n(signalId).build());
        m.put("vss_path",    AttributeValue.builder().s(vssPath).build());
        m.put("unit",        AttributeValue.builder().s(unit).build());
        m.put("data_type",   AttributeValue.builder().s(dataType).build());
        return m;
    }

    // ---------------------------------------------------------------------------
    // Test 1 — signal_catalog:reverse is keyed by signal_id (not vss_path)
    // ---------------------------------------------------------------------------

    /**
     * idMeta (→ signal_catalog:reverse) uses integer-string keys ("1", "2", "3").
     * vss_paths ("Vehicle.Speed", etc.) must NOT appear as keys.
     *
     * <p>Mutation M1 caught: when buildMaps keys idMeta by vss_path instead,
     * {@code containsKey("1")} is false and the first assertTrue fails.
     */
    @Test
    public void reverseHashKeyedBySignalId() {
        List<Map<String, AttributeValue>> items = List.of(
                row("speed",     "1", "Vehicle.Speed",                             "mph",  "float"),
                row("lat",       "2", "Vehicle.CurrentLocation.Latitude",          "deg",  "float"),
                row("engineRPM", "3", "Vehicle.Powertrain.CombustionEngine.Speed", "rpm",  "int")
        );
        SignalCatalogLoader.Maps maps = SignalCatalogLoader.buildMaps(items);

        // Keys ARE signal_id strings
        assertTrue("idMeta keyed by signal_id '1'", maps.idMeta.containsKey("1"));
        assertTrue("idMeta keyed by signal_id '2'", maps.idMeta.containsKey("2"));
        assertTrue("idMeta keyed by signal_id '3'", maps.idMeta.containsKey("3"));
        assertEquals("exactly 3 entries in reverse map", 3, maps.idMeta.size());

        // Keys are NOT vss_paths
        assertFalse("vss_path must not be a key: Vehicle.Speed",
                maps.idMeta.containsKey("Vehicle.Speed"));
        assertFalse("vss_path must not be a key: Vehicle.CurrentLocation.Latitude",
                maps.idMeta.containsKey("Vehicle.CurrentLocation.Latitude"));
        assertFalse("vss_path must not be a key: Vehicle.Powertrain.CombustionEngine.Speed",
                maps.idMeta.containsKey("Vehicle.Powertrain.CombustionEngine.Speed"));
    }

    // ---------------------------------------------------------------------------
    // Test 2 — reverse hash key is stable across a vss_path rename
    // ---------------------------------------------------------------------------

    /**
     * When a signal keeps its numeric ID but its vss_path is renamed (VSS 6.1 migration),
     * signal_catalog:reverse key stays "1" in both builds. Only the value changes.
     *
     * <p>A system keyed by vss_path would produce a new key on rename
     * ({@link #NEW_ABS}) and silently orphan the old one (its pre-6.1 path, read from
     * deployment/config/vss/renames-6.1.json), so LKS readers would see stale data under the old name.
     *
     * <p>Mutation M1 caught: if idMeta is keyed by vss_path the second build has key
     * {@link #NEW_ABS} (not "1"), so {@code after.idMeta.containsKey("1")} fails.
     */
    @Test
    public void reverseHashSurvivesVssPathRename() {
        String oldAbs = oldPathFor(NEW_ABS);
        assertNotEquals(NEW_ABS, oldAbs);
        // Before rename: signal_id=1, old vss_path
        SignalCatalogLoader.Maps before = SignalCatalogLoader.buildMaps(List.of(
                row("abs_active", "1", oldAbs, "bool", "bool")
        ));
        assertTrue("key '1' present before rename",
                before.idMeta.containsKey("1"));
        assertFalse("old vss_path must not be a key (before)",
                before.idMeta.containsKey(oldAbs));

        // After rename: same signal_id=1, new vss_path
        SignalCatalogLoader.Maps after = SignalCatalogLoader.buildMaps(List.of(
                row("abs_active", "1", NEW_ABS, "bool", "bool")
        ));
        assertTrue("key '1' stable after rename",
                after.idMeta.containsKey("1"));
        assertFalse("new vss_path must not be a key (after)",
                after.idMeta.containsKey(NEW_ABS));

        // The value reflects the new path; the old path is gone from the value
        String meta = after.idMeta.get("1");
        assertNotNull("meta present for id=1 after rename", meta);
        assertTrue("meta value reflects new vss_path",
                meta.contains(NEW_ABS));
        assertFalse("meta value must not carry old vss_path",
                meta.contains(oldAbs));
    }

    /** New VSS 6.1 path of the ABS signal used in the rename test. */
    private static final String NEW_ABS = "Vehicle.ADAS.ABS.IsEngaged";

    /** Repo-relative path; mvn runs with modules/flink as cwd. */
    private static final File RENAMES = new File("../../deployment/config/vss/renames-6.1.json");

    /** Returns the pre-VSS-6.1 path that renames-6.1.json maps to {@code newPath}. */
    private static String oldPathFor(String newPath) {
        try {
            JsonNode root = new ObjectMapper().readTree(RENAMES);
            for (Iterator<Map.Entry<String, JsonNode>> it = root.fields(); it.hasNext(); ) {
                Map.Entry<String, JsonNode> e = it.next();
                if (newPath.equals(e.getValue().asText())) return e.getKey();
            }
        } catch (IOException ex) {
            throw new IllegalStateException("cannot read " + RENAMES.getAbsolutePath(), ex);
        }
        throw new IllegalStateException(newPath + " is not a rename target in " + RENAMES);
    }

    // ---------------------------------------------------------------------------
    // Test 3 — signal_catalog:map is keyed by json_field (not vss_path)
    // ---------------------------------------------------------------------------

    /**
     * fieldToId (→ signal_catalog:map) uses json_field as the key ("speed"),
     * not vss_path ("Vehicle.Speed").
     *
     * <p>Mutation M3 caught: when buildMaps keys fieldToId by vss_path instead,
     * {@code containsKey("speed")} is false → first assertTrue fails.
     */
    @Test
    public void mapHashKeysJsonFieldOnly() {
        SignalCatalogLoader.Maps maps = SignalCatalogLoader.buildMaps(List.of(
                row("speed", "66", "Vehicle.Speed", "mph", "float")
        ));

        assertTrue("fieldToId keyed by json_field 'speed'",
                maps.fieldToId.containsKey("speed"));
        assertFalse("fieldToId must NOT be keyed by vss_path 'Vehicle.Speed'",
                maps.fieldToId.containsKey("Vehicle.Speed"));
        assertEquals("exactly 1 entry in forward map", 1, maps.fieldToId.size());
        assertEquals("speed maps to signal_id '66'", "66", maps.fieldToId.get("speed"));
    }

    // ---------------------------------------------------------------------------
    // Test 4 — catalog rebuild writes only catalog-namespace keys (structural guard)
    // ---------------------------------------------------------------------------

    /**
     * Every key in idMeta is a non-negative integer string — a signal_id.
     * This structurally pins the invariant that signal_catalog:reverse cannot contain
     * "vehicle:*:signals"-shaped keys: those keys are not numeric integers.
     *
     * <p>Full Redis isolation (load() never touches vehicle:* keys) is additionally
     * confirmed by code inspection of SignalCatalogLoader.load() (the pipelined block
     * only references "signal_catalog:map", "signal_catalog:reverse", and
     * "signal_catalog:version"; no vehicle: hset or del call exists in that method).
     *
     * <p>Mutation M4 caught: a non-numeric idMeta key (e.g. "vehicle:v1:signals")
     * fails {@code key.matches("\\d+")}.
     * Proof: the inverse assertion {@code assertFalse(key.matches("\\d+"))} would fail
     * for valid entries "1","2","3", confirming the guard is not trivially satisfied.
     */
    @Test
    public void catalogRebuildOnlyWritesCatalogSignalIdKeys() {
        SignalCatalogLoader.Maps maps = SignalCatalogLoader.buildMaps(List.of(
                row("speed", "1",  "Vehicle.Speed",                     "mph", "float"),
                row("lat",   "2",  "Vehicle.CurrentLocation.Latitude",  "deg", "float"),
                row("lng",   "3",  "Vehicle.CurrentLocation.Longitude", "deg", "float")
        ));

        // idMeta → signal_catalog:reverse: every key must be a non-negative integer string
        for (String key : maps.idMeta.keySet()) {
            assertTrue("idMeta key must be numeric signal_id, got: '" + key + "'",
                    key.matches("\\d+"));
            assertFalse("idMeta key must not start with 'vehicle:', got: '" + key + "'",
                    key.startsWith("vehicle:"));
        }

        // fieldToId → signal_catalog:map: no vehicle: keys either
        for (String key : maps.fieldToId.keySet()) {
            assertFalse("fieldToId key must not start with 'vehicle:', got: '" + key + "'",
                    key.startsWith("vehicle:"));
        }

        assertEquals("3 entries in reverse map", 3, maps.idMeta.size());
        assertEquals("3 entries in forward map", 3, maps.fieldToId.size());
    }
}
