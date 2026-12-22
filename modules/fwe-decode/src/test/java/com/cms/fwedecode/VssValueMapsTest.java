package com.cms.fwedecode;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.jupiter.api.Test;

import java.io.ByteArrayInputStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.util.*;

import static org.junit.jupiter.api.Assertions.*;

/**
 * {@link VssValueMaps} (spec 2026-12-07-vss-6-1-signal-alignment D2, D11, T3.10 U3).
 *
 * <p>Mutation log:
 * <pre>
 * VM1 (unmapped raw value passed through: mapped = s when the CMS value has no entry)
 *   → unmapped_values_are_dropped FAIL ✓ caught
 * VM2 (map looked up by wire ID, not canonical) → retired_id_uses_canonical_map FAIL ✓ caught
 * </pre>
 */
class VssValueMapsTest {

    private static final java.util.function.IntUnaryOperator IDENTITY = id -> id;

    private static Sample num(int id, double v) {
        return new Sample("veh", "signal_" + id, id, 1000L, v, "m@h", null, false);
    }

    private static Sample str(int id, String v) {
        return new Sample("veh", "signal_" + id, id, 1000L, v, "m@h", null, false);
    }

    @Test
    void bundled_matches_canonical_file() throws Exception {
        JsonNode canon = new ObjectMapper().readTree(Files.readAllBytes(
                Paths.get("..", "..", "deployment", "config", "vss", "value-maps-6.1.json")));
        Set<Integer> want = new HashSet<>();
        canon.fieldNames().forEachRemaining(k -> { if (!k.equals("about")) want.add(Integer.parseInt(k)); });
        assertEquals(Set.of(140, 181, 189, 192, 194, 271), want);
        assertEquals(want, VssValueMaps.BUNDLED.ids());
        for (Integer id : want) {
            canon.get(String.valueOf(id)).get("map").fields().forEachRemaining(e -> {
                Object got = VssValueMaps.BUNDLED.map(id, Long.parseLong(e.getKey()));
                if (e.getValue().isTextual()) assertEquals(e.getValue().asText(), got, "entry " + id);
                else assertEquals(e.getValue().asDouble(), (Double) got, 1e-9, "entry " + id);
            });
        }
        assertTrue(VssValueMaps.BUNDLED.mapsToString(140));
        assertTrue(VssValueMaps.BUNDLED.mapsToString(271));
        assertFalse(VssValueMaps.BUNDLED.mapsToString(181));
    }

    @Test
    void maps_strings_and_percent() {
        List<Sample> out = VssValueMaps.BUNDLED.toVssValues(
                List.of(num(140, 2.0), num(181, 3.0), num(271, 1.0), num(189, 2.0), num(56, 2000.0)),
                IDENTITY, "m@h");
        assertEquals(5, out.size());
        assertEquals("BEAM", out.get(0).stringValue);
        assertNull(out.get(0).doubleValue);
        assertEquals(43.0, out.get(1).doubleValue, 1e-9);
        assertEquals("START", out.get(2).stringValue);
        assertEquals(67.0, out.get(3).doubleValue, 1e-9);
        assertEquals(2000.0, out.get(4).doubleValue, 1e-9, "no map: unchanged");
        assertEquals(140, out.get(0).signalId);
        assertEquals("signal_140", out.get(0).signalName);
    }

    @Test
    void unmapped_values_are_dropped() {
        List<Sample> out = VssValueMaps.BUNDLED.toVssValues(
                List.of(num(140, 3.0), num(181, 8.0), num(189, 1.5), num(271, Double.NaN), str(140, "POSITION"),
                        num(56, 1.0)),
                IDENTITY, "m@h");
        assertEquals(1, out.size(), "only the unmapped-ID sample is kept");
        assertEquals(56, out.get(0).signalId);
    }

    @Test
    void vss_string_sample_passes_through() {
        List<Sample> in = List.of(str(271, "STOP"));
        assertEquals("STOP", VssValueMaps.BUNDLED.toVssValues(in, IDENTITY, "m@h").get(0).stringValue);
    }

    @Test
    void retired_id_uses_canonical_map() {
        // 190 → 189 and 8 → 140 (retired-ids-6.1.json); neither has a map of its own.
        Map<Integer, Integer> retired = Map.of(190, 189, 8, 140);
        List<Sample> out = VssValueMaps.BUNDLED.toVssValues(List.of(num(190, 3.0), num(8, 0.0)),
                id -> retired.getOrDefault(id, id), "m@h");
        assertEquals(100.0, out.get(0).doubleValue, 1e-9);
        assertEquals(190, out.get(0).signalId, "the wire ID stays (the reader re-IDs)");
        assertEquals("OFF", out.get(1).stringValue);
    }

    @Test
    void untouched_list_is_returned_as_is() {
        List<Sample> in = List.of(num(56, 1.0), num(267, 2.0));
        assertSame(in, VssValueMaps.BUNDLED.toVssValues(in, IDENTITY, "m@h"));
    }

    @Test
    void refuses_bad_entries() {
        String[] bad = {
            "{}",
            "{\"about\":\"x\"}",
            "{\"x\":{\"kind\":\"map\",\"map\":{\"0\":\"OFF\"}}}",
            "{\"140\":{\"kind\":\"scale\",\"map\":{\"0\":\"OFF\"}}}",
            "{\"140\":{\"kind\":\"map\",\"map\":{}}}",
            "{\"140\":{\"kind\":\"map\",\"map\":{\"a\":\"OFF\"}}}",
            "{\"140\":{\"kind\":\"map\",\"map\":{\"0\":\"\"}}}",
            "{\"140\":{\"kind\":\"map\",\"map\":{\"0\":\"OFF\",\"1\":1}}}",
            "{\"140\":{\"kind\":\"map\",\"map\":{\"0\":true}}}",
        };
        for (String b : bad) {
            assertThrows(IllegalStateException.class,
                    () -> VssValueMaps.load(new ByteArrayInputStream(b.getBytes(StandardCharsets.UTF_8))), b);
        }
    }
}
