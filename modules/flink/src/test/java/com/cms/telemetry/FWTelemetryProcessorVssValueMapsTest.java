package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.CapturedSignal;
import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.VehicleData;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.After;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.util.*;

import static org.junit.Assert.*;

/**
 * U3 (spec 2026-12-07-vss-6-1-signal-alignment D2, D11, T3.10): the processor maps the {@code VALUE_MAP} IDs' CMS
 * integers to their VSS values on every upload (old and new snapshots alike: no decoder emits them), emits a string
 * result as a string CMS field (Redis and the telemetry table carry top-level strings), and drops a value with no
 * map entry.
 *
 * <p>Mutation log:
 * <pre>
 * (V1) unmapped raw value passed through (VssValueMaps keeps s when the value has no entry)
 *      → unmapped_value_is_dropped FAIL ✓
 * (V2) map off (toVssUnits returns the converted list without toVssValues)
 *      → maps_on_old_and_new_snapshots FAIL ✓
 * (V3) string CMS field not emitted (isVssStringSample returns false) → maps_on_old_and_new_snapshots FAIL ✓
 * </pre>
 */
public class FWTelemetryProcessorVssValueMapsTest {

    private static final String VEHICLES_TABLE = "cms-staging-storage-vehicles";
    private static final String DECODER_TABLE  = "cms-staging-decoder-manifest";
    private static final String REGION         = "us-west-2";
    private static final ObjectMapper MAPPER   = new ObjectMapper();

    private static final String LIGHTS = "Vehicle.Body.Lights.LightSwitch";
    private static final String FAN    = "Vehicle.Cabin.HVAC.Station.Row1.Driver.FanSpeed";
    private static final String CHARGE = "Vehicle.Powertrain.TractionBattery.Charging.StartStopCharging";
    private static final String RPM    = "Vehicle.Powertrain.CombustionEngine.Speed";

    private static final Map<Integer, String> DECODER = Map.of(140, LIGHTS, 181, FAN, 271, CHARGE, 56, RPM);

    private static final List<Map<String, AttributeValue>> CATALOG = List.of(
            row(140, LIGHTS, "headlight_mode"),
            row(181, FAN, "hvac_fan_speed"),
            row(271, CHARGE, "ev_start_charging"));

    @After
    public void tearDown() {
        FWTelemetryProcessor.setDdbForTest(null);
    }

    @Test
    public void maps_on_old_and_new_snapshots() throws Exception {
        for (String syncId : new String[] {"m@old", "m@new"}) {
            JsonNode rec = decode(syncId, sig(140, 2.0), sig(181, 3.0), sig(271, 1.0));
            assertTrue(syncId, rec.path("headlight_mode").isTextual());
            assertEquals(syncId, "BEAM", rec.path("headlight_mode").asText());
            assertEquals(syncId, "BEAM", rec.path("signals").path(LIGHTS).asText());
            assertEquals(syncId, 43.0, rec.path("hvac_fan_speed").asDouble(), 1e-9);
            assertEquals(syncId, 43.0, rec.path("signals").path(FAN).asDouble(), 1e-9);
            assertEquals(syncId, "START", rec.path("ev_start_charging").asText());
            assertTrue("the string field has a sample time", rec.path("signalTimes").has("ev_start_charging"));
        }
    }

    @Test
    public void unmapped_value_is_dropped() throws Exception {
        JsonNode rec = decode("m@old", sig(140, 7.0), sig(181, 8.0), sig(56, 2000.0));
        assertFalse("a raw integer is never stored under a VSS string signal", rec.has("headlight_mode"));
        assertFalse(rec.path("signals").has(LIGHTS));
        assertFalse(rec.has("hvac_fan_speed"));
        assertFalse(rec.path("signals").has(FAN));
        assertEquals(2000.0, rec.path("signals").path(RPM).asDouble(), 1e-9);
    }

    @Test
    public void unknown_units_still_map() throws Exception {
        // R1/R2: UNKNOWN drops conversion IDs only; value-map IDs don't depend on the snapshot's units.
        JsonNode rec = decode("e@none", sig(140, 1.0));
        assertEquals("AUTO", rec.path("signals").path("signal_140").asText());
    }

    private static CapturedSignal sig(int id, double v) {
        return CapturedSignal.newBuilder().setSignalId(id).setDoubleValue(v).build();
    }

    private static JsonNode decode(String syncId, CapturedSignal... sigs) throws Exception {
        FWTelemetryProcessor.setDdbForTest(new Ddb());
        VehicleData.Builder vd = VehicleData.newBuilder().setDecoderSyncId(syncId);
        for (CapturedSignal s : sigs) vd.addCapturedSignals(s);
        String b64 = Base64.getEncoder().encodeToString(vd.build().toByteArray());
        String iot = "{\"vehicleId\":\"VIN_MAPS\",\"ts\":1000000,\"data\":\"" + b64 + "\"}";
        List<String> recs = FWTelemetryProcessor.decodeFWTelemetry(iot, VEHICLES_TABLE, DECODER_TABLE, REGION);
        assertFalse("must emit a record", recs.isEmpty());
        return MAPPER.readTree(recs.get(0));
    }

    /** Same snapshots as the units test ("m@old" no marker, "m@new" marked), with this test's decoder and catalog. */
    static final class Ddb extends FWTelemetryProcessorIdKeyingTest.IdKeyingTestDdb {
        Ddb() {
            super(DECODER, CATALOG, false);
            addSignals("DECODER#m@old#1", DECODER);
            addSignals("DECODER#m@new#1", DECODER);
        }

        @Override
        public software.amazon.awssdk.services.dynamodb.model.QueryResponse query(
                software.amazon.awssdk.services.dynamodb.model.QueryRequest req) {
            Map<String, AttributeValue> v = req.expressionAttributeValues();
            String pk = v != null && v.containsKey(":pk") ? v.get(":pk").s() : "";
            software.amazon.awssdk.services.dynamodb.model.QueryResponse r = super.query(req);
            if (!pk.startsWith("DECODER#") || r.items().isEmpty()) return r;
            Map<String, AttributeValue> manifest = new HashMap<>();
            manifest.put("pk", AttributeValue.fromS(pk));
            manifest.put("sk", AttributeValue.fromS("MANIFEST"));
            if (pk.equals("DECODER#m@new#1")) manifest.put("vssUnits", AttributeValue.fromS("6.1"));
            List<Map<String, AttributeValue>> items = new ArrayList<>(r.items());
            items.add(manifest);
            return r.toBuilder().items(items).build();
        }
    }

    private static Map<String, AttributeValue> row(int id, String path, String field) {
        Map<String, AttributeValue> m = new HashMap<>();
        m.put("signal_id", AttributeValue.builder().n(String.valueOf(id)).build());
        m.put("vss_path", AttributeValue.builder().s(path).build());
        m.put("json_field", AttributeValue.builder().s(field).build());
        return m;
    }
}
