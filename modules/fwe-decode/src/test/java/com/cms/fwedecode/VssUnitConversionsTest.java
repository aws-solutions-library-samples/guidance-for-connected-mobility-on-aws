package com.cms.fwedecode;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.jupiter.api.Test;

import java.io.ByteArrayInputStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.util.*;

import static com.cms.fwedecode.SignalNameResolver.VssUnits.*;
import static org.junit.jupiter.api.Assertions.*;

/**
 * {@link VssUnitConversions} (spec 2026-12-07-vss-6-1-signal-alignment D11, T3.10 U2a).
 *
 * <p>Mutation log:
 * <pre>
 * VC1 (new snapshot converted too): toVssUnits drops the {@code if (vssUnits) return samples}
 *   → new_snapshot_unchanged FAIL ✓ caught
 * VC2 (conversion before remap): toVssUnits looks up s.signalId instead of canonicalOf(s.signalId)
 *   → retired_id_converted_with_canonical_entry FAIL ✓ caught
 * VC3 (bad entry accepted): load skips the factor check → refuses_bad_entries FAIL ✓ caught
 * VC4 (UNKNOWN treated as OLD: drop = false) → unknown_drops_converted_ids_keeps_the_rest FAIL ✓ caught
 * VC5 (UNKNOWN treated as NEW: early return for UNKNOWN too) → unknown_drops_converted_ids_keeps_the_rest FAIL ✓ caught
 * </pre>
 */
class VssUnitConversionsTest {

    private static final java.util.function.IntUnaryOperator IDENTITY = id -> id;

    private static Sample num(int id, double v) {
        return new Sample("veh", "signal_" + id, id, 1000L, v, "m@h", null, false);
    }

    @Test
    void bundled_matches_canonical_file() throws Exception {
        JsonNode canon = new ObjectMapper().readTree(Files.readAllBytes(
                Paths.get("..", "..", "deployment", "config", "vss", "conversions-6.1.json")));
        Set<Integer> want = new HashSet<>();
        canon.fieldNames().forEachRemaining(k -> want.add(Integer.parseInt(k)));
        assertEquals(want, VssUnitConversions.BUNDLED.ids());
        for (Integer id : want) {
            JsonNode e = canon.get(String.valueOf(id));
            assertEquals(e.get("factor").asDouble() * 3.0 + e.get("offset").asDouble(),
                    VssUnitConversions.BUNDLED.apply(id, 3.0), 1e-9, "entry " + id);
        }
    }

    @Test
    void old_snapshot_converts_kw_and_fahrenheit() {
        List<Sample> out = VssUnitConversions.BUNDLED.toVssUnits(
                List.of(num(267, 50.0), num(257, 212.0), num(56, 2000.0)), OLD, IDENTITY, "m@h");
        assertEquals(50_000.0, out.get(0).doubleValue, 1e-9);
        assertEquals(100.0, out.get(1).doubleValue, 1e-9);
        assertEquals(2000.0, out.get(2).doubleValue, 1e-9, "no entry: unchanged");
        assertEquals(267, out.get(0).signalId);
        assertEquals("signal_267", out.get(0).signalName);
    }

    @Test
    void new_snapshot_unchanged() {
        List<Sample> in = List.of(num(267, 50_000.0), num(257, 100.0));
        List<Sample> out = VssUnitConversions.BUNDLED.toVssUnits(in, NEW, IDENTITY, "m@h");
        assertEquals(50_000.0, out.get(0).doubleValue, 1e-9);
        assertEquals(100.0, out.get(1).doubleValue, 1e-9);
    }

    @Test
    void retired_id_converted_with_canonical_entry() {
        Map<Integer, Integer> retired = Map.of(50, 257, 67, 196);
        List<Sample> out = VssUnitConversions.BUNDLED.toVssUnits(
                List.of(num(50, 212.0), num(67, 10.0)), OLD, id -> retired.getOrDefault(id, id), "m@h");
        assertEquals(100.0, out.get(0).doubleValue, 1e-9);
        assertEquals(68.948, out.get(1).doubleValue, 1e-3);
        assertEquals(50, out.get(0).signalId, "the sample keeps its wire ID; the reader re-IDs it");
    }

    @Test
    void strings_and_complex_types_unchanged() {
        Sample str = new Sample("veh", "s", 267, 1L, "50", "m@h", null, false);
        Sample cx = new Sample("veh", "c", 267, 1L, 50.0, "m@h", null, true);
        List<Sample> in = List.of(str, cx);
        assertSame(in, VssUnitConversions.BUNDLED.toVssUnits(in, OLD, IDENTITY, "m@h"));
        assertSame(in, VssUnitConversions.BUNDLED.toVssUnits(in, UNKNOWN, IDENTITY, "m@h"), "nothing to drop");
    }

    @Test
    void unknown_drops_converted_ids_keeps_the_rest() {
        // R1/R2: the units can't be told, so a value a conversion would change is dropped, not guessed.
        Map<Integer, Integer> retired = Map.of(50, 257);
        Sample str = new Sample("veh", "s", 267, 1L, "50", "m@h", null, false);
        List<Sample> out = VssUnitConversions.BUNDLED.toVssUnits(
                List.of(num(56, 2000.0), num(267, 50.0), str, num(50, 212.0), num(257, 100.0), num(1, 3.0)),
                UNKNOWN, id -> retired.getOrDefault(id, id), "m@h");
        assertEquals(List.of(56, 267, 1), out.stream().map(x -> x.signalId).toList(),
                "267 (string), 56 and 1 kept in order; numeric 267, 50 (→ 257) and 257 dropped");
        assertTrue(out.get(1).isString());
        assertEquals(2000.0, out.get(0).doubleValue, 1e-9, "kept values unchanged");
        assertEquals(3.0, out.get(2).doubleValue, 1e-9);
    }

    @Test
    void null_units_fail_closed() {
        assertTrue(VssUnitConversions.BUNDLED.toVssUnits(List.of(num(267, 50.0)), null, IDENTITY, "m@h").isEmpty());
    }

    private static VssUnitConversions parse(String json) {
        return VssUnitConversions.load(new ByteArrayInputStream(json.getBytes(StandardCharsets.UTF_8)));
    }

    @Test
    void refuses_bad_entries() {
        String ok = "\"from_unit\":\"kW\",\"to_unit\":\"W\"";
        assertNotNull(parse("{\"267\":{" + ok + ",\"factor\":1000.0,\"offset\":0.0}}"));
        for (String bad : List.of(
                "{}",
                "[]",
                "{\"x\":{" + ok + ",\"factor\":1.0,\"offset\":0.0}}",
                "{\"0\":{" + ok + ",\"factor\":1.0,\"offset\":0.0}}",
                "{\"267\":{" + ok + ",\"factor\":0.0,\"offset\":0.0}}",
                "{\"267\":{" + ok + ",\"factor\":\"1000\",\"offset\":0.0}}",
                "{\"267\":{" + ok + ",\"offset\":0.0}}",
                "{\"267\":{" + ok + ",\"factor\":1.0}}",
                "{\"267\":{\"from_unit\":\"kW\",\"factor\":1.0,\"offset\":0.0}}",
                "{\"267\":{\"from_unit\":\"\",\"to_unit\":\"W\",\"factor\":1.0,\"offset\":0.0}}",
                "{\"267\":7}",
                "not json")) {
            assertThrows(IllegalStateException.class, () -> parse(bad), bad);
        }
    }
}
