package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.CapturedSignal;
import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.VehicleData;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.Before;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.util.*;

import static org.junit.Assert.*;

/**
 * The retired-ID remap is inert until VSS 6.1 D7 step 3, and keeps one sample per ID (spec
 * 2026-12-07-vss-6-1-signal-alignment D10; review g3d2 W1; decisions.md 2026-12-10 21:00Z).
 *
 * <ul>
 *   <li>A retired ID is remapped only when the loaded catalog has no primary row (no
 *       {@code alias_of_signal_id}) for it. Before step 3 the retired ID has its own primary row and
 *       emits its own field; after step 3 (its rows are alias rows of the canonical) it is remapped.
 *       In degraded mode (catalog scan failed) it is remapped.</li>
 *   <li>While remapping, a record carrying both a retired ID and its canonical at one sample time
 *       keeps the sample whose wire ID the new decoder seed decodes: {@code decoder_from[C]} for
 *       243 (← 61) and 257 (← 50), else the canonical's own.</li>
 * </ul>
 *
 * <p>Mutation log (testing.md § "Mutation testing at the green boundary"):
 * <pre>
 * (G1) gate off: emitIdFor ignores CATALOG_PRIMARY_IDS (always remap)
 *      → pre_step3_retired_61_emits_its_own_field, pre_step3_both_61_and_243_each_emit_own_field FAIL ✓
 * (W1) wrong sample: wireRank ranks the canonical above preferredWireId (C over 61)
 *      → post_step3_both_61_and_243_keeps_61, degraded_both_61_and_243_keeps_61 FAIL ✓
 * </pre>
 */
public class FWTelemetryProcessorRetiredGateTest {

    private static final String VEHICLES_TABLE = "cms-staging-storage-vehicles";
    private static final String DECODER_TABLE  = "cms-staging-decoder-manifest";
    private static final String REGION         = "us-west-2";
    private static final ObjectMapper MAPPER   = new ObjectMapper();
    private static final Path CLEANUP =
            Paths.get("..", "..", "deployment", "config", "vss", "cleanup-6.1.json");

    private static final String ODO_PATH     = "Vehicle.TraveledDistance";
    private static final String ODO_OLD_PATH = "Vehicle.OBD.Odometer";
    private static final String TPMS_PATH     = "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure";
    private static final String TPMS_OLD_PATH = "Vehicle.OBD.FrontLeftTire.Pressure";

    // Old manifests decode the retired and the canonical signals under their own paths.
    private static final Map<Integer, String> DECODER = Map.of(
            61, ODO_OLD_PATH, 243, ODO_PATH, 67, TPMS_OLD_PATH, 196, TPMS_PATH);

    // "dm" is a bare-base sync ID, so an old snapshot (D11): odometer and tire-pressure values convert
    // (243 miles → m, 196 PSI → kPa, a retired ID with its canonical's entry); VssUnitsOracle states the result.

    @Before
    public void setUp() {
        FWTelemetryProcessor.setDdbForTest(null);
    }

    // ── decoder_from pinned against the overlay ───────────────────────────────

    @Test
    public void decoder_from_matches_cleanup_overlay() throws Exception {
        JsonNode df = MAPPER.readTree(Files.readAllBytes(CLEANUP)).path("decoder_from");
        assertTrue("cleanup-6.1.json must carry decoder_from", df.isObject() && df.size() > 0);
        Map<Integer, Integer> want = new HashMap<>();
        df.fields().forEachRemaining(e -> want.put(Integer.parseInt(e.getKey()), Integer.parseInt(e.getValue().asText())));
        assertEquals(want, FWTelemetryProcessor.DECODER_FROM);
        assertEquals(Map.of(243, 61, 257, 50), want);
        for (Map.Entry<Integer, Integer> e : want.entrySet()) {
            assertEquals("decoder_from source retires to its canonical", e.getKey(),
                    FWTelemetryProcessor.RETIRED_TO_CANONICAL.get(e.getValue()));
        }
    }

    // ── Before step 3: the retired ID has its own primary row → no remap ──────

    /** Today's catalog: 61 and 243 are separate primary rows with their own fields. */
    private static List<Map<String, AttributeValue>> preStep3Catalog() {
        return List.of(
                primaryRow(61, ODO_OLD_PATH, "odometer", null),
                primaryRow(243, ODO_PATH, "traveled_distance", null),
                primaryRow(67, TPMS_OLD_PATH, "tirePressureFL", null),
                primaryRow(196, TPMS_PATH, "tire_pressure_fl", null));
    }

    @Test
    public void pre_step3_retired_61_emits_its_own_field() throws Exception {
        JsonNode out = decode(preStep3Catalog(), false, sig(61, 1000.0));
        assertEquals(VssUnitsOracle.old(243, 1000.0), out.path("odometer").asDouble(), 1e-9);
        assertFalse("no remap to 243's field before step 3", out.has("traveled_distance"));
    }

    @Test
    public void pre_step3_both_61_and_243_each_emit_own_field() throws Exception {
        JsonNode out = decode(preStep3Catalog(), false, sig(61, 1000.0), sig(243, 900.0));
        assertEquals(VssUnitsOracle.old(243, 1000.0), out.path("odometer").asDouble(), 1e-9);
        assertEquals(VssUnitsOracle.old(243, 900.0), out.path("traveled_distance").asDouble(), 1e-9);
    }

    // ── After step 3: retired rows are alias rows of the canonical → remap ────

    private static List<Map<String, AttributeValue>> postStep3Catalog() {
        return List.of(
                aliasRow(243, ODO_PATH, "odometer_legacy"),
                primaryRow(243, ODO_PATH, "odometer", "odometer"),
                aliasRow(196, TPMS_PATH, "tirePressureFL"),
                primaryRow(196, TPMS_PATH, "tire_pressure_fl", "tire_pressure_fl"));
    }

    @Test
    public void post_step3_retired_61_remapped_to_243() throws Exception {
        JsonNode out = decode(postStep3Catalog(), false, sig(61, 1000.0));
        assertEquals(VssUnitsOracle.old(243, 1000.0), out.path("odometer").asDouble(), 1e-9);
    }

    @Test
    public void post_step3_retired_67_remapped_to_196() throws Exception {
        JsonNode out = decode(postStep3Catalog(), false, sig(67, 30.0));
        assertEquals(VssUnitsOracle.old(196, 30.0), out.path("tire_pressure_fl").asDouble(), 1e-9);
        assertFalse(out.has("tirePressureFL"));
    }

    @Test
    public void post_step3_both_67_and_196_keeps_196() throws Exception {
        assertEquals(VssUnitsOracle.old(196, 31.0), decode(postStep3Catalog(), false, sig(67, 30.0), sig(196, 31.0))
                .path("tire_pressure_fl").asDouble(), 1e-9);
        assertEquals(VssUnitsOracle.old(196, 31.0), decode(postStep3Catalog(), false, sig(196, 31.0), sig(67, 30.0))
                .path("tire_pressure_fl").asDouble(), 1e-9);
    }

    @Test
    public void post_step3_both_61_and_243_keeps_61() throws Exception {
        JsonNode a = decode(postStep3Catalog(), false, sig(61, 1000.0), sig(243, 900.0));
        assertEquals("61's value as odometer (decoder_from 243 ← 61)", VssUnitsOracle.old(243, 1000.0), a.path("odometer").asDouble(), 1e-9);
        JsonNode b = decode(postStep3Catalog(), false, sig(243, 900.0), sig(61, 1000.0));
        assertEquals(VssUnitsOracle.old(243, 1000.0), b.path("odometer").asDouble(), 1e-9);
        assertEquals("odometer's signalTime is the kept sample's", a.path("signalTimes").path(ODO_OLD_PATH).asLong(),
                a.path("signalTimes").path("odometer").asLong());
    }

    @Test
    public void post_step3_newer_sample_wins_across_wire_ids() throws Exception {
        JsonNode out = decode(postStep3Catalog(), false, sigAt(61, 1000.0, 0), sigAt(243, 900.0, 500));
        assertEquals("newer car time wins whatever the wire ID", VssUnitsOracle.old(243, 900.0), out.path("odometer").asDouble(), 1e-9);
    }

    // ── Degraded mode: catalog scan failed → remap ────────────────────────────

    @Test
    public void degraded_both_61_and_243_keeps_61() throws Exception {
        JsonNode out = decode(null, true, sig(243, 900.0), sig(61, 1000.0));
        assertEquals(VssUnitsOracle.old(243, 1000.0), out.path("odometer").asDouble(), 1e-9);
    }

    // ── Helpers ───────────────────────────────────────────────────────────────

    private static CapturedSignal sig(int id, double v) {
        return sigAt(id, v, 0);
    }

    private static CapturedSignal sigAt(int id, double v, long relMs) {
        return CapturedSignal.newBuilder().setSignalId(id).setDoubleValue(v).setRelativeTimeMs(relMs).build();
    }

    private static JsonNode decode(List<Map<String, AttributeValue>> catalog, boolean down, CapturedSignal... sigs)
            throws Exception {
        FWTelemetryProcessor.setDdbForTest(
                new FWTelemetryProcessorIdKeyingTest.IdKeyingTestDdb(DECODER, catalog, down));
        VehicleData.Builder vd = VehicleData.newBuilder().setDecoderSyncId("dm");
        for (CapturedSignal s : sigs) vd.addCapturedSignals(s);
        String b64 = Base64.getEncoder().encodeToString(vd.build().toByteArray());
        String iot = "{\"vehicleId\":\"VIN_GATE\",\"ts\":1000000,\"data\":\"" + b64 + "\"}";
        List<String> recs = FWTelemetryProcessor.decodeFWTelemetry(iot, VEHICLES_TABLE, DECODER_TABLE, REGION);
        assertFalse("must emit a record", recs.isEmpty());
        return MAPPER.readTree(recs.get(0));
    }

    private static Map<String, AttributeValue> primaryRow(int id, String path, String field, String emit) {
        Map<String, AttributeValue> m = new HashMap<>();
        m.put("signal_id", AttributeValue.builder().n(String.valueOf(id)).build());
        m.put("vss_path", AttributeValue.builder().s(path).build());
        m.put("json_field", AttributeValue.builder().s(field).build());
        if (emit != null) m.put("emit_json_field", AttributeValue.builder().s(emit).build());
        return m;
    }

    private static Map<String, AttributeValue> aliasRow(int canonical, String path, String field) {
        Map<String, AttributeValue> m = primaryRow(canonical, path, field, null);
        m.put("alias_of_signal_id", AttributeValue.builder().n(String.valueOf(canonical)).build());
        return m;
    }
}
