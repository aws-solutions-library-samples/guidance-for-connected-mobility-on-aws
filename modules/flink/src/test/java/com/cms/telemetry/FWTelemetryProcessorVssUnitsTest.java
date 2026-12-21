package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.CapturedSignal;
import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.VehicleData;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.After;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.QueryRequest;
import software.amazon.awssdk.services.dynamodb.model.QueryResponse;

import java.util.*;

import static org.junit.Assert.*;

/**
 * D11 "In readers" (spec 2026-12-07-vss-6-1-signal-alignment, T3.10 U2a): the processor converts a sample decoded
 * with a snapshot that predates the switch (its MANIFEST has no {@code vssUnits = "6.1"}), so an old-snapshot upload
 * in the old unit and a new-snapshot upload in the VSS unit emit the same value. A retired ID is re-IDed to its
 * canonical and converted with the canonical's entry (D10).
 *
 * <p>Mutation log (testing.md § "Mutation testing at the green boundary"):
 * <pre>
 * (P1) reader conversion off: toVssUnits returns upload.samples
 *      → kw_old_and_w_new_emit_the_same_value, fahrenheit_old_and_celsius_new_emit_the_same_value,
 *        retired_ids_convert_with_the_canonical_entry, bare_base_sync_id_converts FAIL ✓
 * (P2) new-snapshot samples converted too: VssUnitConversions.toVssUnits drops {@code if (vssUnits) return}
 *      → kw_old_and_w_new_emit_the_same_value, fahrenheit_old_and_celsius_new_emit_the_same_value,
 *        retired_ids_convert_with_the_canonical_entry, unconverted_ids_and_new_snapshot_values_pass_through FAIL ✓
 * (P3) conversion before remap: VssUnitConversions looks up the wire ID, not its canonical
 *      → retired_ids_convert_with_the_canonical_entry FAIL ✓
 * (P4) resolver treats a missing marker as new: DdbSignalNameResolver.queryByPk starts with vssUnits = true
 *      → kw_old_and_w_new_emit_the_same_value, fahrenheit_old_and_celsius_new_emit_the_same_value,
 *        retired_ids_convert_with_the_canonical_entry FAIL ✓
 * (P5) UNKNOWN treated as OLD (VssUnitConversions drop = false)
 *      → failed_load_drops_converted_ids_keeps_the_rest, empty_load_drops_converted_ids_keeps_the_rest,
 *        fallback_served_sync_id_drops_converted_ids FAIL ✓
 * (P6) UNKNOWN treated as NEW (VssUnitConversions returns early for UNKNOWN too) → the same three FAIL ✓
 * (P7) fallback answered OLD (DdbSignalNameResolver R1/R2 gate returns OLD) → the same three FAIL ✓
 * </pre>
 */
public class FWTelemetryProcessorVssUnitsTest {

    private static final String VEHICLES_TABLE = "cms-staging-storage-vehicles";
    private static final String DECODER_TABLE  = "cms-staging-decoder-manifest";
    private static final String REGION         = "us-west-2";
    private static final ObjectMapper MAPPER   = new ObjectMapper();

    private static final String POWER   = "Vehicle.Powertrain.TractionBattery.CurrentPower";
    private static final String COOLANT = "Vehicle.Powertrain.CombustionEngine.ECT";
    private static final String TPMS    = "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure";

    /** No conversions-6.1.json entry. */
    private static final String RPM     = "Vehicle.Powertrain.CombustionEngine.Speed";

    /** Both snapshots decode the same IDs; only the MANIFEST marker differs. */
    private static final Map<Integer, String> DECODER = Map.of(
            267, POWER, 257, COOLANT, 50, COOLANT, 196, TPMS, 67, TPMS, 56, RPM);

    /** After D7 step 3: no primary row for 50 or 67, so both remap to their canonicals. */
    private static final List<Map<String, AttributeValue>> CATALOG = List.of(
            row(267, POWER, "battery_power"),
            row(257, COOLANT, "coolant_temp"),
            row(196, TPMS, "tire_pressure_fl"));

    @After
    public void tearDown() {
        FWTelemetryProcessor.setDdbForTest(null);
    }

    @Test
    public void kw_old_and_w_new_emit_the_same_value() throws Exception {
        JsonNode old = decode("m@old", sig(267, 50.0));
        JsonNode neu = decode("m@new", sig(267, 50_000.0));
        assertEquals(50_000.0, old.path("battery_power").asDouble(), 1e-9);
        assertEquals(50_000.0, neu.path("battery_power").asDouble(), 1e-9);
        assertEquals("signals carry the converted value too", 50_000.0,
                old.path("signals").path(POWER).asDouble(), 1e-9);
        assertEquals(50_000.0, neu.path("signals").path(POWER).asDouble(), 1e-9);
    }

    @Test
    public void fahrenheit_old_and_celsius_new_emit_the_same_value() throws Exception {
        JsonNode old = decode("m@old", sig(257, 212.0));
        JsonNode neu = decode("m@new", sig(257, 100.0));
        assertEquals("offset applied: 212 °F = 100 °C", 100.0, old.path("coolant_temp").asDouble(), 1e-9);
        assertEquals(100.0, neu.path("coolant_temp").asDouble(), 1e-9);
    }

    @Test
    public void retired_ids_convert_with_the_canonical_entry() throws Exception {
        assertEquals(257, (int) FWTelemetryProcessor.RETIRED_TO_CANONICAL.get(50));
        assertEquals(196, (int) FWTelemetryProcessor.RETIRED_TO_CANONICAL.get(67));
        // 50 → 257 (°F → Celsius), 67 → 196 (PSI → kPa): 50 and 67 have no entry of their own.
        assertEquals(100.0, decode("m@old", sig(50, 212.0)).path("coolant_temp").asDouble(), 1e-9);
        assertEquals(VssUnitsOracle.old(196, 30.0),
                decode("m@old", sig(67, 30.0)).path("tire_pressure_fl").asDouble(), 1e-9);
        assertEquals("30 PSI is about 206.843 kPa", 206.843, VssUnitsOracle.old(196, 30.0), 1e-3);
        assertEquals("the new snapshot's 196 in kPa emits the same", VssUnitsOracle.old(196, 30.0),
                decode("m@new", sig(196, VssUnitsOracle.old(196, 30.0))).path("tire_pressure_fl").asDouble(), 1e-9);
    }

    @Test
    public void bare_base_sync_id_converts() throws Exception {
        assertEquals(50_000.0, decode("m", sig(267, 50.0)).path("battery_power").asDouble(), 1e-9);
    }

    @Test
    public void unconverted_ids_and_new_snapshot_values_pass_through() throws Exception {
        assertEquals(42.0, decode("m@new", sig(267, 42.0)).path("battery_power").asDouble(), 1e-9);
    }

    @Test
    public void failed_load_drops_converted_ids_keeps_the_rest() throws Exception {
        // R1: the decoder read throws, so the units are unknown; 267 (converted) is dropped, 56 kept as sent.
        JsonNode rec = decode("f@flaky", sig(267, 50.0), sig(56, 2000.0));
        assertFalse("a guessed unit is never emitted", rec.path("signals").has("signal_267"));
        assertFalse(rec.has("battery_power"));
        assertEquals(2000.0, rec.path("signals").path("signal_56").asDouble(), 1e-9);
    }

    @Test
    public void empty_load_drops_converted_ids_keeps_the_rest() throws Exception {
        JsonNode rec = decode("e@none", sig(257, 212.0), sig(56, 2000.0));
        assertFalse(rec.path("signals").has("signal_257"));
        assertEquals(2000.0, rec.path("signals").path("signal_56").asDouble(), 1e-9);
    }

    @Test
    public void fallback_served_sync_id_drops_converted_ids() throws Exception {
        // R2: "m@gone" has no snapshot; base "m" serves the names, not this sync ID's MANIFEST.
        JsonNode rec = decode("m@gone", sig(267, 50.0), sig(56, 2000.0));
        assertFalse(rec.path("signals").has(POWER));
        assertFalse(rec.has("battery_power"));
        assertEquals("names still come from the base", 2000.0, rec.path("signals").path(RPM).asDouble(), 1e-9);
    }

    // ── Helpers ───────────────────────────────────────────────────────────────

    /**
     * Decoder snapshots "m@old" (MANIFEST without the marker), "m@new" (vssUnits "6.1") and "m" (bare base); a read
     * of "f@flaky" throws; any other partition is empty.
     */
    static final class UnitsDdb extends FWTelemetryProcessorIdKeyingTest.IdKeyingTestDdb {
        UnitsDdb() {
            super(DECODER, CATALOG, false);
            addSignals("DECODER#m@old#1", DECODER);
            addSignals("DECODER#m@new#1", DECODER);
            addSignals("DECODER#m#1", DECODER);
        }

        @Override
        public QueryResponse query(QueryRequest req) {
            Map<String, AttributeValue> v = req.expressionAttributeValues();
            String pk = v != null && v.containsKey(":pk") ? v.get(":pk").s() : "";
            if (pk.equals("DECODER#f@flaky#1")) throw new RuntimeException("simulated throttle");
            QueryResponse r = super.query(req);
            if (!pk.startsWith("DECODER#") || r.items().isEmpty()) return r;
            Map<String, AttributeValue> manifest = new HashMap<>();
            manifest.put("pk", AttributeValue.fromS(pk));
            manifest.put("sk", AttributeValue.fromS("MANIFEST"));
            if (pk.equals("DECODER#m@new#1") || pk.equals("DECODER#m#1")) {
                manifest.put("vssUnits", AttributeValue.fromS("6.1"));
            }
            List<Map<String, AttributeValue>> items = new ArrayList<>(r.items());
            items.add(manifest);
            return r.toBuilder().items(items).build();
        }
    }

    private static CapturedSignal sig(int id, double v) {
        return CapturedSignal.newBuilder().setSignalId(id).setDoubleValue(v).build();
    }

    private static JsonNode decode(String syncId, CapturedSignal... sigs) throws Exception {
        FWTelemetryProcessor.setDdbForTest(new UnitsDdb());
        VehicleData.Builder vd = VehicleData.newBuilder().setDecoderSyncId(syncId);
        for (CapturedSignal s : sigs) vd.addCapturedSignals(s);
        String b64 = Base64.getEncoder().encodeToString(vd.build().toByteArray());
        String iot = "{\"vehicleId\":\"VIN_UNITS\",\"ts\":1000000,\"data\":\"" + b64 + "\"}";
        List<String> recs = FWTelemetryProcessor.decodeFWTelemetry(iot, VEHICLES_TABLE, DECODER_TABLE, REGION);
        assertFalse("must emit a record", recs.isEmpty());
        return MAPPER.readTree(recs.get(0));
    }

    private static Map<String, AttributeValue> row(int id, String path, String field) {
        Map<String, AttributeValue> m = new HashMap<>();
        m.put("signal_id", AttributeValue.builder().n(String.valueOf(id)).build());
        m.put("vss_path", AttributeValue.builder().s(path).build());
        m.put("json_field", AttributeValue.builder().s(field).build());
        return m;
    }
}
