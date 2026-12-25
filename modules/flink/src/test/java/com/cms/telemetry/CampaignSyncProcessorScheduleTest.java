package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.CollectionSchemesOuterClass.*;
import com.amazonaws.iot.autobahn.schemas.DecoderManifestOuterClass.*;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.AttributeValue;

import java.lang.reflect.Field;
import java.util.*;

import static org.junit.Assert.*;

/**
 * Campaign start and expiry times reach the car (spec 2026-12-23-campaign-schedule D3).
 *
 * <p>Mutants this class catches:
 * <ul>
 *   <li>{@code setExpiryTimeMsEpoch(Long.MAX_VALUE)} again in buildSchemeForPlan:
 *       {@link #scheduledRow_sendsStartAndExpiryInMs} and {@link #expiryOnly_sendsExpiry} fail.</li>
 *   <li>{@code setStartTimeMsEpoch(0)} again: {@link #scheduledRow_sendsStartAndExpiryInMs} fails.</li>
 *   <li>Seconds sent unconverted (no {@code * 1000}): both of the above fail.</li>
 *   <li>Validator's scheduleMs check removed: the INVALID tests fail (the row would be built with a bad pair or
 *       throw at build and report {@code INVALID: build_failed}, not SCHEDULE_INVALID).</li>
 *   <li>A default other than 0 / Long.MAX_VALUE: {@link #unscheduledRow_keepsDefaultsAndSyncId} fails.</li>
 * </ul>
 */
public class CampaignSyncProcessorScheduleTest {

    private static final String VIN = "1HGBH41JXMN109186";
    private static final String SYNC_ID = "meridian-azimuth-v1@d709385d19c5";
    private static final long START_S = 1_900_000_000L;
    private static final long EXPIRY_S = 1_900_003_600L;

    private static CampaignSyncProcessor.ManifestInfo manifest() {
        DecoderManifest.Builder dm = DecoderManifest.newBuilder().setSyncId(SYNC_ID);
        Set<Integer> ids = new HashSet<>(Arrays.asList(1, 2, 3));
        for (int id : ids) dm.addCanSignals(CANSignal.newBuilder().setSignalId(id).build());
        return new CampaignSyncProcessor.ManifestInfo(dm.build().toByteArray(), SYNC_ID,
                SyncIds.baseName(SYNC_ID), Collections.unmodifiableSet(ids));
    }

    private static Map<String, AttributeValue> row(String id, String name) {
        Map<String, AttributeValue> row = new HashMap<>();
        row.put("campaignId", AttributeValue.fromS(id));
        row.put("campaignName", AttributeValue.fromS(name));
        row.put("status", AttributeValue.fromS("RUNNING"));
        row.put("targetArn", AttributeValue.fromS("vehicle:" + VIN));
        row.put("collectionScheme", AttributeValue.fromM(Map.of(
                "type", AttributeValue.fromS("TIME_BASED"),
                "periodMs", AttributeValue.fromN("30000"))));
        row.put("signalsToCollect", AttributeValue.fromL(List.of(
                AttributeValue.fromN("1"), AttributeValue.fromN("2"))));
        return row;
    }

    private static CampaignSyncProcessor.CarSyncPlan plan(List<Map<String, AttributeValue>> rows) throws Exception {
        CampaignSyncProcessor.CampaignSyncSink sink =
                new CampaignSyncProcessor.CampaignSyncSink("test-campaigns", "test-bucket", "us-east-2", "", "");
        set(sink, "ddb", new NoopDdb());
        set(sink, "manifestDelivered", new HashSet<String>());
        set(sink, "vinToVehicleId", new HashMap<String, String>());
        set(sink, "lastCheckin", new HashMap<String, Long>());
        set(sink, "syncedVehicles", new HashSet<String>());
        set(sink, "allCampaignsCache", new ArrayList<>());
        set(sink, "campaignsCacheTime", 0L);
        set(sink, "lastStaleCheck", System.currentTimeMillis());
        return sink.planForCar(VIN, rows, manifest());
    }

    private static void set(Object target, String field, Object value) throws Exception {
        Field f = CampaignSyncProcessor.CampaignSyncSink.class.getDeclaredField(field);
        f.setAccessible(true);
        f.set(target, value);
    }

    private static CampaignSyncProcessor.CarSyncPlan.RowOutcome only(Map<String, AttributeValue> r) throws Exception {
        CampaignSyncProcessor.CarSyncPlan p = plan(Collections.singletonList(r));
        assertEquals(1, p.outcomes.size());
        return p.outcomes.get(0);
    }

    // ── sent values ──────────────────────────────────────────────────────────

    @Test
    public void unscheduledRow_keepsDefaultsAndSyncId() throws Exception {
        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = only(row("c-1", "cms-fleet-telemetry-s"));
        assertNull(out.notSentReason);
        assertEquals(0L, out.scheme.getStartTimeMsEpoch());
        assertEquals(Long.MAX_VALUE, out.scheme.getExpiryTimeMsEpoch());
        // Pinned before the schedule change: an unscheduled row's sync ID must not move (no re-sync of every car).
        assertEquals("cms-fleet-telemetry-s@8e58d152ebee", out.syncId);
    }

    @Test
    public void scheduledRow_sendsStartAndExpiryInMs() throws Exception {
        Map<String, AttributeValue> r = row("c-2", "cms-fleet-telemetry-s");
        r.put("startTime", AttributeValue.fromN(String.valueOf(START_S)));
        r.put("expiryTime", AttributeValue.fromN(String.valueOf(EXPIRY_S)));
        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = only(r);
        assertNull(out.notSentReason);
        assertEquals(START_S * 1000L, out.scheme.getStartTimeMsEpoch());
        assertEquals(EXPIRY_S * 1000L, out.scheme.getExpiryTimeMsEpoch());
        // And in the bytes the car parses.
        CollectionScheme sent = CollectionSchemes.parseFrom(planBytes(r)).getCollectionSchemes(0);
        assertEquals(EXPIRY_S * 1000L, sent.getExpiryTimeMsEpoch());
        // A schedule is part of the scheme, so its sync ID differs from the unscheduled one.
        assertNotEquals("cms-fleet-telemetry-s@8e58d152ebee", out.syncId);
    }

    private static byte[] planBytes(Map<String, AttributeValue> r) throws Exception {
        return plan(Collections.singletonList(r)).schemesBytes;
    }

    @Test
    public void expiryOnly_sendsExpiry() throws Exception {
        Map<String, AttributeValue> r = row("c-3", "cms-fleet-telemetry-s");
        r.put("expiryTime", AttributeValue.fromN(String.valueOf(EXPIRY_S)));
        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = only(r);
        assertEquals(0L, out.scheme.getStartTimeMsEpoch());
        assertEquals(EXPIRY_S * 1000L, out.scheme.getExpiryTimeMsEpoch());
    }

    @Test
    public void startOnly_keepsNoExpiry() throws Exception {
        Map<String, AttributeValue> r = row("c-4", "cms-fleet-telemetry-s");
        r.put("startTime", AttributeValue.fromN(String.valueOf(START_S)));
        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = only(r);
        assertEquals(START_S * 1000L, out.scheme.getStartTimeMsEpoch());
        assertEquals(Long.MAX_VALUE, out.scheme.getExpiryTimeMsEpoch());
    }

    @Test
    public void nullAttributes_meanDefaults() throws Exception {
        Map<String, AttributeValue> r = row("c-5", "cms-fleet-telemetry-s");
        r.put("startTime", AttributeValue.builder().nul(true).build());
        r.put("expiryTime", AttributeValue.builder().nul(true).build());
        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = only(r);
        assertEquals("cms-fleet-telemetry-s@8e58d152ebee", out.syncId);
    }

    @Test
    public void maxExpiry_isAccepted() throws Exception {
        Map<String, AttributeValue> r = row("c-6", "cms-fleet-telemetry-s");
        r.put("expiryTime", AttributeValue.fromN(String.valueOf(CampaignSchemeValidator.SCHEDULE_MAX_SECONDS)));
        assertEquals(CampaignSchemeValidator.SCHEDULE_MAX_SECONDS * 1000L, only(r).scheme.getExpiryTimeMsEpoch());
    }

    // ── refused rows ─────────────────────────────────────────────────────────

    private static void assertScheduleInvalid(Map<String, AttributeValue> r) throws Exception {
        CampaignSyncProcessor.CarSyncPlan.RowOutcome out = only(r);
        assertNull("a bad schedule must not be sent", out.scheme);
        assertNotNull(out.notSentReason);
        assertTrue(out.notSentReason, out.notSentReason.startsWith("INVALID: SCHEDULE_INVALID"));
    }

    @Test
    public void expiryNotAfterStart_isInvalid() throws Exception {
        for (long expiry : new long[] {START_S, START_S - 1}) {
            Map<String, AttributeValue> r = row("c-7", "cms-fleet-telemetry-s");
            r.put("startTime", AttributeValue.fromN(String.valueOf(START_S)));
            r.put("expiryTime", AttributeValue.fromN(String.valueOf(expiry)));
            assertScheduleInvalid(r);
        }
    }

    @Test
    public void badValues_areInvalid() throws Exception {
        List<AttributeValue> bad = List.of(
                AttributeValue.fromN("1.5"),
                AttributeValue.fromN("-1"),
                AttributeValue.fromN(String.valueOf(CampaignSchemeValidator.SCHEDULE_MAX_SECONDS + 1)),
                AttributeValue.fromS("2027-01-01T00:00:00Z"));
        for (AttributeValue v : bad) {
            Map<String, AttributeValue> r = row("c-8", "cms-fleet-telemetry-s");
            r.put("startTime", v);
            assertScheduleInvalid(r);
        }
    }

    @Test
    public void badScheduleOnOneRow_doesNotStopTheOthers() throws Exception {
        Map<String, AttributeValue> bad = row("c-9", "cms-fleet-telemetry-bad");
        bad.put("expiryTime", AttributeValue.fromN("0"));
        Map<String, AttributeValue> good = row("c-10", "cms-fleet-telemetry-good");
        good.put("expiryTime", AttributeValue.fromN(String.valueOf(EXPIRY_S)));
        CampaignSyncProcessor.CarSyncPlan p = plan(List.of(bad, good));
        assertTrue(p.outcomes.get(0).notSentReason.startsWith("INVALID: SCHEDULE_INVALID"));
        assertNull(p.outcomes.get(1).notSentReason);
        assertEquals(1, CollectionSchemes.parseFrom(p.schemesBytes).getCollectionSchemesCount());
    }

    @Test
    public void validator_reportsScheduleInvalidCode() {
        Map<String, AttributeValue> r = row("c-11", "cms-fleet-telemetry-s");
        r.put("startTime", AttributeValue.fromN("10"));
        r.put("expiryTime", AttributeValue.fromN("5"));
        CampaignSchemeValidator.ValidationResult vr = CampaignSchemeValidator.validate(
                r, new HashSet<>(Arrays.asList(1, 2, 3)));
        assertFalse(vr.isOk());
        assertTrue(vr.errorCodes.contains(CampaignSchemeValidator.SCHEDULE_INVALID));
    }

    @Test
    public void scheduleMaxSeconds_matchesPythonApi() throws Exception {
        // campaign_schedule.MAX_TIME in services/data_processing/lambda/campaign_schedule.py.
        java.nio.file.Path py = java.nio.file.Paths.get("..", "..", "services", "data_processing", "lambda",
                "campaign_schedule.py");
        String src = new String(java.nio.file.Files.readAllBytes(py), java.nio.charset.StandardCharsets.UTF_8);
        java.util.regex.Matcher mm = java.util.regex.Pattern.compile("DEFAULT_EXPIRY = ([0-9_]+)").matcher(src);
        assertTrue(mm.find());
        assertEquals(CampaignSchemeValidator.SCHEDULE_MAX_SECONDS, Long.parseLong(mm.group(1).replace("_", "")));
        assertTrue(src.contains("MAX_TIME = DEFAULT_EXPIRY"));
    }

    private static class NoopDdb implements DynamoDbClient {
        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }
}
