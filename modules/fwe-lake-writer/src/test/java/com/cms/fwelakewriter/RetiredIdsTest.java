package com.cms.fwelakewriter;

import com.cms.fwedecode.DecodedUpload;
import com.cms.fwedecode.Sample;
import com.cms.fwedecode.SignalNameResolver;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.apache.flink.table.data.GenericRowData;
import org.apache.flink.table.data.StringData;
import org.junit.jupiter.api.Test;

import java.io.ByteArrayInputStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;

import static org.junit.jupiter.api.Assertions.*;

/**
 * Retired signal IDs mapped at ingest (spec 2026-12-07-vss-6-1-signal-alignment D10), gated by
 * {@code retired.ids.remap} (review g3d2 W1, default false): with the flag on, a sample still carrying a retired
 * ID is written under the canonical ID and the canonical's name, an unknown ID is unchanged, and an upload carrying
 * both a retired ID and its canonical at one sample time keeps the decoder-source sample only; with it off, wire
 * IDs are unchanged (today's output).
 *
 * <p>Mutation log (testing.md § "Mutation testing at the green boundary"):
 * <pre>
 * M-RETIRED-OFF (RetiredIds.remapUpload: remap(s) → s):
 *   → test_retired_id_sample_row_carries_canonical_id FAIL ✓ caught (signal_id 67, not 196)
 *   → test_retired_location_routing_uses_canonical_id FAIL ✓ caught
 * M-FLAG-IGNORED (SampleRows: remapRetiredIds → true):
 *   → test_flag_off_keeps_wire_ids FAIL ✓ caught
 * M-RETIRED-WRONG (wireRank: canonical ranked above decoder_from, C over 61):
 *   → test_both_61_and_243_keeps_61 FAIL ✓ caught
 * </pre>
 */
class RetiredIdsTest {

    private static final long RECV_MS = 1_796_200_000_000L;
    private static final String TIRE_FL = "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure";

    private final SampleRows rows = new SampleRows(
            new SampleRouter(List.of("Vehicle.CurrentLocation."), Set.of(219, 220)),
            new Plausibility(730L * 24 * 3600, 3_600L), true);

    private final SampleRows rowsOff = new SampleRows(
            new SampleRouter(List.of("Vehicle.CurrentLocation."), Set.of(219, 220)),
            new Plausibility(730L * 24 * 3600, 3_600L), false);

    private static DecodedUpload upload(Sample... samples) {
        return new DecodedUpload("v1", "VIN1", RECV_MS, RECV_MS - 1_000, 7L,
                "decoder@abc", "campaign@abc", null, null, List.of(samples));
    }

    private static Sample dbl(int id, String name, double value) {
        return dblAt(id, name, value, RECV_MS - 1_000);
    }

    private static Sample dblAt(int id, String name, double value, long timeMs) {
        return new Sample("v1", name, id, timeMs, value, "decoder@abc", "campaign@abc", false);
    }

    // ── The bundled resource ─────────────────────────────────────────────────

    @Test
    void test_bundled_resource_loads_every_entry() throws Exception {
        // Byte equality with deployment/config/vss/ is test_vss_bundled_copies.py's; this pins that it parses.
        String canon = Files.readString(Path.of("../../deployment/config/vss/retired-ids-6.1.json"));
        int expected = (int) canon.lines().filter(l -> l.matches("\\s*\"\\d+\": \"\\d+\",?")).count();
        assertEquals(68, expected);
        assertEquals(expected, RetiredIds.RETIRED_TO_CANONICAL.size());
        assertEquals(196, RetiredIds.canonical(67));
    }

    @Test
    void test_decoder_from_matches_cleanup_overlay() throws Exception {
        JsonNode df = new ObjectMapper()
                .readTree(Files.readString(Path.of("../../deployment/config/vss/cleanup-6.1.json")))
                .path("decoder_from");
        assertTrue(df.isObject() && df.size() > 0, "cleanup-6.1.json must carry decoder_from");
        Map<Integer, Integer> want = new HashMap<>();
        df.fields().forEachRemaining(e ->
                want.put(Integer.parseInt(e.getKey()), Integer.parseInt(e.getValue().asText())));
        assertEquals(want, RetiredIds.DECODER_FROM);
        assertEquals(Map.of(243, 61, 257, 50), want);
        want.forEach((canonical, source) -> assertEquals(canonical, RetiredIds.canonical(source)));
    }

    @Test
    void test_load_failure_is_identity() {
        assertTrue(RetiredIds.load(null).isEmpty());
        assertTrue(RetiredIds.load(new ByteArrayInputStream("{not json".getBytes(StandardCharsets.UTF_8))).isEmpty());
        assertTrue(RetiredIds.load(new ByteArrayInputStream("{\"about\":\"x\"}".getBytes(StandardCharsets.UTF_8)))
                .isEmpty());
    }

    // ── Rows ─────────────────────────────────────────────────────────────────

    @Test
    void test_retired_id_sample_row_carries_canonical_id() {
        SampleRows.Result r = rows.convert(upload(dbl(67, TIRE_FL, 31.5)), n -> {});
        assertEquals(1, r.signalRows.size());
        GenericRowData row = r.signalRows.get(0);
        assertEquals(196, row.getField(2));
        assertEquals(StringData.fromString(TIRE_FL), row.getField(3));
        assertEquals(31.5, row.getField(4));
    }

    @Test
    void test_retired_id_fallback_name_becomes_canonical_fallback() {
        SampleRows.Result r = rows.convert(upload(dbl(67, "signal_67", 1.0)), n -> {});
        assertEquals(StringData.fromString("signal_196"), r.signalRows.get(0).getField(3));
    }

    @Test
    void test_unknown_id_unchanged() {
        SampleRows.Result r = rows.convert(upload(dbl(9_999, "Vehicle.Custom.X", 2.0), dbl(196, TIRE_FL, 3.0)),
                n -> {});
        assertEquals(9_999, r.signalRows.get(0).getField(2));
        assertEquals(StringData.fromString("Vehicle.Custom.X"), r.signalRows.get(0).getField(3));
        assertEquals(196, r.signalRows.get(1).getField(2));
    }

    @Test
    void test_retired_location_routing_uses_canonical_id() {
        // Routing is keyed by canonical IDs: a router listing 196 as a location ID routes retired 67 there.
        SampleRows locRows = new SampleRows(new SampleRouter(List.of(), Set.of(196)),
                new Plausibility(730L * 24 * 3600, 3_600L), true);
        SampleRows.Result r = locRows.convert(upload(dbl(67, "x", 1.0)), n -> {});
        assertEquals(1, r.locationRows.size());
        assertEquals(196, r.locationRows.get(0).getField(2));
    }

    // ── retired.ids.remap off: today's output ────────────────────────────────

    @Test
    void test_flag_off_keeps_wire_ids() {
        SampleRows.Result r = rowsOff.convert(
                upload(dbl(67, "Vehicle.Old.TireFL", 30.0), dbl(196, TIRE_FL, 31.0), dbl(61, "signal_61", 1.0)),
                n -> {});
        assertEquals(3, r.signalRows.size(), "flag off: no sample dropped");
        assertEquals(67, r.signalRows.get(0).getField(2));
        assertEquals(StringData.fromString("Vehicle.Old.TireFL"), r.signalRows.get(0).getField(3));
        assertEquals(196, r.signalRows.get(1).getField(2));
        assertEquals(61, r.signalRows.get(2).getField(2));
        assertEquals(StringData.fromString("signal_61"), r.signalRows.get(2).getField(3));
    }

    @Test
    void test_two_arg_constructor_is_flag_off() {
        SampleRows legacy = new SampleRows(new SampleRouter(List.of(), Set.of()),
                new Plausibility(730L * 24 * 3600, 3_600L));
        assertEquals(67, legacy.convert(upload(dbl(67, "x", 1.0)), n -> {}).signalRows.get(0).getField(2));
    }

    // ── Both a retired ID and its canonical in one upload (flag on) ──────────

    @Test
    void test_both_67_and_196_keeps_196() {
        for (SampleRows.Result r : List.of(
                rows.convert(upload(dbl(67, TIRE_FL, 30.0), dbl(196, TIRE_FL, 31.0)), n -> {}),
                rows.convert(upload(dbl(196, TIRE_FL, 31.0), dbl(67, TIRE_FL, 30.0)), n -> {}))) {
            assertEquals(1, r.signalRows.size(), "one row per ID and time");
            assertEquals(196, r.signalRows.get(0).getField(2));
            assertEquals(31.0, r.signalRows.get(0).getField(4));
        }
    }

    @Test
    void test_both_61_and_243_keeps_61() {
        // decoder_from: 243's kept DBC signal is retired 61's (Odometer), not 243's own (wrapped Odometer2).
        for (SampleRows.Result r : List.of(
                rows.convert(upload(dbl(61, "Vehicle.TraveledDistance", 1000.0),
                        dbl(243, "Vehicle.TraveledDistance", 900.0)), n -> {}),
                rows.convert(upload(dbl(243, "Vehicle.TraveledDistance", 900.0),
                        dbl(61, "Vehicle.TraveledDistance", 1000.0)), n -> {}))) {
            assertEquals(1, r.signalRows.size(), "one row per ID and time");
            assertEquals(243, r.signalRows.get(0).getField(2));
            assertEquals(1000.0, r.signalRows.get(0).getField(4));
        }
    }

    @Test
    void test_both_present_different_times_keeps_each_time() {
        long t = RECV_MS - 1_000;
        SampleRows.Result r = rows.convert(upload(
                dblAt(67, TIRE_FL, 30.0, t), dblAt(196, TIRE_FL, 31.0, t),
                dblAt(67, TIRE_FL, 32.0, t + 100), dblAt(196, TIRE_FL, 33.0, t + 200)), n -> {});
        assertEquals(3, r.signalRows.size());
        Set<Long> times = new java.util.HashSet<>();
        for (GenericRowData row : r.signalRows) {
            assertEquals(196, row.getField(2));
            assertTrue(times.add(((org.apache.flink.table.data.TimestampData) row.getField(6)).getMillisecond()),
                    "one row per ID and time");
        }
        assertEquals(31.0, r.signalRows.get(0).getField(4));
        assertEquals(32.0, r.signalRows.get(1).getField(4));
        assertEquals(33.0, r.signalRows.get(2).getField(4));
    }

    // ── Names ────────────────────────────────────────────────────────────────

    @Test
    void test_retired_id_resolves_to_canonical_name() {
        Map<Integer, String> manifest = new HashMap<>();
        manifest.put(67, "Vehicle.Old.TireFL");
        manifest.put(196, TIRE_FL);
        manifest.put(9_999, "Vehicle.Custom.X");
        SignalNameResolver base = id -> manifest;
        RetiredIdNameResolver resolver = new RetiredIdNameResolver(base);
        Map<Integer, String> names = resolver.resolve("decoder@abc");
        assertEquals(TIRE_FL, names.get(67));
        assertEquals(TIRE_FL, names.get(196));
        assertEquals("Vehicle.Custom.X", names.get(9_999));
        assertSame(names, resolver.resolve("decoder@abc"), "derived map cached per manifest");
    }

    @Test
    void test_retired_id_without_canonical_in_manifest_keeps_its_name() {
        Map<Integer, String> manifest = Map.of(67, "Vehicle.Old.TireFL");
        assertEquals("Vehicle.Old.TireFL", new RetiredIdNameResolver(id -> manifest).resolve("d").get(67));
    }

    @Test
    void test_decoded_retired_sample_written_under_canonical_id_and_name() {
        // Name as the decoder resolves it (wire ID 67 looked up in the wrapped manifest), then the row.
        Map<Integer, String> manifest = Map.of(67, "Vehicle.Old.TireFL", 196, TIRE_FL);
        Sample wire = new Sample("v1", new RetiredIdNameResolver(id -> manifest).resolve("decoder@abc").get(67), 67,
                RECV_MS - 1_000, 30.0, "decoder@abc", "campaign@abc", false);
        GenericRowData row = rows.convert(upload(wire), n -> {}).signalRows.get(0);
        assertEquals(196, row.getField(2));
        assertEquals(StringData.fromString(TIRE_FL), row.getField(3));
    }
}
