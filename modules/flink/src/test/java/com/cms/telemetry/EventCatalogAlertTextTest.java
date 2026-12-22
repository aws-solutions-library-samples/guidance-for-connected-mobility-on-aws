package com.cms.telemetry;

import org.apache.flink.util.Collector;
import org.junit.After;
import org.junit.Before;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.lang.reflect.Field;
import java.util.*;

import static org.junit.Assert.*;

/**
 * A catalog threshold alert stores the catalog's words as its text and the reading apart.
 * CMS issue 2026-12-08-alert-text-engineering-suffix (backlog row "Alert text suffix"): the
 * evaluator appended " — tire_pressure_fl &lt; 15.0 (actual: 8.0)" to the text, and the owner
 * app's Home showed it. Owner and driver surfaces read the dtc-history {@code description}
 * directly (AVX api-vehicle-context), so the text is fixed where it is written; the fleet routes
 * append {@code triggerDetail} back (main_api dtc_text.fleet_reading_text).
 *
 * The rule row is the live flat-tire row's shape (cms-staging-event-catalog, CMS spec
 * 2026-12-08-cms-flat-tire-p0-catalog).
 */
public class EventCatalogAlertTextTest {

    private static final String CATALOG = "cms-test-event-catalog";
    private static final String VEHICLES = "cms-test-storage-vehicles";
    private static final String ALERTS_TABLE = "cms-test-storage-maintenance-alerts";
    private static final String TRIPS_TABLE = "cms-test-storage-trips";
    private static final String WORDS = "Tire pressure critically low — pull over safely";
    private static final String VID = "MRDN0000000000003";
    private static final Collector<String> NO_OP = new Collector<String>() {
        @Override public void collect(String r) {}
        @Override public void close() {}
    };

    private RegistryFake fake;

    @Before
    public void setUp() throws Exception {
        clearStaticCaches();
        fake = new RegistryFake();
        fake.catalog.add(simpleRule("maintenance.flat_tire", WORDS, "tire_pressure_fl", "<", "15", 4, "C2206"));
        fake.fuelTypes.put(VID, "electric");
    }

    @After
    public void tearDown() throws Exception {
        assertEquals(Collections.emptyList(), fake.validationErrors);
        clearStaticCaches();
    }

    // ── evaluator ────────────────────────────────────────────────────────────────

    /** Mutation caught: the reading appended to the message again. */
    @Test
    public void simpleRuleAlertTextIsTheCatalogWordsAndTheReadingRidesApart() {
        EventCatalogEvaluator ev = new EventCatalogEvaluator(CATALOG, "maintenance", null);
        List<MaintenanceProcessor.MaintenanceAlert> alerts = ev.evaluate(msg(VID, 1_794_400_000_000L, 8.0), fake);
        assertEquals(1, alerts.size());
        MaintenanceProcessor.MaintenanceAlert a = alerts.get(0);
        assertEquals(WORDS, a.message);
        assertEquals("tire_pressure_fl < 15.0 (actual: 8.0)", a.triggerDetail);
        // The structured fields the alert row already carried are unchanged.
        assertEquals("tire_pressure_fl", a.triggerField);
        assertEquals("tire_pressure_fl < 15.0", a.triggerCondition);
        assertEquals(8.0, a.currentValue, 0.0);
        assertEquals("C2206", a.dtcCode);
    }

    /** The reading keeps the old suffix's exact format: one decimal, the threshold as Java prints it. */
    @Test
    public void readingTextFormat() {
        assertEquals("coolant_temp > 257.0 (actual: 260.4)",
                EventCatalogEvaluator.readingText("coolant_temp", ">", 257.0, 260.44));
        assertEquals("tire_pressure_fl < 15.0 (actual: -0.0)",
                EventCatalogEvaluator.readingText("tire_pressure_fl", "<", 15.0, -0.04));
    }

    /** Composite rules never had a suffix: text unchanged, no reading. */
    @Test
    public void compositeRuleTextIsUnchangedAndCarriesNoReading() {
        Map<String, AttributeValue> r = new HashMap<>();
        r.put("event_id", s("maintenance.composite_test"));
        r.put("category", s("maintenance"));
        r.put("description", s("Composite words"));
        r.put("condition_type", s("composite"));
        r.put("severity", AttributeValue.builder().n("2").build());
        r.put("dtc_code", s("P0128"));
        r.put("json_fields", AttributeValue.builder().l(s("coolant_temp")).build());
        r.put("composite_condition", AttributeValue.builder().m(Map.of(
                "logic", s("AND"),
                "conditions", AttributeValue.builder().l(AttributeValue.builder().m(Map.of(
                        "signal", s("coolant_temp"), "operator", s(">"),
                        "value", AttributeValue.builder().n("100").build())).build()).build())).build());
        fake.catalog.clear();
        fake.catalog.add(r);
        EventCatalogEvaluator ev = new EventCatalogEvaluator(CATALOG, "maintenance", null);
        String m = "{\"vehicleId\":\"" + VID + "\",\"timestamp\":1,\"ignitionOn\":true,\"coolant_temp\":120.0}";
        List<MaintenanceProcessor.MaintenanceAlert> alerts = ev.evaluate(m, fake);
        assertEquals(1, alerts.size());
        assertEquals("Composite words", alerts.get(0).message);
        assertNull(alerts.get(0).triggerDetail);
    }

    // ── stored rows (the handler's real write path, against the dtc-history fake) ──

    /** Mutations caught: the reading not stored on the dtc row; not stored on the alert row. */
    @Test
    public void dtcRowAndAlertRowStoreTheWordsAndTheReadingApart() throws Exception {
        handler().flatMap(msg(VID, 1_794_400_000_000L, 8.0), NO_OP);

        List<Map<String, AttributeValue>> rows = fake.activeRowsWithCode(VID, "C2206");
        assertEquals(1, rows.size());
        assertEquals(WORDS, str(rows.get(0), "description"));
        assertEquals("tire_pressure_fl < 15.0 (actual: 8.0)", str(rows.get(0), "triggerDetail"));

        List<Map<String, AttributeValue>> alerts = new ArrayList<>(fake.alerts.values());
        assertEquals(1, alerts.size());
        assertEquals(WORDS, str(alerts.get(0), "message"));
        assertEquals("tire_pressure_fl < 15.0 (actual: 8.0)", str(alerts.get(0), "triggerDetail"));
        assertEquals("tire_pressure_fl < 15.0", str(alerts.get(0), "triggerCondition"));
    }

    /**
     * A row written before the fix ("words — reading" text) is cleaned by the next report, and
     * the reading follows the newest report. Mutation caught: triggerDetail skipped on update.
     */
    @Test
    public void aLaterReportRewritesAnOldSuffixedRowAndRefreshesTheReading() throws Exception {
        long t0 = 1_794_400_000_000L;
        Map<String, AttributeValue> old = new HashMap<>();
        old.put("vehicleId", s(VID));
        old.put("timestamp", n(String.valueOf(t0)));
        old.put("dtcId", s("ab12cd34"));
        old.put("code", s("C2206"));
        old.put("activeCode", s("C2206"));
        old.put("status", s("ACTIVE"));
        old.put("severity", s("CRITICAL"));
        old.put("source", s("flink-maintenance-processor"));
        old.put("description", s(WORDS + " — tire_pressure_fl < 15.0 (actual: 8.0)"));
        old.put("firstSeenAt", n(String.valueOf(t0)));
        old.put("lastSeenAt", n(String.valueOf(t0)));
        old.put("occurrenceCount", n("1"));
        old.put("alertedSeverity", s("CRITICAL"));
        fake.dtc.computeIfAbsent(VID, k -> new TreeMap<>()).put(t0, old);
        // A second row of another car, already in the new form with an older reading: the next
        // report must replace the reading (review c1 W2, mutant M1b if_not_exists on update).
        String vid2 = "MRDN0000000000004";
        fake.fuelTypes.put(vid2, "electric");
        Map<String, AttributeValue> cur = new HashMap<>(old);
        cur.put("vehicleId", s(vid2));
        cur.put("dtcId", s("ef56ab78"));
        cur.put("description", s(WORDS));
        cur.put("triggerDetail", s("tire_pressure_fl < 15.0 (actual: 9.0)"));
        fake.dtc.computeIfAbsent(vid2, k -> new TreeMap<>()).put(t0, cur);

        handler().flatMap(msg(VID, t0 + 60_000L, 6.5), NO_OP);

        List<Map<String, AttributeValue>> rows = fake.activeRowsWithCode(VID, "C2206");
        assertEquals("updated in place, not duplicated", 1, rows.size());
        assertEquals(WORDS, str(rows.get(0), "description"));
        assertEquals("tire_pressure_fl < 15.0 (actual: 6.5)", str(rows.get(0), "triggerDetail"));
        assertEquals("ab12cd34", str(rows.get(0), "dtcId"));

        handler().flatMap(msg(vid2, t0 + 60_000L, 6.5), NO_OP);
        List<Map<String, AttributeValue>> rows2 = fake.activeRowsWithCode(vid2, "C2206");
        assertEquals(1, rows2.size());
        assertEquals("the stored reading is replaced, not kept",
                "tire_pressure_fl < 15.0 (actual: 6.5)", str(rows2.get(0), "triggerDetail"));
        assertEquals(WORDS, str(rows2.get(0), "description"));
    }

    // ── helpers ──────────────────────────────────────────────────────────────────

    private static String msg(String vid, long ts, double flPsi) {
        return "{\"vehicleId\":\"" + vid + "\",\"timestamp\":" + ts + ",\"ignitionOn\":true"
                + ",\"tire_pressure_fl\":" + flPsi + ",\"odometer\":860}";
    }

    private static Map<String, AttributeValue> simpleRule(String eventId, String words, String field, String op,
                                                          String threshold, int severity, String dtc) {
        Map<String, AttributeValue> r = new HashMap<>();
        r.put("event_id", s(eventId));
        r.put("category", s("maintenance"));
        r.put("description", s(words));
        r.put("condition_type", s("simple"));
        r.put("threshold_operator", s(op));
        r.put("threshold_value", n(threshold));
        r.put("severity", n(String.valueOf(severity)));
        r.put("dtc_code", s(dtc));
        r.put("json_fields", AttributeValue.builder().l(s(field)).build());
        return r;
    }

    private static AttributeValue s(String v) { return AttributeValue.builder().s(v).build(); }
    private static AttributeValue n(String v) { return AttributeValue.builder().n(v).build(); }

    /** The attribute's string, or null when absent: a missing attribute fails the assertion, not an NPE. */
    private static String str(Map<String, AttributeValue> row, String key) {
        AttributeValue v = row.get(key);
        return v == null ? null : v.s();
    }

    private MaintenanceProcessor.MaintenanceHandler handler() throws Exception {
        MaintenanceProcessor.MaintenanceHandler h = new MaintenanceProcessor.MaintenanceHandler(ALERTS_TABLE, null, TRIPS_TABLE);
        Field f = MaintenanceProcessor.MaintenanceHandler.class.getDeclaredField("dynamoDbClient");
        f.setAccessible(true);
        f.set(h, fake);
        return h;
    }

    private static void clearStaticCaches() throws Exception {
        for (String name : List.of("DTC_CODE_TO_EVENT_ID_CACHE", "DTC_SEVERITY_CACHE_MP", "TRIP_CACHE")) {
            Field f = MaintenanceProcessor.MaintenanceHandler.class.getDeclaredField(name);
            f.setAccessible(true);
            Object v = f.get(null);
            if (v instanceof Map && !java.lang.reflect.Modifier.isVolatile(f.getModifiers())) ((Map<?, ?>) v).clear();
            else f.set(null, null);
        }
    }

    /** The shared dtc-history fake, plus GetItem on the registry (projection fuelType). */
    private static final class RegistryFake extends FakeDtcDynamoDb {
        final Map<String, String> fuelTypes = new HashMap<>();

        @Override
        public GetItemResponse getItem(GetItemRequest req) {
            if (req.tableName() != null && req.tableName().endsWith("-storage-vehicles")) {
                assertEquals(VEHICLES, req.tableName());
                String ft = fuelTypes.get(req.key().get("vehicleId").s());
                return ft == null ? GetItemResponse.builder().build()
                        : GetItemResponse.builder().item(Map.of("fuelType", s(ft))).build();
            }
            return super.getItem(req);
        }
    }
}
