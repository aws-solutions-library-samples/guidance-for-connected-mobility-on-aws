package com.cms.telemetry;

import org.junit.Test;

import java.lang.reflect.Method;

import static org.junit.Assert.*;

/**
 * FW records carry a {@code signalTimes} map whose keys repeat the top-level field names with
 * epoch-ms numbers. TripProcessor's field lookup must read the top-level value, never the
 * timestamp: before the fix, {@code "ignitionOn":true} parsed as false (the number search found
 * {@code signalTimes.ignitionOn} first), so FWE cars never opened a trip.
 * Issue 2026-12-11-mrdn-fwe-drives-write-no-cms-trips.
 */
public class TripProcessorSignalTimesTest {

    /** Shape of a cms-telemetry-trips record from FWTelemetryProcessor (staging, 2026-12-11). */
    private static final String FW_RECORD =
        "{\"vehicleId\":\"MRDN0000000000003\",\"vin\":\"MRDN0000000000003\"," +
        "\"timestamp\":1796950662395,\"source\":\"fleetwise\",\"messageType\":\"TELEMETRY\"," +
        "\"decoderManifest\":\"meridian-azimuth-v1\",\"campaignSyncId\":\"cms-fleet-gps-10s\"," +
        "\"signals\":{\"Vehicle.CMS.Powertrain.IgnitionOn\":1.0,\"Vehicle.Speed\":21.7}," +
        "\"ignitionOn\":true,\"speed\":21.7,\"lat\":47.60609,\"lng\":-122.33291," +
        "\"deceleration\":-0.1," +
        "\"signalTimes\":{\"ignitionOn\":1796950657837,\"speed\":1796950657837," +
        "\"lat\":1796950657837,\"lng\":1796950657837,\"acceleration\":1796950657837," +
        "\"deceleration\":1796950657837,\"timestamp\":1796950657837}}";

    private Object sink() {
        return new TripProcessor.TripDynamoDBSink("test");
    }

    private TripProcessor.TelemetryData parse(Object sink, String json) throws Exception {
        Method m = TripProcessor.TripDynamoDBSink.class.getDeclaredMethod("parseJson", String.class);
        m.setAccessible(true);
        return (TripProcessor.TelemetryData) m.invoke(sink, json);
    }

    private double parseDouble(Object sink, String json, String field) throws Exception {
        Method m = TripProcessor.TripDynamoDBSink.class.getDeclaredMethod(
            "parseDoubleFromJson", String.class, String.class);
        m.setAccessible(true);
        return (double) m.invoke(sink, json, field);
    }

    @Test
    public void fwRecord_ignitionOnTrue_isNotShadowedBySignalTimes() throws Exception {
        TripProcessor.TelemetryData d = parse(sink(), FW_RECORD);
        assertEquals("MRDN0000000000003", d.vehicleId);
        assertNotNull("ignitionOn parsed", d.ignitionOn);
        assertTrue("top-level ignitionOn:true must parse as ignition on", d.ignitionOn);
        assertEquals(Long.valueOf(1796950662395L), d.timestamp);
        assertEquals(21.7, d.speed, 1e-9);
        assertEquals(47.60609, d.lat, 1e-9);
        assertEquals(-122.33291, d.lng, 1e-9);
    }

    @Test
    public void fwRecord_ignitionOff_parsesFalse() throws Exception {
        String off = FW_RECORD.replace("\"ignitionOn\":true", "\"ignitionOn\":false");
        TripProcessor.TelemetryData d = parse(sink(), off);
        assertNotNull(d.ignitionOn);
        assertFalse(d.ignitionOn);
    }

    @Test
    public void fwRecord_withoutTopLevelIgnition_doesNotReadSignalTimes() throws Exception {
        String noIgn = FW_RECORD.replace("\"ignitionOn\":true,", "");
        TripProcessor.TelemetryData d = parse(sink(), noIgn);
        assertNull("no ignition state when only signalTimes names it", d.ignitionOn);
    }

    @Test
    public void scoringFields_neverReadSignalTimes() throws Exception {
        Object s = sink();
        assertEquals(-0.1, parseDouble(s, FW_RECORD, "deceleration"), 1e-9);
        // acceleration exists only in signalTimes: must read as absent (0.0), not an epoch
        assertEquals(0.0, parseDouble(s, FW_RECORD, "acceleration"), 1e-9);
    }

    @Test
    public void nestedOnlyField_stillFound_outsideSignalTimes() throws Exception {
        String nested = "{\"vehicleId\":\"V1\",\"location\":{\"lat\":10.5,\"lng\":20.25}," +
            "\"ignitionOn\":true,\"timestamp\":5}";
        TripProcessor.TelemetryData d = parse(sink(), nested);
        assertEquals(10.5, d.lat, 1e-9);
        assertEquals(20.25, d.lng, 1e-9);
    }

    @Test
    public void unparseableRecord_fallsBackToRegexScan() throws Exception {
        String broken = "{\"vehicleId\":\"V2\",\"ignitionOn\":true,\"timestamp\":7,";
        TripProcessor.TelemetryData d = parse(sink(), broken);
        assertEquals("V2", d.vehicleId);
        assertTrue(d.ignitionOn);
    }

    private static String record(String vin, boolean ign, double lat, double decel) {
        return "{\"vehicleId\":\"" + vin + "\",\"ignitionOn\":" + ign + ",\"timestamp\":1000," +
            "\"lat\":" + lat + ",\"lng\":1.5,\"deceleration\":" + decel +
            ",\"signalTimes\":{\"ignitionOn\":99,\"lat\":99}}";
    }

    @Test
    public void oneSink_secondRecord_readsItsOwnFields_evenAfterAnOlderRecordIsRescored() throws Exception {
        Object s = sink();
        String a = record("CAR-A", true, 10.0, -1.0);
        String b = record("CAR-B", false, 20.0, -2.0);
        TripProcessor.TelemetryData da = parse(s, a);
        assertEquals("CAR-A", da.vehicleId);
        TripProcessor.TelemetryData db = parse(s, b);
        assertEquals("CAR-B", db.vehicleId);
        assertFalse(db.ignitionOn);
        assertEquals(20.0, db.lat, 1e-9);
        // the delayed rescore reads an older record through the same sink
        assertEquals(-1.0, parseDouble(s, a, "deceleration"), 1e-9);
        assertEquals(-2.0, parseDouble(s, b, "deceleration"), 1e-9);
        TripProcessor.TelemetryData db2 = parse(s, b);
        assertEquals("CAR-B", db2.vehicleId);
        assertEquals(20.0, db2.lat, 1e-9);
    }

    @Test
    public void oneSink_twoThreads_neverMixRecords() throws Exception {
        Object s = sink();
        String a = record("CAR-A", true, 10.0, -1.0);
        String b = record("CAR-B", false, 20.0, -2.0);
        java.util.concurrent.atomic.AtomicReference<String> bad = new java.util.concurrent.atomic.AtomicReference<>();
        Thread rescore = new Thread(() -> {
            try {
                for (int i = 0; i < 20_000 && bad.get() == null; i++) {
                    double v = parseDouble(s, a, "deceleration");
                    if (v != -1.0) bad.set("rescore read " + v + " for CAR-A");
                }
            } catch (Exception e) { bad.set(e.toString()); }
        });
        rescore.start();
        for (int i = 0; i < 20_000 && bad.get() == null; i++) {
            TripProcessor.TelemetryData d = parse(s, b);
            if (!"CAR-B".equals(d.vehicleId) || d.lat != 20.0) bad.set("task read " + d.vehicleId + " " + d.lat);
        }
        rescore.join();
        assertNull(bad.get(), bad.get());
    }
}
