package com.cms.telemetry;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.io.File;
import java.util.ArrayDeque;
import java.util.Deque;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.function.Supplier;

import static org.junit.Assert.*;

/**
 * {@link SignalCatalogLoader#load} when the DynamoDB scan fails: there is no hard-coded fallback.
 * Before any load has succeeded nothing is mapped; after one has, its maps are kept. The old
 * fallback mapped all 19 of its fields to IDs that belong to other catalog signals
 * (issues/2026-12-07-flink-catalog-fallback-map-wrong-ids).
 *
 * <p>Mutants: F1 old fallback restored (caught by {@link #firstLoadFailureMapsNothing} and
 * {@link #noIdAfterAFailedFirstLoadDiffersFromTheCatalog}); F2 a fallback with the seed's own IDs
 * (caught by {@link #firstLoadFailureMapsNothing}); F4 a failed reload clears the last good load
 * (caught by {@link #failedReloadKeepsTheLastGoodLoad}).
 */
public class SignalCatalogLoaderFallbackTest {

    /** The 19 fields the removed fallback mapped, with the IDs it gave them. */
    private static final Map<String, String> OLD_FALLBACK = new HashMap<>();
    static {
        String[][] pairs = {
                {"speed", "1"}, {"engineRPM", "2"}, {"engineTemp", "3"}, {"ignitionOn", "4"},
                {"oilPressure", "5"}, {"acceleration", "11"}, {"deceleration", "12"}, {"odometer", "13"},
                {"lat", "14"}, {"lng", "15"}, {"heading", "16"}, {"fuelLevel", "17"},
                {"batteryVoltage", "18"}, {"seatbeltStatus", "19"}, {"phoneConnected", "20"},
                {"tire_fl", "30"}, {"tire_fr", "31"}, {"tire_rl", "32"}, {"tire_rr", "33"}};
        for (String[] p : pairs) OLD_FALLBACK.put(p[0], p[1]);
    }

    /** A loader whose scans return (or throw) the given results in order. */
    private static SignalCatalogLoader scripted(List<Supplier<List<Map<String, AttributeValue>>>> scans) {
        Deque<Supplier<List<Map<String, AttributeValue>>>> queue = new ArrayDeque<>(scans);
        return new SignalCatalogLoader("test-table") {
            @Override
            List<Map<String, AttributeValue>> scanActiveRows() {
                return queue.removeFirst().get();
            }
        };
    }

    private static Supplier<List<Map<String, AttributeValue>>> failing() {
        return () -> { throw new RuntimeException("DynamoDB unreachable (test)"); };
    }

    private static Supplier<List<Map<String, AttributeValue>>> rows(String... fieldIdPairs) {
        return () -> {
            List<Map<String, AttributeValue>> out = new java.util.ArrayList<>();
            for (int i = 0; i < fieldIdPairs.length; i += 2) {
                Map<String, AttributeValue> m = new HashMap<>();
                m.put("json_field", AttributeValue.builder().s(fieldIdPairs[i]).build());
                m.put("signal_id", AttributeValue.builder().n(fieldIdPairs[i + 1]).build());
                out.add(m);
            }
            return out;
        };
    }

    /** json_field → signal_id from deployment/scripts/signal_catalog_seed.json (tests run from modules/flink). */
    private static Map<String, String> seedIds() throws Exception {
        File seed = new File(new File("").getAbsoluteFile(), "../../deployment/scripts/signal_catalog_seed.json");
        assertTrue("signal catalog seed not found at " + seed.getAbsolutePath(), seed.exists());
        Map<String, String> ids = new HashMap<>();
        for (JsonNode row : new ObjectMapper().readTree(seed)) {
            JsonNode jf = row.get("json_field");
            JsonNode sid = row.get("signal_id");
            if (jf != null && sid != null) ids.put(jf.asText(), sid.asText());
        }
        assertTrue("seed has catalog IDs", ids.size() > 100);
        return ids;
    }

    @Test
    public void firstLoadFailureMapsNothing() {
        SignalCatalogLoader loader = scripted(List.of(failing()));
        loader.load(null);

        assertFalse("no catalog has loaded", loader.isLoaded());
        assertTrue("no mapping at all, not a fallback", loader.getMapping().isEmpty());
        for (String field : OLD_FALLBACK.keySet()) {
            assertNull(field + " must not map to any ID", loader.getSignalId(field));
        }
    }

    /**
     * The property the fallback broke: after a failed first load, no field maps to an ID that
     * differs from the catalog's ID for it, and no field the catalog lacks maps to anything.
     */
    @Test
    public void noIdAfterAFailedFirstLoadDiffersFromTheCatalog() throws Exception {
        Map<String, String> catalog = seedIds();
        SignalCatalogLoader loader = scripted(List.of(failing()));
        loader.load(null);

        Set<String> fields = new HashSet<>(catalog.keySet());
        fields.addAll(OLD_FALLBACK.keySet());
        for (String field : fields) {
            String id = loader.getSignalId(field);
            if (id == null) continue;
            assertEquals(field + " maps to " + id + ", but the catalog's ID is " + catalog.get(field),
                    catalog.get(field), id);
        }
    }

    @Test
    public void failedReloadKeepsTheLastGoodLoad() {
        SignalCatalogLoader loader = scripted(List.of(rows("speed", "66", "lat", "219"), failing()));
        loader.load(null);
        loader.load(null);

        assertTrue(loader.isLoaded());
        assertEquals(Map.of("speed", "66", "lat", "219"), loader.getMapping());
    }

    @Test
    public void loadAfterAFailedFirstLoadRecovers() {
        SignalCatalogLoader loader = scripted(List.of(failing(), rows("speed", "66")));
        loader.load(null);
        assertFalse(loader.isLoaded());
        loader.load(null);

        assertTrue(loader.isLoaded());
        assertEquals("66", loader.getSignalId("speed"));
    }
}
