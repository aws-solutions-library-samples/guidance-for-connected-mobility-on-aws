package com.cms.telemetry;

import org.junit.Before;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.util.*;
import java.util.stream.Collectors;

import static org.junit.Assert.*;

/**
 * A 0 PSI tire reading from a parked or asleep car is no reading: the tire rules count 0 only
 * while the car is moving (numeric {@code speed} > 0), ignition on or not. Non-zero tire readings
 * and non-tire fields keep the old rule (0 on a "<" rule skipped only with the engine off).
 * CMS issue 2026-12-09-flat-tire-follow-ons item 2; decision 2026-12-12
 * (issues/2026-12-10-knickknacks-cms-batch/decisions.md item 3).
 *
 * The flat-tire row is the seeded one (seed_vsa_demo_events.py maintenance.flat_tire, C2206,
 * {@code < 15}); the wheel names are align_event_catalog_signals.py DESIRED maintenance.tire_pressure.
 */
public class EventCatalogEvaluatorParkedZeroTest {

    private static final String CATALOG = "cms-test-event-catalog";
    private static final String FLAT = "maintenance.flat_tire";

    /** align_event_catalog_signals.py DESIRED maintenance.tire_pressure "simple" (= flat_tire json_fields). */
    private static final List<String> DESIRED_TIRE_FIELDS = List.of(
            "tire_pressure_fl", "tire_pressure_fr", "tire_pressure_rl", "tire_pressure_rr",
            "tire_fl", "tire_fr", "tire_rl", "tire_rr");

    private StubDdb ddb;

    @Before
    public void setUp() {
        ddb = new StubDdb();
        ddb.catalog.add(rule("maintenance.flat_tire", DESIRED_TIRE_FIELDS, "<", "15", 4, "C2206"));
        ddb.catalog.add(rule("maintenance.low_oil_pressure", List.of("oilPressure"), "<", "20", 3, "P0524"));
    }

    // ── tire 0 PSI: a reading only while moving ──────────────────────────────────

    /** Mutation caught: M1 (moving check dropped). Ignition on, speed 0: idling or parked with ignition on. */
    @Test
    public void zeroTireWithIgnitionOnAndSpeedZeroIsNoReading() {
        assertEquals(List.of(), codes(eval("\"ignitionOn\":true,\"speed\":0,\"tire_pressure_fl\":0.0")));
        assertEquals(List.of(), codes(eval("\"engineRPM\":800,\"speed\":0.0,\"tire_fl\":0.0")));
    }

    /** Mutation caught: M2 ({@code speed >= 0}). */
    @Test
    public void speedExactlyZeroIsNotMoving() {
        assertEquals(List.of(), codes(eval("\"ignitionOn\":false,\"speed\":0.0,\"tire_fl\":0.0")));
    }

    /** Mutation caught: M5 (missing speed treated as moving). Non-numeric speed is not moving either. */
    @Test
    public void missingOrNonNumericSpeedIsNotMoving() {
        assertEquals(List.of(), codes(eval("\"ignitionOn\":true,\"tire_pressure_rr\":0.0")));
        assertEquals(List.of(), codes(eval("\"ignitionOn\":true,\"speed\":\"62\",\"tire_pressure_rr\":0.0")));
        assertEquals(List.of(), codes(eval("\"ignitionOn\":true,\"speed\":null,\"tire_pressure_rr\":0.0")));
        assertEquals(List.of(), codes(eval("\"ignitionOn\":true,\"speed\":-3,\"tire_pressure_rr\":0.0")));
    }

    /** Moving + 0.0 still raises the flat tire, whatever the ignition says, on every DESIRED wheel name. */
    @Test
    public void zeroTireWhileMovingRaisesTheFlatTire() {
        for (String f : DESIRED_TIRE_FIELDS) {
            assertEquals(f, List.of("C2206"), codes(eval("\"ignitionOn\":true,\"speed\":62.0,\"" + f + "\":0.0")));
            assertEquals(f, List.of("C2206"), codes(eval("\"ignitionOn\":false,\"speed\":0.5,\"" + f + "\":0.0")));
        }
    }

    /** Every DESIRED wheel name is skipped at 0 when parked (the field test covers them all). */
    @Test
    public void zeroTireWhileParkedIsNoReadingOnEveryDesiredName() {
        for (String f : DESIRED_TIRE_FIELDS) {
            assertEquals(f, List.of(), codes(eval("\"ignitionOn\":true,\"speed\":0,\"" + f + "\":0.0")));
        }
    }

    /** Mutation caught: M4 (moving rule applied to non-zero tire readings). Parked 8 PSI still alerts. */
    @Test
    public void lowNonZeroTireWhileParkedStillRaises() {
        assertEquals(List.of("C2206"), codes(eval("\"ignitionOn\":false,\"speed\":0,\"tire_pressure_fl\":8.0")));
        assertEquals(List.of("C2206"), codes(eval("\"tire_pressure_rr\":8.0")));
    }

    // ── non-tire fields: unchanged ───────────────────────────────────────────────

    /** Mutation caught: M3 (moving rule applied to every field). oilPressure 0, engine on, speed 0 alerts. */
    @Test
    public void nonTireZeroKeepsTheEngineRule() {
        assertEquals("engine off: skipped", List.of(),
                codes(eval("\"ignitionOn\":false,\"speed\":0,\"oilPressure\":0.0")));
        assertEquals("engine on, parked: alert as today", List.of("P0524"),
                codes(eval("\"ignitionOn\":true,\"speed\":0,\"oilPressure\":0.0")));
        assertEquals("engineRPM > 0, no speed: alert as today", List.of("P0524"),
                codes(eval("\"engineRPM\":750,\"oilPressure\":0.0")));
    }

    // ── the field test ───────────────────────────────────────────────────────────

    @Test
    public void tirePressureFieldTest() {
        for (String f : DESIRED_TIRE_FIELDS) assertTrue(f, EventCatalogEvaluator.isTirePressureField(f));
        for (String f : List.of("tpmsFlPress", "TPMS_RR", "TIRE_PRESSURE_FL", "TIRESflPRESSURE"))
            assertTrue(f, EventCatalogEvaluator.isTirePressureField(f));
        for (String f : List.of("oilPressure", "fuel_pressure", "tire_tread_fl", "ltTireTread", "tireTemp",
                "batteryVoltage", "speed", "tire_fl_temp"))
            assertFalse(f, EventCatalogEvaluator.isTirePressureField(f));
    }

    // ── a parked 0 says nothing either way: no clear reading ────────────────────

    /**
     * Security review leftovers cycle 1 W: one wheel at a parked 0 and three normal must not count as a
     * clear reading, or an open flat-tire episode auto-clears C2206 on a car stopped with the flat.
     * Mutation caught: the skipped-zero flag dropped from the return.
     */
    @Test
    public void aParkedZeroWheelBlocksTheClearReading() {
        String others = ",\"tire_pressure_fr\":32.0,\"tire_pressure_rl\":32.0,\"tire_pressure_rr\":32.0";
        assertFalse(clears("\"ignitionOn\":true,\"speed\":0,\"tire_pressure_fl\":0.0" + others).contains(FLAT));
        assertFalse("no speed field", clears("\"ignitionOn\":true,\"tire_pressure_fl\":0.0" + others).contains(FLAT));
        assertFalse("ignition off", clears("\"ignitionOn\":false,\"speed\":0,\"tire_fl\":0.0"
                + ",\"tire_fr\":33.0").contains(FLAT));
    }

    /** Four normal wheels on a parked car still read clear; a moving 0 still raises (no clear). */
    @Test
    public void normalWheelsStillClearAndAMovingZeroStillRaises() {
        String others = ",\"tire_pressure_fr\":32.0,\"tire_pressure_rl\":32.0,\"tire_pressure_rr\":32.0";
        assertTrue(clears("\"ignitionOn\":true,\"speed\":0,\"tire_pressure_fl\":31.0" + others)
                .contains(FLAT));
        Set<String> clearOut = new HashSet<>();
        assertEquals(List.of("C2206"), codes(new EventCatalogEvaluator(CATALOG).evaluate(
                "{\"vehicleId\":\"VEH-1\",\"timestamp\":1794085555935,\"speed\":40,\"tire_pressure_fl\":0.0"
                        + others + "}", ddb, clearOut)));
        assertFalse(clearOut.contains(FLAT));
    }

    /** Non-tire zeros keep their old clear behaviour: engine off, a skipped 0 is simply no reading. */
    @Test
    public void nonTireSkippedZeroIsUnchanged() {
        assertFalse(clears("\"ignitionOn\":false,\"oilPressure\":0.0").contains("maintenance.low_oil_pressure"));
        assertTrue(clears("\"ignitionOn\":true,\"oilPressure\":40.0").contains("maintenance.low_oil_pressure"));
        ddb.catalog.add(rule("maintenance.two_pressures", List.of("fuel_pressure", "oilPressure"), "<", "20", 2, "P0087"));
        assertTrue("engine off: the skipped 0 does not block the other field's clear (non-tire unchanged)",
                clears("\"ignitionOn\":false,\"fuel_pressure\":0.0,\"oilPressure\":40.0").contains("maintenance.two_pressures"));
    }

    // ── helpers ──────────────────────────────────────────────────────────────────

    private Set<String> clears(String fields) {
        Set<String> clearOut = new HashSet<>();
        new EventCatalogEvaluator(CATALOG).evaluate(
                "{\"vehicleId\":\"VEH-1\",\"timestamp\":1794085555935," + fields + "}", ddb, clearOut);
        return clearOut;
    }

    private List<MaintenanceProcessor.MaintenanceAlert> eval(String fields) {
        return new EventCatalogEvaluator(CATALOG).evaluate(
                "{\"vehicleId\":\"VEH-1\",\"timestamp\":1794085555935," + fields + "}", ddb);
    }

    private static List<String> codes(List<MaintenanceProcessor.MaintenanceAlert> alerts) {
        return alerts.stream().map(a -> a.dtcCode).collect(Collectors.toList());
    }

    private static Map<String, AttributeValue> rule(String eventId, List<String> fields, String op, String threshold,
                                                    int severity, String dtc) {
        Map<String, AttributeValue> r = new HashMap<>();
        r.put("event_id", s(eventId));
        r.put("category", s("maintenance"));
        r.put("description", s(eventId));
        r.put("condition_type", s("simple"));
        r.put("threshold_operator", s(op));
        r.put("threshold_value", AttributeValue.builder().n(threshold).build());
        r.put("severity", AttributeValue.builder().n(String.valueOf(severity)).build());
        r.put("dtc_code", s(dtc));
        r.put("json_fields", AttributeValue.builder().l(fields.stream().map(EventCatalogEvaluatorParkedZeroTest::s)
                .collect(Collectors.toList())).build());
        return r;
    }

    private static AttributeValue s(String v) { return AttributeValue.builder().s(v).build(); }

    /** Catalog Scan only. */
    private static final class StubDdb implements DynamoDbClient {
        final List<Map<String, AttributeValue>> catalog = new ArrayList<>();

        @Override
        public ScanResponse scan(ScanRequest req) {
            assertEquals(CATALOG, req.tableName());
            return ScanResponse.builder().items(new ArrayList<>(catalog)).build();
        }

        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }
}
