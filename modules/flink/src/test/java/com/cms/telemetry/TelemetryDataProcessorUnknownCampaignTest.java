package com.cms.telemetry;

import com.cms.telemetry.TelemetryDataProcessor.Outcome;
import com.cms.telemetry.TelemetryDataProcessor.TelemetryTableFilter;
import com.cms.telemetry.TelemetryDataProcessor.UnknownCampaignReport;
import org.apache.flink.api.common.functions.RuntimeContext;
import org.apache.flink.configuration.Configuration;
import org.apache.flink.metrics.Counter;
import org.apache.flink.metrics.MetricGroup;
import org.apache.flink.metrics.SimpleCounter;
import org.apache.flink.metrics.groups.OperatorMetricGroup;
import org.junit.Test;

import java.lang.reflect.Proxy;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertSame;
import static org.junit.Assert.assertTrue;

/**
 * Frames of unknown campaigns are dropped with a WARN line and a counter, not silently (issue
 * {@code 2026-11-08-flink-unknown-campaign-drops-silent}); campaigns another processor reads are
 * dropped without either; which records are kept does not change.
 */
public class TelemetryDataProcessorUnknownCampaignTest {

    private static String fleetwise(String campaignSyncId) {
        return "{\"vehicleId\":\"MRDAZ01S0PC00G16K\",\"vin\":\"MRDAZ01S0PC00G16K\","
                + "\"timestamp\":1794080000000,\"source\":\"fleetwise\",\"messageType\":\"TELEMETRY\","
                + "\"decoderManifest\":\"meridian-azimuth-v1\",\"campaignSyncId\":\"" + campaignSyncId + "\","
                + "\"signals\":{\"Vehicle.Speed\":44.3},\"speed\":44.3}";
    }

    private static final String UDS_RECORD = "{\"record_kind\":\"uds_dtc\",\"source\":\"fleetwise\","
            + "\"vehicleId\":\"MRDAZ01S0PC00G16K\",\"dtc_code\":\"C1234\",\"campaignSyncId\":\"uds-dtc-polling\"}";

    private static final String MQTT_DIRECT =
            "{\"vehicleId\":\"MRDAZ01S0PC00G16K\",\"messageType\":\"TELEMETRY\",\"speed\":40.0}";

    /** A filter whose counter and log lines the test can read. */
    private static final class Rig {
        final TelemetryTableFilter filter = new TelemetryTableFilter();
        final SimpleCounter counter = new SimpleCounter();
        final List<String> lines = new ArrayList<>();

        Rig() {
            filter.unknownCampaignFrames = counter;
            filter.report = new UnknownCampaignReport(lines::add);
        }
    }

    // ---- classify ------------------------------------------------------------------------

    /**
     * Every campaign name in cms-staging-campaigns (read-only scan 2026-11-08, 72 rows, 24 names
     * in five families) gets the outcome it had before, and none reads as unknown, so the new
     * alarm stays quiet on today's campaigns.
     */
    @Test
    public void everyStagingCampaignName_keepsItsOutcome_andNoneIsUnknown() {
        Map<String, Outcome> expected = new LinkedHashMap<>();
        expected.put("cms-fleet-gps-10s", Outcome.KEEP);
        expected.put("cms-fleet-telemetry-30s", Outcome.KEEP);
        expected.put("cms-fleet-telemetry-60s", Outcome.KEEP);
        expected.put("cms-live-vehicle-signals", Outcome.KEEP);
        for (String s : new String[] {"aeb-activation", "esc-activation", "harsh-accel", "harsh-braking",
                "harsh-cornering", "lane-departure", "speeding"}) {
            expected.put("cms-safety-" + s, Outcome.DROP_ROUTED_CAMPAIGN);
        }
        expected.put("uds-dtc-polling", Outcome.DROP_ROUTED_CAMPAIGN);
        expected.put("uds-dtc-MRDN00000000-4306b2d2", Outcome.DROP_ROUTED_CAMPAIGN);
        for (Map.Entry<String, Outcome> e : expected.entrySet()) {
            TelemetryDataProcessor.Verdict v = TelemetryDataProcessor.classify(fleetwise(e.getKey()));
            assertEquals(e.getKey(), e.getValue(), v.outcome);
            assertEquals(e.getKey(), e.getKey(), v.campaignSyncId);
        }
    }

    @Test
    public void unknownNames_areUnknown() {
        for (String c : new String[] {"customer-campaign-1", "copy-of-cms-live-vehicle-signals", "",
                "cms-safety", "uds-dtc", "CMS-FLEET-GPS-10S"}) {
            TelemetryDataProcessor.Verdict v = TelemetryDataProcessor.classify(fleetwise(c));
            assertEquals("'" + c + "'", Outcome.DROP_UNKNOWN_CAMPAIGN, v.outcome);
            assertEquals(c, v.campaignSyncId);
        }
    }

    @Test
    public void nonStringCampaignSyncId_isUnknown_withNoName() {
        for (String rec : new String[] {
                "{\"vehicleId\":\"X\",\"campaignSyncId\":null,\"timestamp\":1}",
                "{\"vehicleId\":\"X\",\"campaignSyncId\":7,\"timestamp\":1}"}) {
            TelemetryDataProcessor.Verdict v = TelemetryDataProcessor.classify(rec);
            assertEquals(rec, Outcome.DROP_UNKNOWN_CAMPAIGN, v.outcome);
            assertNull(rec, v.campaignSyncId);
        }
    }

    @Test
    public void recordsWithoutACampaign_udsRecords_andNull_haveTheirOwnOutcomes() {
        assertEquals(Outcome.KEEP, TelemetryDataProcessor.classify(MQTT_DIRECT).outcome);
        assertEquals(Outcome.DROP_UDS_RECORD, TelemetryDataProcessor.classify(UDS_RECORD).outcome);
        assertEquals(Outcome.DROP_NULL_RECORD, TelemetryDataProcessor.classify(null).outcome);
    }

    @Test
    public void routedPrefixListIsExactlySafetyUdsAndCritical() {
        assertEquals(List.of("cms-safety-", "uds-dtc-", "cms-critical-"),
                TelemetryDataProcessor.ROUTED_CAMPAIGN_PREFIXES);
    }

    @Test
    public void noKeptPrefixAndRoutedPrefixOverlap() {
        for (String k : TelemetryDataProcessor.TELEMETRY_TABLE_CAMPAIGN_PREFIXES) {
            for (String r : TelemetryDataProcessor.ROUTED_CAMPAIGN_PREFIXES) {
                assertFalse(k + " / " + r, k.startsWith(r) || r.startsWith(k));
            }
        }
    }

    // ---- the filter: what it keeps, counts and logs ----------------------------------------

    @Test
    public void unknownFrame_isDropped_counted_andLoggedOnce_thenAtPowersOfTwo() {
        Rig rig = new Rig();
        for (int i = 0; i < 9; i++) {
            assertFalse(rig.filter.filter(fleetwise("customer-campaign-1")));
        }
        assertEquals(9, rig.counter.getCount());
        assertEquals(4, rig.lines.size());   // frames 1, 2, 4 and 8
        String first = rig.lines.get(0);
        assertTrue(first, first.startsWith("Unknown campaign 'customer-campaign-1' dropped from the telemetry table (first frame; vehicle MRDAZ01S0PC00G16K)."));
        assertTrue(first, first.contains("TELEMETRY_TABLE_CAMPAIGN_PREFIXES"));
        assertTrue(first, first.contains("campaign_names.py"));
        assertTrue(first, first.contains("UnknownCampaignFramesDropped"));
        assertEquals(List.of(
                "Unknown campaign 'customer-campaign-1' has had 2 frames dropped from the telemetry table",
                "Unknown campaign 'customer-campaign-1' has had 4 frames dropped from the telemetry table",
                "Unknown campaign 'customer-campaign-1' has had 8 frames dropped from the telemetry table"),
                rig.lines.subList(1, 4));
        assertEquals(9, rig.filter.report.count("customer-campaign-1"));
    }

    @Test
    public void eachUnknownName_getsItsOwnFirstLine() {
        Rig rig = new Rig();
        rig.filter.filter(fleetwise("a-campaign"));
        rig.filter.filter(fleetwise("b-campaign"));
        rig.filter.filter(fleetwise("a-campaign"));
        assertEquals(3, rig.counter.getCount());
        assertEquals(3, rig.lines.size());
        assertTrue(rig.lines.get(0), rig.lines.get(0).startsWith("Unknown campaign 'a-campaign' dropped"));
        assertTrue(rig.lines.get(1), rig.lines.get(1).startsWith("Unknown campaign 'b-campaign' dropped"));
        assertEquals("Unknown campaign 'a-campaign' has had 2 frames dropped from the telemetry table",
                rig.lines.get(2));
    }

    @Test
    public void routedFrames_areDropped_withoutCountOrLine() {
        Rig rig = new Rig();
        assertFalse(rig.filter.filter(fleetwise("cms-safety-speeding")));
        assertFalse(rig.filter.filter(fleetwise("uds-dtc-polling")));
        assertFalse(rig.filter.filter(UDS_RECORD));
        assertFalse(rig.filter.filter(null));
        assertEquals(0, rig.counter.getCount());
        assertEquals(List.of(), rig.lines);
    }

    @Test
    public void keptFrames_areKept_withoutCountOrLine() {
        Rig rig = new Rig();
        assertTrue(rig.filter.filter(fleetwise("cms-live-vehicle-signals")));
        assertTrue(rig.filter.filter(fleetwise("cms-fleet-gps-10s")));
        assertTrue(rig.filter.filter(fleetwise("cms-fleet-telemetry-30s")));
        assertTrue(rig.filter.filter(MQTT_DIRECT));
        assertEquals(0, rig.counter.getCount());
        assertEquals(List.of(), rig.lines);
    }

    @Test
    public void nonStringCampaignSyncId_isCountedAndLoggedAsNotAString() {
        Rig rig = new Rig();
        assertFalse(rig.filter.filter("{\"vehicleId\":\"X\",\"campaignSyncId\":7,\"timestamp\":1}"));
        assertEquals(1, rig.counter.getCount());
        assertTrue(rig.lines.get(0), rig.lines.get(0).startsWith("Unknown campaign '(not a string)' dropped"));
    }

    @Test
    public void filterWithoutAnInjectedReport_createsOneOnTheDefaultSink_andStillCounts() {
        java.util.function.Consumer<String> saved = TelemetryDataProcessor.warnSink;
        List<String> lines = new ArrayList<>();
        TelemetryDataProcessor.warnSink = lines::add;   // never the real CloudWatch writer in a test
        try {
            TelemetryTableFilter f = new TelemetryTableFilter();
            SimpleCounter c = new SimpleCounter();
            f.unknownCampaignFrames = c;
            assertFalse(f.filter(fleetwise("customer-campaign-1")));
            assertEquals(1, c.getCount());
            assertEquals(1, f.report.count("customer-campaign-1"));
            assertEquals(1, lines.size());
            assertTrue(lines.get(0), lines.get(0).startsWith("Unknown campaign 'customer-campaign-1' dropped"));
        } finally {
            TelemetryDataProcessor.warnSink = saved;
        }
    }

    /** The production sink is the method that writes both log groups, not a no-op. */
    @Test
    public void defaultSinkIsTheWarnMethod() throws Exception {
        String src = new String(java.nio.file.Files.readAllBytes(java.nio.file.Paths.get(
                "src/main/java/com/cms/telemetry/TelemetryDataProcessor.java")), java.nio.charset.StandardCharsets.UTF_8);
        assertTrue(src.contains("static java.util.function.Consumer<String> warnSink = TelemetryDataProcessor::warn;"));
        int warn = src.indexOf("private static void warn(String message) {");
        assertTrue(warn > 0);
        String body = src.substring(warn, src.indexOf("}", warn));
        assertTrue(body, body.contains("LOG.warn(message);"));
        assertTrue(body, body.contains("CW.warn(\"%s\", message);"));
        assertTrue(body, body.contains("CW.flush();"));
    }

    // ---- bounded state and safe log text ---------------------------------------------------

    @Test
    public void namesBeyondTheCap_areCountedTogether_withOneLine() {
        List<String> lines = new ArrayList<>();
        UnknownCampaignReport r = new UnknownCampaignReport(lines::add);
        for (int i = 0; i < UnknownCampaignReport.MAX_NAMES + 50; i++) r.dropped("name-" + i, "V");
        assertEquals(UnknownCampaignReport.MAX_NAMES + 1, r.names());
        assertEquals(50, r.count(UnknownCampaignReport.OTHER_NAMES));
        long otherLines = lines.stream().filter(l -> l.contains("more than 100 names")).count();
        assertEquals(1, otherLines);
        // 100 first lines, 1 overflow line, and power-of-two lines for (other names) at 2..32
        assertEquals(UnknownCampaignReport.MAX_NAMES + 1 + 5, lines.size());
        // A tracked name keeps its own count after the cap is reached.
        r.dropped("name-0", "V");
        assertEquals(2, r.count("name-0"));
    }

    @Test
    public void loggedNamesAndVehicleIds_areCutAndStrippedOfControlCharacters() {
        List<String> lines = new ArrayList<>();
        UnknownCampaignReport r = new UnknownCampaignReport(lines::add);
        String longName = "x".repeat(500);
        r.dropped("evil\nWARN forged line\u001b[31m", "VIN\r\nX");
        r.dropped(longName, "V".repeat(80));
        assertTrue(lines.get(0), lines.get(0).startsWith("Unknown campaign 'evil?WARN forged line?[31m' dropped"));
        assertTrue(lines.get(0), lines.get(0).contains("vehicle VIN??X)"));
        assertTrue(lines.get(1), lines.get(1).startsWith("Unknown campaign '" + "x".repeat(120) + "...' dropped"));
        assertTrue(lines.get(1), lines.get(1).contains("vehicle " + "V".repeat(40) + "...)"));
        for (String l : lines) {
            assertFalse(l, l.chars().anyMatch(ch -> ch < 0x20 || ch >= 0x7f));
        }
    }

    @Test
    public void percentSignsInANameAreLoggedAsText() {
        List<String> lines = new ArrayList<>();
        new UnknownCampaignReport(lines::add).dropped("100%-%s-%n", "V");
        assertTrue(lines.get(0), lines.get(0).startsWith("Unknown campaign '100%-%s-%n' dropped"));
    }

    // ---- the counter is registered where Managed Flink exports it --------------------------

    /** Records addGroup/counter calls; any other MetricGroup call is unexpected. */
    private static MetricGroup recordingGroup(List<String> calls, SimpleCounter made) {
        return (MetricGroup) Proxy.newProxyInstance(
                MetricGroup.class.getClassLoader(),
                new Class<?>[] {OperatorMetricGroup.class},
                (proxy, method, args) -> {
                    switch (method.getName()) {
                        case "addGroup":
                            calls.add("addGroup:" + args[0]);
                            return proxy;
                        case "counter":
                            calls.add("counter:" + args[0]);
                            return made;
                        default:
                            throw new AssertionError("unexpected MetricGroup call " + method.getName());
                    }
                });
    }

    @Test
    public void counterIsRegisteredUnderKinesisanalytics() {
        List<String> calls = new ArrayList<>();
        SimpleCounter made = new SimpleCounter();
        Counter c = TelemetryDataProcessor.registerUnknownCampaignCounter(recordingGroup(calls, made));
        assertSame(made, c);
        assertEquals(List.of("addGroup:kinesisanalytics", "counter:UnknownCampaignFramesDropped"), calls);
    }

    @Test
    public void openRegistersTheCounterFromTheRuntimeContext() throws Exception {
        List<String> calls = new ArrayList<>();
        SimpleCounter made = new SimpleCounter();
        MetricGroup group = recordingGroup(calls, made);
        RuntimeContext ctx = (RuntimeContext) Proxy.newProxyInstance(
                RuntimeContext.class.getClassLoader(),
                new Class<?>[] {RuntimeContext.class},
                (proxy, method, args) -> {
                    if (method.getName().equals("getMetricGroup")) return group;
                    throw new AssertionError("unexpected RuntimeContext call " + method.getName());
                });
        TelemetryTableFilter f = new TelemetryTableFilter();
        f.setRuntimeContext(ctx);
        f.open(new Configuration());
        assertSame(made, f.unknownCampaignFrames);
        assertEquals(List.of("addGroup:kinesisanalytics", "counter:UnknownCampaignFramesDropped"), calls);
        f.report = new UnknownCampaignReport(new ArrayList<String>()::add);
        f.filter(fleetwise("customer-campaign-1"));
        assertEquals(1, made.getCount());
    }
}
