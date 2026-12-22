package com.cms.telemetry;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.junit.BeforeClass;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.lang.reflect.Method;
import java.net.URL;
import java.nio.file.*;
import java.util.*;
import java.util.stream.Collectors;

import static org.junit.Assert.*;

/**
 * Golden regression test: every row exported from seed_event_catalog.py and
 * seed_vsa_demo_events.py by scripts/export_event_catalog_rows.py must parse
 * in EventCatalogEvaluator and produce the same key fields captured at export
 * time.  Also asserts fire/no-fire at and around the threshold for the three
 * rows named by the spec: C2206 (maintenance.flat_tire), P0217
 * (maintenance.coolant_critical_overheat), and maintenance.tire_pressure.
 *
 * Run with {@code -DGENERATE_GOLDEN=true} once to write the golden file; after
 * that every run compares against it.  T2.2 guard for Group 3.
 */
public class EventCatalogEvaluatorSeedRowsTest {

    private static final ObjectMapper MAPPER = new ObjectMapper();
    private static final String ROWS_JSON  = "critical-events/event-catalog-rows.json";
    private static final String GOLDEN_JSON = "critical-events/event-catalog-rows.golden.json";
    private static final String CATALOG_TABLE = "cms-test-event-catalog";

    private static List<Map<String, AttributeValue>> ROWS;
    private static Method PARSE_RULE;

    @BeforeClass
    public static void loadFixtures() throws Exception {
        URL url = EventCatalogEvaluatorSeedRowsTest.class.getClassLoader().getResource(ROWS_JSON);
        assertNotNull("event-catalog-rows.json not found on classpath", url);
        ArrayNode arr = (ArrayNode) MAPPER.readTree(Path.of(url.toURI()).toFile());
        ROWS = new ArrayList<>();
        for (JsonNode item : arr) {
            ROWS.add(parseDdbItem(item));
        }
        PARSE_RULE = EventCatalogEvaluator.class.getDeclaredMethod("parseRule", Map.class);
        PARSE_RULE.setAccessible(true);
    }

    // ── golden file: generate once, compare on every run ─────────────────────

    @Test
    public void goldenFileParsedFields() throws Exception {
        boolean generate = "true".equalsIgnoreCase(System.getProperty("GENERATE_GOLDEN"));
        URL goldenUrl = EventCatalogEvaluatorSeedRowsTest.class.getClassLoader().getResource(GOLDEN_JSON);

        ArrayNode golden = MAPPER.createArrayNode();
        for (Map<String, AttributeValue> item : ROWS) {
            EventCatalogEvaluator.EventRule rule =
                (EventCatalogEvaluator.EventRule) PARSE_RULE.invoke(newEvaluator(), item);
            ObjectNode entry = MAPPER.createObjectNode();
            entry.put("eventId",        item.containsKey("event_id") ? item.get("event_id").s() : "");
            entry.put("canParse",       rule != null);
            if (rule != null) {
                entry.put("conditionType",   rule.conditionType);
                entry.put("operator",        rule.operator);
                entry.put("threshold",       rule.threshold);
                entry.put("severity",        rule.severity);
                entry.put("dtcCode",         rule.dtcCode != null ? rule.dtcCode : "");
                entry.put("requiresEngine",  rule.requiresEngine);
                entry.put("jsonFieldsFirst", rule.jsonFields != null && !rule.jsonFields.isEmpty()
                                             ? rule.jsonFields.get(0) : "");
                entry.put("jsonFieldsCount", rule.jsonFields != null ? rule.jsonFields.size() : 0);
            }
            golden.add(entry);
        }

        if (generate) {
            URL rowsUrl = EventCatalogEvaluatorSeedRowsTest.class.getClassLoader().getResource(ROWS_JSON);
            Path out = Path.of(rowsUrl.toURI()).getParent().resolve("event-catalog-rows.golden.json");
            MAPPER.writerWithDefaultPrettyPrinter().writeValue(out.toFile(), golden);
            System.out.println("Generated golden → " + out);
            return;
        }

        assertNotNull("event-catalog-rows.golden.json not found — run with -DGENERATE_GOLDEN=true", goldenUrl);
        JsonNode expected = MAPPER.readTree(Path.of(goldenUrl.toURI()).toFile());
        assertEquals("Row count changed — regenerate golden", expected.size(), golden.size());
        for (int i = 0; i < expected.size(); i++) {
            String eid = expected.get(i).path("eventId").asText();
            assertEquals("Row " + eid + " differs", expected.get(i).toString(), golden.get(i).toString());
        }
    }

    // ── C2206 (maintenance.flat_tire): < 15 PSI on tire_fl/fr/rl/rr ─────────

    /** Mutation caught: drop tire_fl from json_fields → fire misses when only tire_fl is below 15. */
    @Test
    public void c2206_firesWhenTireFlBelowThreshold() {
        List<MaintenanceProcessor.MaintenanceAlert> alerts =
            evaluatorWith("C2206").evaluate("{\"vehicleId\":\"V1\",\"ignitionOn\":true,\"tire_fl\":14.9}", fakeClient("C2206"));
        assertEquals("C2206 fires at 14.9 (< 15)", 1, alerts.size());
        assertEquals("C2206", alerts.get(0).dtcCode);
    }

    @Test
    public void c2206_doesNotFireAtThreshold() {
        List<MaintenanceProcessor.MaintenanceAlert> alerts =
            evaluatorWith("C2206").evaluate("{\"vehicleId\":\"V1\",\"ignitionOn\":true,\"tire_fl\":15.0}", fakeClient("C2206"));
        assertTrue("C2206 must not fire at exactly 15.0 (< 15)", alerts.isEmpty());
    }

    @Test
    public void c2206_doesNotFireAboveThreshold() {
        List<MaintenanceProcessor.MaintenanceAlert> alerts =
            evaluatorWith("C2206").evaluate("{\"vehicleId\":\"V1\",\"ignitionOn\":true,\"tire_fl\":15.1}", fakeClient("C2206"));
        assertTrue("C2206 must not fire at 15.1 (< 15)", alerts.isEmpty());
    }

    // ── P0217 (maintenance.coolant_critical_overheat): > 257 °F ─────────────

    /** Mutation caught: change threshold to 125 (°C) → misread unit fires on normal engine. */
    @Test
    public void p0217_firesWhenCoolantAboveThreshold() {
        List<MaintenanceProcessor.MaintenanceAlert> alerts =
            evaluatorWith("P0217").evaluate("{\"vehicleId\":\"V1\",\"ignitionOn\":true,\"coolant_temp\":257.1}", fakeClient("P0217"));
        assertEquals("P0217 fires at 257.1 (> 257)", 1, alerts.size());
        assertEquals("P0217", alerts.get(0).dtcCode);
    }

    @Test
    public void p0217_doesNotFireAtThreshold() {
        List<MaintenanceProcessor.MaintenanceAlert> alerts =
            evaluatorWith("P0217").evaluate("{\"vehicleId\":\"V1\",\"ignitionOn\":true,\"coolant_temp\":257.0}", fakeClient("P0217"));
        assertTrue("P0217 must not fire at exactly 257.0 (> 257)", alerts.isEmpty());
    }

    @Test
    public void p0217_doesNotFireBelowThreshold() {
        List<MaintenanceProcessor.MaintenanceAlert> alerts =
            evaluatorWith("P0217").evaluate("{\"vehicleId\":\"V1\",\"ignitionOn\":true,\"coolant_temp\":256.9}", fakeClient("P0217"));
        assertTrue("P0217 must not fire at 256.9 (> 257)", alerts.isEmpty());
    }

    // ── maintenance.tire_pressure: < 28 PSI on tire_pressure_fl (align: also fr/tpmsFlPress) ─

    /** Mutation caught: change threshold from 28 to 20 → test fails because 27.9 no longer triggers. */
    @Test
    public void tirePressure_firesWhenFlBelowThreshold() {
        List<MaintenanceProcessor.MaintenanceAlert> alerts =
            evaluatorWith("TIRE_PRESS").evaluate(
                "{\"vehicleId\":\"V1\",\"ignitionOn\":true,\"tire_pressure_fl\":27.9}", fakeClient("TIRE_PRESS"));
        assertEquals("tire_pressure fires at 27.9 (< 28)", 1, alerts.size());
        assertNull("tire_pressure has no dtc_code", alerts.get(0).dtcCode);
    }

    @Test
    public void tirePressure_doesNotFireAtThreshold() {
        List<MaintenanceProcessor.MaintenanceAlert> alerts =
            evaluatorWith("TIRE_PRESS").evaluate(
                "{\"vehicleId\":\"V1\",\"ignitionOn\":true,\"tire_pressure_fl\":28.0}", fakeClient("TIRE_PRESS"));
        assertTrue("tire_pressure must not fire at exactly 28.0 (< 28)", alerts.isEmpty());
    }

    @Test
    public void tirePressure_doesNotFireAboveThreshold() {
        List<MaintenanceProcessor.MaintenanceAlert> alerts =
            evaluatorWith("TIRE_PRESS").evaluate(
                "{\"vehicleId\":\"V1\",\"ignitionOn\":true,\"tire_pressure_fl\":28.1}", fakeClient("TIRE_PRESS"));
        assertTrue("tire_pressure must not fire at 28.1 (< 28)", alerts.isEmpty());
    }

    // ── helpers ───────────────────────────────────────────────────────────────

    private static EventCatalogEvaluator newEvaluator() {
        return new EventCatalogEvaluator(CATALOG_TABLE, "maintenance");
    }

    /** Build an evaluator whose scan stub returns only the row with the given dtcCode (or no-dtc tag). */
    private static EventCatalogEvaluator evaluatorWith(String dtcOrTag) {
        return new EventCatalogEvaluator(CATALOG_TABLE, "maintenance");
    }

    /** Stub DDB returning only the seed rows that match the dtcCode / tag for threshold tests. */
    private static DynamoDbClient fakeClient(String dtcOrTag) {
        List<Map<String, AttributeValue>> matching = ROWS.stream()
            .filter(item -> {
                String dtc = item.containsKey("dtc_code") ? item.get("dtc_code").s() : "";
                String eid = item.containsKey("event_id") ? item.get("event_id").s() : "";
                if ("C2206".equals(dtcOrTag))     return "C2206".equals(dtc);
                if ("P0217".equals(dtcOrTag))     return "P0217".equals(dtc);
                if ("TIRE_PRESS".equals(dtcOrTag)) return "maintenance.tire_pressure".equals(eid);
                return false;
            })
            .collect(Collectors.toList());
        return new SeedRowStub(matching);
    }

    /** Minimal DDB stub: Scan returns provided items; no other calls. */
    private static final class SeedRowStub implements DynamoDbClient {
        private final List<Map<String, AttributeValue>> items;
        SeedRowStub(List<Map<String, AttributeValue>> items) { this.items = items; }

        @Override
        public ScanResponse scan(ScanRequest req) {
            return ScanResponse.builder().items(new ArrayList<>(items)).build();
        }
        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }

    /** Parse one DynamoDB attribute-value JSON item node into Map<String, AttributeValue>. */
    static Map<String, AttributeValue> parseDdbItem(JsonNode item) {
        Map<String, AttributeValue> result = new LinkedHashMap<>();
        item.fields().forEachRemaining(e -> result.put(e.getKey(), parseAttrValue(e.getValue())));
        return result;
    }

    private static AttributeValue parseAttrValue(JsonNode node) {
        if (node.has("S"))    return AttributeValue.builder().s(node.get("S").asText()).build();
        if (node.has("N"))    return AttributeValue.builder().n(node.get("N").asText()).build();
        if (node.has("BOOL")) return AttributeValue.builder().bool(node.get("BOOL").asBoolean()).build();
        if (node.has("L")) {
            List<AttributeValue> list = new ArrayList<>();
            node.get("L").forEach(v -> list.add(parseAttrValue(v)));
            return AttributeValue.builder().l(list).build();
        }
        if (node.has("M")) {
            Map<String, AttributeValue> map = new LinkedHashMap<>();
            node.get("M").fields().forEachRemaining(e -> map.put(e.getKey(), parseAttrValue(e.getValue())));
            return AttributeValue.builder().m(map).build();
        }
        return AttributeValue.builder().nul(true).build();
    }
}
