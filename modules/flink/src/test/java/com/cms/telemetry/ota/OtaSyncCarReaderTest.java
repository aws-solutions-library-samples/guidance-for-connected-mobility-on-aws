// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static com.cms.telemetry.ota.SavepointScenarios.CID;
import static com.cms.telemetry.ota.SavepointScenarios.NOW;
import static com.cms.telemetry.ota.SavepointScenarios.V1;
import static com.cms.telemetry.ota.SavepointScenarios.WAVE1;
import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertNull;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import java.util.stream.Stream;

import org.apache.flink.api.common.typeinfo.Types;
import org.apache.flink.streaming.api.operators.co.CoBroadcastWithKeyedOperator;
import org.apache.flink.streaming.runtime.streamrecord.StreamRecord;
import org.apache.flink.streaming.util.KeyedTwoInputStreamOperatorTestHarness;
import org.junit.Assume;
import org.junit.Test;

import com.cms.telemetry.ota.OtaSyncRecords.Broadcast;
import com.cms.telemetry.ota.OtaSyncRecords.Candidate;
import com.cms.telemetry.ota.OtaSyncRecords.CarEvent;

import software.amazon.awssdk.regions.Region;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;
import software.amazon.awssdk.services.dynamodb.model.DynamoDbException;

/**
 * Issue 2026-12-14-ota-sync-timezone-reserved-word (prompt 287): the sync app's registry read projected the bare
 * reserved word {@code timeZone}, so every GetItem failed and every install-window campaign refused every car.
 * Unit tests injected a {@code CarReader}, so the real request never met a check that refuses it.
 */
public class OtaSyncCarReaderTest {

    private static final String VEHICLES = "cms-staging-storage-vehicles";
    private static final String STATUS = "cms-staging-storage-ota-vehicle-status";

    // ------------------------------------------------------------- the fake itself

    @Test
    public void theFakeRefusesTheBareTimeZoneProjectionLikeTheService() {
        try {
            ReservedWordDdb.check("ProjectionExpression", "timeZone", Collections.emptyMap());
            fail("timeZone is reserved (TIMEZONE)");
        } catch (DynamoDbException e) {
            assertEquals("ValidationException", e.awsErrorDetails().errorCode());
            assertTrue(e.getMessage(), e.getMessage().contains("reserved keyword: timeZone"));
        }
        try {
            ReservedWordDdb.check("ProjectionExpression", "#tz", Collections.emptyMap());
            fail("an undefined placeholder is refused");
        } catch (DynamoDbException e) {
            assertTrue(e.getMessage(), e.getMessage().contains("#tz"));
        }
        ReservedWordDdb.check("KeyConditionExpression", "vin = :v AND begins_with(sk, :p)", Collections.emptyMap());
        ReservedWordDdb.check("ProjectionExpression", "#tz", Collections.singletonMap("#tz", "timeZone"));
    }

    // --------------------------------------------------- the real DynamoCarReader

    @Test
    public void dynamoCarReaderReadsTheTimeZoneThroughAnAttributeName() {
        ReservedWordDdb ddb = new ReservedWordDdb();
        ddb.item = Collections.singletonMap("timeZone", AttributeValue.builder().s("Europe/Berlin").build());
        OtaSyncVinFunction.DynamoCarReader reader = new OtaSyncVinFunction.DynamoCarReader(ddb, VEHICLES, STATUS);

        assertEquals("Europe/Berlin", reader.timeZone(V1));
        assertEquals(1, ddb.gets.size());
        assertEquals(VEHICLES, ddb.gets.get(0).tableName());
        assertEquals("timeZone", ddb.gets.get(0).expressionAttributeNames()
                .get(ddb.gets.get(0).projectionExpression().trim()));
    }

    @Test
    public void dynamoCarReaderReadsTerminalCampaigns() {
        ReservedWordDdb ddb = new ReservedWordDdb();
        Map<String, AttributeValue> installed = new HashMap<>();
        installed.put("campaignId", AttributeValue.builder().s(CID).build());
        installed.put("state", AttributeValue.builder().s("INSTALLED").build());
        Map<String, AttributeValue> downloading = new HashMap<>();
        downloading.put("campaignId", AttributeValue.builder().s("other").build());
        downloading.put("state", AttributeValue.builder().s("DOWNLOADING").build());
        ddb.items = Arrays.asList(installed, downloading);
        OtaSyncVinFunction.DynamoCarReader reader = new OtaSyncVinFunction.DynamoCarReader(ddb, VEHICLES, STATUS);

        assertEquals(Collections.singleton(CID), reader.terminalCampaigns(V1));
    }

    @Test
    public void emptyTableNamesReadNothing() {
        ReservedWordDdb ddb = new ReservedWordDdb();
        OtaSyncVinFunction.DynamoCarReader reader = new OtaSyncVinFunction.DynamoCarReader(ddb, "", "");
        assertNull(reader.timeZone(V1));
        assertTrue(reader.terminalCampaigns(V1).isEmpty());
        assertTrue(ddb.gets.isEmpty() && ddb.queries.isEmpty());
    }

    // ------------------------------- a failed time-zone read still refreshes terminals

    /** The time-zone read always fails; the car is terminal in {@link SavepointScenarios#CID}. */
    static final class TimeZoneFails implements OtaSyncVinFunction.CarReader {
        private static final long serialVersionUID = 1L;

        @Override
        public String timeZone(String vin) {
            throw new IllegalStateException("ValidationException (test)");
        }

        @Override
        public Set<String> terminalCampaigns(String vin) {
            return Collections.singleton(CID);
        }
    }

    @Test
    public void aFailedTimeZoneReadStillRefreshesTerminalCampaigns() throws Exception {
        try (KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> h =
                SavepointScenarios.configure(new KeyedTwoInputStreamOperatorTestHarness<>(
                        new CoBroadcastWithKeyedOperator<>(new OtaSyncVinFunction("lks-vehicle-state", "us-west-2",
                                300_000L, 600_000L, "", "", new TimeZoneFails(),
                                new OtaSyncHaltRobustnessTest.FreshSignals()),
                                Arrays.asList(OtaSyncVinFunction.CAMPAIGNS, OtaSyncVinFunction.CONTROL)),
                        new OtaSyncProcessor.CarKey(), null, Types.STRING, OtaTypes.KEYED_MAX_PARALLELISM, 1,
                        0))) {
            h.open();
            h.setProcessingTime(NOW);
            h.processElement2(new StreamRecord<>(Broadcast.of(SavepointScenarios.row())));
            h.processElement2(new StreamRecord<>(Broadcast.of(SavepointScenarios.opened(1, WAVE1))));
            h.processElement1(new StreamRecord<>(CarEvent.inventory(V1,
                    Collections.singletonMap("zcu-front", "1.0.0"))));
            h.setProcessingTime(NOW + 3_000L);
            h.processElement1(new StreamRecord<>(CarEvent.checkin(V1, NOW + 2_000L)));
            List<Candidate> out = new ArrayList<>();
            for (Object o : h.getOutput()) {
                if (o instanceof StreamRecord) {
                    out.add((Candidate) ((StreamRecord<?>) o).getValue());
                }
            }
            assertTrue("the car is terminal in " + CID + ", so no candidate even though the time-zone read failed: "
                    + out, out.isEmpty());
        }
    }

    // ------------------- a failed read retries on the next checkin and is counted

    /** Fails the time-zone read on the first call only; counts every call (static: the harness may copy). */
    static final class TimeZoneFailsOnce implements OtaSyncVinFunction.CarReader {
        private static final long serialVersionUID = 1L;
        static final java.util.concurrent.atomic.AtomicInteger TZ_CALLS = new java.util.concurrent.atomic.AtomicInteger();

        @Override
        public String timeZone(String vin) {
            if (TZ_CALLS.incrementAndGet() == 1) {
                throw new IllegalStateException("ValidationException (test)");
            }
            return "Europe/Berlin";
        }

        @Override
        public Set<String> terminalCampaigns(String vin) {
            return Collections.emptySet();
        }
    }

    /** Records every counter increment next to the Flink metrics (static: the harness may copy the function). */
    static final OtaWaveAdmissionTest.CountingMetrics COUNTED = new OtaWaveAdmissionTest.CountingMetrics();

    static final class CountedVinFunction extends OtaSyncVinFunction {
        private static final long serialVersionUID = 1L;

        CountedVinFunction(CarReader reader) {
            super("lks-vehicle-state", "us-west-2", 300_000L, 600_000L, "", "", reader,
                    new OtaSyncHaltRobustnessTest.FreshSignals());
        }

        @Override
        OtaMetrics metrics(OtaMetrics flink) {
            return new OtaMetrics() {
                private static final long serialVersionUID = 1L;

                @Override
                public void inc(String name) {
                    COUNTED.inc(name);
                    flink.inc(name);
                }

                @Override
                public void record(String name, long value) {
                    COUNTED.record(name, value);
                    flink.record(name, value);
                }
            };
        }
    }

    @Test
    public void aFailedReadIsRetriedOnTheNextCheckinInsideTheCacheWindowAndCounted() throws Exception {
        TimeZoneFailsOnce.TZ_CALLS.set(0);
        COUNTED.counts.clear();
        try (KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> h =
                SavepointScenarios.configure(new KeyedTwoInputStreamOperatorTestHarness<>(
                        new CoBroadcastWithKeyedOperator<>(new CountedVinFunction(new TimeZoneFailsOnce()),
                                Arrays.asList(OtaSyncVinFunction.CAMPAIGNS, OtaSyncVinFunction.CONTROL)),
                        new OtaSyncProcessor.CarKey(), null, Types.STRING, OtaTypes.KEYED_MAX_PARALLELISM, 1,
                        0))) {
            h.open();
            h.setProcessingTime(NOW);
            h.processElement2(new StreamRecord<>(Broadcast.of(SavepointScenarios.row())));
            h.processElement1(new StreamRecord<>(CarEvent.inventory(V1,
                    Collections.singletonMap("zcu-front", "1.0.0"))));
            h.setProcessingTime(NOW + 3_000L);
            h.processElement1(new StreamRecord<>(CarEvent.checkin(V1, NOW + 2_000L)));
            assertEquals(1, TimeZoneFailsOnce.TZ_CALLS.get());
            assertEquals(Integer.valueOf(1), COUNTED.counts.get(OtaSyncMetrics.CAR_READ_FAILED));

            // 10 s later, well inside the 300 s cache window: a failed read was not cached, so it reads again.
            h.setProcessingTime(NOW + 13_000L);
            h.processElement1(new StreamRecord<>(CarEvent.checkin(V1, NOW + 12_000L)));
            assertEquals("a failed read must not start the cache window", 2, TimeZoneFailsOnce.TZ_CALLS.get());
            assertEquals("the successful read is not counted", Integer.valueOf(1),
                    COUNTED.counts.get(OtaSyncMetrics.CAR_READ_FAILED));

            // Now cached: a third checkin inside the window does not read.
            h.setProcessingTime(NOW + 23_000L);
            h.processElement1(new StreamRecord<>(CarEvent.checkin(V1, NOW + 22_000L)));
            assertEquals("a successful read is cached", 2, TimeZoneFailsOnce.TZ_CALLS.get());
        }
    }

    /** The terminal-campaigns read fails on the first call only; counts every call. */
    static final class TerminalFailsOnce implements OtaSyncVinFunction.CarReader {
        private static final long serialVersionUID = 1L;
        static final java.util.concurrent.atomic.AtomicInteger CALLS = new java.util.concurrent.atomic.AtomicInteger();

        @Override
        public String timeZone(String vin) {
            return "Europe/Berlin";
        }

        @Override
        public Set<String> terminalCampaigns(String vin) {
            if (CALLS.incrementAndGet() == 1) {
                throw new IllegalStateException("ThrottlingException (test)");
            }
            return Collections.emptySet();
        }
    }

    @Test
    public void aFailedTerminalReadIsAlsoRetriedOnTheNextCheckin() throws Exception {
        TerminalFailsOnce.CALLS.set(0);
        COUNTED.counts.clear();
        try (KeyedTwoInputStreamOperatorTestHarness<String, CarEvent, Broadcast, Candidate> h =
                SavepointScenarios.configure(new KeyedTwoInputStreamOperatorTestHarness<>(
                        new CoBroadcastWithKeyedOperator<>(new CountedVinFunction(new TerminalFailsOnce()),
                                Arrays.asList(OtaSyncVinFunction.CAMPAIGNS, OtaSyncVinFunction.CONTROL)),
                        new OtaSyncProcessor.CarKey(), null, Types.STRING, OtaTypes.KEYED_MAX_PARALLELISM, 1,
                        0))) {
            h.open();
            h.processElement2(new StreamRecord<>(Broadcast.of(SavepointScenarios.row())));
            h.setProcessingTime(NOW + 3_000L);
            h.processElement1(new StreamRecord<>(CarEvent.checkin(V1, NOW + 2_000L)));
            h.setProcessingTime(NOW + 13_000L);
            h.processElement1(new StreamRecord<>(CarEvent.checkin(V1, NOW + 12_000L)));
            assertEquals("a failed terminal read must not start the cache window", 2, TerminalFailsOnce.CALLS.get());
            assertEquals(Integer.valueOf(1), COUNTED.counts.get(OtaSyncMetrics.CAR_READ_FAILED));
        }
    }

    // ------------------------------------------ every literal expression in the OTA apps

    private static final Pattern EXPRESSION_CALL = Pattern.compile(
            "\\.(projection|keyCondition|filter|condition|update)Expression\\(\\s*(\"(?:[^\"\\\\]|\\\\.)*\"|[A-Z_]+)\\s*\\)");
    private static final Pattern CONSTANT = Pattern.compile(
            "static\\s+final\\s+String\\s+([A-Z_]+)\\s*=\\s*\"((?:[^\"\\\\]|\\\\.)*)\"\\s*;");

    /**
     * Grep, as a test: every string literal or same-file constant passed to an expression builder in the OTA
     * sources uses no bare reserved word. Expressions built at run time (OtaStatusRecords' SET list) use only
     * {@code #names}; their tests run the built request.
     */
    @Test
    public void noOtaExpressionLiteralUsesABareReservedWord() throws IOException {
        Path dir = Paths.get("src/main/java/com/cms/telemetry/ota");
        int checked = 0;
        List<String> bad = new ArrayList<>();
        try (Stream<Path> files = Files.walk(dir)) {
            for (Path f : (Iterable<Path>) files.filter(p -> p.toString().endsWith(".java"))::iterator) {
                String src = new String(Files.readAllBytes(f), StandardCharsets.UTF_8);
                Map<String, String> constants = new HashMap<>();
                Matcher c = CONSTANT.matcher(src);
                while (c.find()) {
                    constants.put(c.group(1), c.group(2));
                }
                Matcher m = EXPRESSION_CALL.matcher(src);
                while (m.find()) {
                    String arg = m.group(2);
                    String expr = arg.startsWith("\"") ? arg.substring(1, arg.length() - 1) : constants.get(arg);
                    if (expr == null) {
                        continue;   // a constant from another class or a built string
                    }
                    checked++;
                    String bare = expr.replaceAll("#\\w+", "#x");
                    try {
                        // Placeholders are checked by the request tests; here only bare reserved words.
                        ReservedWordDdb.check(m.group(1), bare, Collections.singletonMap("#x", "x"));
                    } catch (DynamoDbException e) {
                        bad.add(f.getFileName() + ": " + m.group(1) + "Expression(" + arg + "): " + e.getMessage());
                    }
                }
            }
        }
        assertTrue("found no expressions: is the path right? " + dir.toAbsolutePath(), checked >= 10);
        assertTrue(String.join("\n", bad), bad.isEmpty());
    }

    // -------------------------------------------------- live (LIVE_TESTS=1, read-only)

    /**
     * The real DynamoCarReader against the real staging registry: one GetItem, read-only. Run with
     * {@code LIVE_TESTS=1 OTA_LIVE_VIN=<vin> mvn -Dtest=OtaSyncCarReaderTest test} and staging credentials.
     */
    @Test
    public void live_dynamoCarReaderAgainstTheStagingRegistry() {
        Assume.assumeTrue("LIVE_TESTS=1 to run", "1".equals(System.getenv("LIVE_TESTS")));
        String vin = System.getenv("OTA_LIVE_VIN");
        Assume.assumeTrue("OTA_LIVE_VIN to run", vin != null && !vin.isEmpty());
        String region = System.getenv().getOrDefault("OTA_LIVE_REGION", "us-west-2");
        try (DynamoDbClient ddb = DynamoDbClient.builder().region(Region.of(region)).build()) {
            OtaSyncVinFunction.DynamoCarReader reader = new OtaSyncVinFunction.DynamoCarReader(ddb,
                    System.getenv().getOrDefault("OTA_LIVE_VEHICLES_TABLE", VEHICLES),
                    System.getenv().getOrDefault("OTA_LIVE_STATUS_TABLE", STATUS));
            String tz = reader.timeZone(vin);   // threw ValidationException before the fix
            Set<String> terminal = reader.terminalCampaigns(vin);
            System.out.println("LIVE OtaSyncCarReader vin=" + vin + " timeZone=" + tz + " terminal=" + terminal);
        }
    }
}
