package com.cms.telemetry;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.apache.flink.util.Collector;
import org.junit.BeforeClass;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.io.InputStream;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.nio.charset.StandardCharsets;
import java.util.*;

import static org.junit.Assert.*;

/**
 * The Meridian cloud path can raise the six EV-relevant catalog rules and carries the trip score's
 * {@code lateralAcceleration} (issues/2026-09-21-meridian-38-projected-fields-downstream-sufficiency, p474 item 1).
 *
 * <p>Each case takes the committed producer fixture ({@code fixtures/meridian-ev-telemetry.raw.json}, the payload
 * {@code realtime_telemetry_simulator.generate_telemetry_data} sends), sets one field to a value that crosses the rule,
 * runs the real {@link OEMTelemetryProcessor#transformTelemetryMessage} with the git manifest, and gives the canonical
 * record to the processor that owns the rule: {@link EventCatalogEvaluator} for maintenance rows,
 * {@link SafetyProcessor.CatalogDrivenSafetyHandler} for safety rows. Rules are the exported seed rows
 * ({@code critical-events/event-catalog-rows.json}).
 *
 * <p>Safety and false-alarm guards: the unmodified fixture raises none of the six, and a frame where the producer
 * omitted the field raises nothing (a {@code default_value} of 0 would raise {@code low_brake_fluid} and
 * {@code washer_fluid_low} on every such frame).
 *
 * <p>Mutants (listed in the issue's summary.md): drop each new mapping, so its fires case fails; add
 * {@code "default_value": 0} to {@code brakeHydPress} or {@code washerFluid}, so the omitted-field case fails; edit
 * only the deployed copy, so {@code theClasspathManifestIsTheDeployedManifest} fails.
 */
public class MeridianCloudPathCatalogRulesTest {

    private static final ObjectMapper MAPPER = new ObjectMapper();
    private static final String EVENT_TABLE = "t-catalog";
    private static final String SIGNAL_TABLE = "t-signal";

    private static OEMTelemetryProcessor.OEMTransformManifest manifest;
    private static ObjectNode producerFrame;
    private static List<Map<String, AttributeValue>> rows;

    private static final Collector<String> NO_OP = new Collector<String>() {
        @Override public void collect(String record) {}
        @Override public void close() {}
    };

    @BeforeClass
    public static void load() throws Exception {
        manifest = buildManifest(readJson("/manifests/meridian-ev-transform.json"));
        producerFrame = (ObjectNode) readJson("/fixtures/meridian-ev-telemetry.raw.json");
        rows = new ArrayList<>();
        for (JsonNode item : (ArrayNode) readJson("/critical-events/event-catalog-rows.json")) {
            rows.add(EventCatalogEvaluatorSeedRowsTest.parseDdbItem(item));
        }
    }

    // ── maintenance rows (EventCatalogEvaluator) ─────────────────────────────────────────────

    @Test
    public void brakeSystemFaultFiresOnTheCloudPath() throws Exception {
        assertMaintenanceFires("maintenance.brake_system_fault", "brakeAirPress", cloud(Map.of("brakeAirPress", 1)));
    }

    @Test
    public void lowBrakeFluidFiresOnTheCloudPath() throws Exception {
        assertMaintenanceFires("maintenance.low_brake_fluid", "brakeHydPress", cloud(Map.of("brakeHydPress", 5)));
    }

    @Test
    public void evBatteryThermalEventFiresOnTheCloudPath() throws Exception {
        assertMaintenanceFires("maintenance.ev_battery_thermal_event", "battTempMax",
                cloud(Map.of("battTempMax", 75.0, "ev_battery_temp_max", 75.0)));
    }

    @Test
    public void washerFluidLowFiresOnTheCloudPath() throws Exception {
        assertMaintenanceFires("maintenance.washer_fluid_low", "washerFluid", cloud(Map.of("washerFluid", 5)));
    }

    // ── safety rows (SafetyProcessor) ────────────────────────────────────────────────────────

    @Test
    public void airbagWarningFiresOnTheCloudPath() throws Exception {
        assertEquals(List.of("safety.airbag_warning"),
                safetyFired("safety.airbag_warning", cloud(Map.of("airbag_warn", 1, "safetyAirbag", 1))));
    }

    @Test
    public void laneDepartureFiresOnTheCloudPath() throws Exception {
        assertEquals(List.of("safety.lane_departure"),
                safetyFired("safety.lane_departure", cloud(Map.of("laneDepartureWarning", 1))));
    }

    /**
     * p474 item 2: an unbelted Meridian car (producer {@code seatbelt}=0, {@code seatbelt_violation}=1) above 5 mph
     * raises seatbelt_unfastened through the real transform. Mutant: drop the seatbelt_violation mapping -> fails.
     */
    @Test
    public void seatbeltUnfastenedFiresOnTheCloudPath() throws Exception {
        String json = cloud(Map.of("seatbelt", 0, "seatbelt_violation", 1, "speed", 30.0));
        assertTrue("precondition: speed above 8.05 km/h: " + json, MAPPER.readTree(json).path("speed").asDouble() > 8.05);
        assertEquals(List.of("safety.seatbelt_unfastened"), safetyFired("safety.seatbelt_unfastened", json));
    }

    /**
     * A belted Meridian car whose producer omits seatbelt_violation raises nothing: the mapping has no default_value.
     * Mutant: {@code "default_value": 1} on the seatbelt_violation mapping -> fails (review p474 item 2 cycle 1 W1).
     */
    @Test
    public void seatbeltUnfastenedDoesNotFireWhenTheProducerOmitsTheKey() throws Exception {
        ObjectNode frame = producerFrame.deepCopy();
        frame.remove("seatbelt_violation");
        frame.put("seatbelt", 1);
        frame.put("speed", 30.0);
        String json = OEMTelemetryProcessor.transformTelemetryMessage(frame, manifest, "meridian-ev");
        assertFalse("seatbelt_violation must not be defaulted", MAPPER.readTree(json).has("seatbelt_violation"));
        assertEquals(List.of(), safetyFired("safety.seatbelt_unfastened", json));
    }

    /** The committed fixture frame is a belted car (seatbelt 1, seatbelt_violation 0): no seatbelt event. */
    @Test
    public void seatbeltUnfastenedDoesNotFireOnTheBeltedFixtureFrame() throws Exception {
        assertEquals(List.of(), safetyFired("safety.seatbelt_unfastened", cloud(Map.of("speed", 30.0))));
    }

    // ── false-alarm guards ───────────────────────────────────────────────────────────────────

    /** The producer's healthy values (brake 90-125 / 1800-2200, battery 35-50, washer 50-100, flags 0) raise none. */
    @Test
    public void theUnmodifiedProducerFrameRaisesNoneOfTheSix() throws Exception {
        String json = cloud(Map.of());
        for (String id : List.of("maintenance.brake_system_fault", "maintenance.low_brake_fluid",
                "maintenance.ev_battery_thermal_event", "maintenance.washer_fluid_low")) {
            assertEquals(id, List.of(), maintenanceFired(id, json));
        }
        for (String id : List.of("safety.airbag_warning", "safety.lane_departure")) {
            assertEquals(id, List.of(), safetyFired(id, json));
        }
    }

    /** No default_value: a frame without the field carries no field, so the "<" rules can't read a made-up 0. */
    @Test
    public void aFrameWithoutTheFieldRaisesNothingAndCarriesNoField() throws Exception {
        ObjectNode frame = producerFrame.deepCopy();
        for (String f : List.of("brakeAirPress", "brakeHydPress", "battTempMax", "ev_battery_temp_max",
                "washerFluid", "washer_fluid_level", "airbag_warn", "safetyAirbag", "laneDepartureWarning",
                "lateralAcceleration")) {
            frame.remove(f);
        }
        String json = OEMTelemetryProcessor.transformTelemetryMessage(frame, manifest, "meridian-ev");
        assertNotNull(json);
        JsonNode out = MAPPER.readTree(json);
        for (String f : List.of("brakeAirPress", "brakeHydPress", "battTempMax", "washerFluid", "airbag_warn",
                "laneDepartureWarning", "lateralAcceleration")) {
            assertFalse(f + " must not be defaulted: " + out.get(f), out.has(f));
        }
        assertTrue("precondition: ignition on, so a 0 would be read", out.path("ignitionOn").asBoolean(false));
        for (String id : List.of("maintenance.low_brake_fluid", "maintenance.washer_fluid_low",
                "maintenance.brake_system_fault", "maintenance.ev_battery_thermal_event")) {
            assertEquals(id, List.of(), maintenanceFired(id, json));
        }
    }

    /**
     * These tests read the classpath copy; Flink reads the one {@code make seed-manifest} uploads from
     * services/data_processing/manifests. The two must be the same file (nothing else checks it).
     */
    @Test
    public void theClasspathManifestIsTheDeployedManifest() throws Exception {
        java.nio.file.Path deployed = java.nio.file.Path.of("../../services/data_processing/manifests/meridian-ev-transform.json");
        assertTrue("deployed manifest not found at " + deployed.toAbsolutePath(), java.nio.file.Files.isRegularFile(deployed));
        assertEquals(MAPPER.readTree(java.nio.file.Files.readString(deployed)),
                readJson("/manifests/meridian-ev-transform.json"));
    }

    // ── trip score ───────────────────────────────────────────────────────────────────────────

    /** TripProcessor's harsh-cornering penalty reads lateralAcceleration (m/s², > 4.4) from the canonical record. */
    @Test
    public void lateralAccelerationReachesTheCanonicalRecordUnchanged() throws Exception {
        JsonNode out = MAPPER.readTree(cloud(Map.of("lateralAcceleration", 5.2)));
        assertTrue("lateralAcceleration must be projected", out.has("lateralAcceleration"));
        assertEquals(5.2, out.get("lateralAcceleration").asDouble(), 1e-9);
        assertNotEquals("not the yaw-rate harsh_turn", out.path("harsh_turn").asDouble(), 5.2, 1e-9);
    }

    // ── helpers ──────────────────────────────────────────────────────────────────────────────

    private static String cloud(Map<String, Object> overrides) throws Exception {
        ObjectNode frame = producerFrame.deepCopy();
        for (Map.Entry<String, Object> e : overrides.entrySet()) {
            frame.set(e.getKey(), MAPPER.valueToTree(e.getValue()));
        }
        String json = OEMTelemetryProcessor.transformTelemetryMessage(frame, manifest, "meridian-ev");
        assertNotNull("transform returned null", json);
        return json;
    }

    private static void assertMaintenanceFires(String eventId, String field, String json) {
        List<MaintenanceProcessor.MaintenanceAlert> alerts = maintenanceAlerts(eventId, json);
        assertEquals(eventId + " must raise once on the cloud path; record=" + json, 1, alerts.size());
        assertEquals(eventId, alerts.get(0).type);
        assertEquals(field, alerts.get(0).triggerField);
    }

    private static List<String> maintenanceFired(String eventId, String json) {
        List<String> ids = new ArrayList<>();
        for (MaintenanceProcessor.MaintenanceAlert a : maintenanceAlerts(eventId, json)) ids.add(a.type);
        return ids;
    }

    private static List<MaintenanceProcessor.MaintenanceAlert> maintenanceAlerts(String eventId, String json) {
        EventCatalogEvaluator ev = new EventCatalogEvaluator(EVENT_TABLE, "maintenance");
        return ev.evaluate(json, new FakeDdb(rowsFor(eventId)));
    }

    private static List<String> safetyFired(String eventId, String json) throws Exception {
        FakeDdb ddb = new FakeDdb(rowsFor(eventId));
        SafetyProcessor.CatalogDrivenSafetyHandler h =
                new SafetyProcessor.CatalogDrivenSafetyHandler("t-safety", EVENT_TABLE, SIGNAL_TABLE, "us-west-2");
        inject(h, "ddb", ddb);
        inject(h, "cooldowns", new HashMap<String, Long>());
        inject(h, "schemeToRule", new HashMap<>());
        inject(h, "lastCatalogLoad", System.currentTimeMillis() + 600_000L);
        inject(h, "processedCount", 0L);
        inject(h, "eventsGenerated", 0L);
        Method load = SafetyProcessor.CatalogDrivenSafetyHandler.class.getDeclaredMethod("loadCatalogs");
        load.setAccessible(true);
        inject(h, "rules", load.invoke(h));
        h.flatMap(json, NO_OP);
        List<String> ids = new ArrayList<>();
        for (Map<String, AttributeValue> put : ddb.puts) ids.add(put.get("event_id").s());
        return ids;
    }

    private static List<Map<String, AttributeValue>> rowsFor(String eventId) {
        List<Map<String, AttributeValue>> out = new ArrayList<>();
        for (Map<String, AttributeValue> r : rows) {
            if (r.containsKey("event_id") && eventId.equals(r.get("event_id").s())) out.add(r);
        }
        assertEquals("seed row " + eventId, 1, out.size());
        return out;
    }

    private static void inject(Object target, String name, Object value) throws Exception {
        Field f = SafetyProcessor.CatalogDrivenSafetyHandler.class.getDeclaredField(name);
        f.setAccessible(true);
        f.set(target, value);
    }

    private static JsonNode readJson(String resource) throws Exception {
        try (InputStream in = MeridianCloudPathCatalogRulesTest.class.getResourceAsStream(resource)) {
            assertNotNull(resource + " not on classpath", in);
            return MAPPER.readTree(new String(in.readAllBytes(), StandardCharsets.UTF_8));
        }
    }

    /** As OEMTelemetryProcessorMeridianFixtureTest.buildManifest (the S3 loader's parse, without S3). */
    @SuppressWarnings("unchecked")
    private static OEMTelemetryProcessor.OEMTransformManifest buildManifest(JsonNode root) {
        OEMTelemetryProcessor.OEMTransformManifest m =
                new OEMTelemetryProcessor.OEMTransformManifest(root.path("source_name").asText("meridian-ev"));
        JsonNode vid = root.path("vehicle_id_extraction");
        m.vehicleIdPath = vid.path("path").asText("vehicleId");
        JsonNode tx = vid.path("transform");
        m.vehicleIdTransform = tx.isNull() || tx.isMissingNode() ? null : tx.asText();
        m.timestampField = root.path("timestamp_field").asText("timestamp");
        m.timestampFormat = root.path("timestamp_format").asText("iso8601");
        for (JsonNode mp : root.path("signal_mappings")) {
            Map<String, Object> valueMap = null;
            if (mp.path("value_map").isObject()) valueMap = MAPPER.convertValue(mp.path("value_map"), Map.class);
            OEMTelemetryProcessor.SignalMapping sm = new OEMTelemetryProcessor.SignalMapping(
                    mp.path("source_signal").asText(null), mp.path("cms_field").asText(),
                    mp.path("source_path").asText(),
                    mp.has("unit_conversion") ? mp.path("unit_conversion").asText() : null,
                    valueMap, mp.path("data_type").asText("float"));
            JsonNode d = mp.path("default_value");
            if (!d.isMissingNode()) {
                if (d.isBoolean()) sm.defaultValue = d.asBoolean();
                else if (d.isInt()) sm.defaultValue = d.asInt();
                else if (d.isNumber()) sm.defaultValue = d.asDouble();
                else sm.defaultValue = d.asText();
            }
            m.addMapping(sm);
        }
        return m;
    }

    /** Scan returns the given event rows for the event table and nothing for the signal table; puts are kept. */
    private static final class FakeDdb implements DynamoDbClient {
        final List<Map<String, AttributeValue>> eventRows;
        final List<Map<String, AttributeValue>> puts = new ArrayList<>();
        FakeDdb(List<Map<String, AttributeValue>> eventRows) { this.eventRows = eventRows; }
        @Override public ScanResponse scan(ScanRequest req) {
            if (EVENT_TABLE.equals(req.tableName())) return ScanResponse.builder().items(eventRows).build();
            return ScanResponse.builder().items(Collections.emptyList()).build();
        }
        @Override public PutItemResponse putItem(PutItemRequest req) {
            puts.add(new HashMap<>(req.item()));
            return PutItemResponse.builder().build();
        }
        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }
}
