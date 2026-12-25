package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.CapturedSignal;
import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.PrimitiveTypeInComplexCapturedSignal;
import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.VehicleData;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.Before;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;
import software.amazon.awssdk.services.dynamodb.model.*;

import java.io.*;
import java.nio.charset.StandardCharsets;
import java.util.*;

import static org.junit.Assert.*;

/**
 * Golden-pairs parity test for F7.1b.
 *
 * <p>Runs 26 crafted inputs through {@link FWTelemetryProcessor#decodeFWTelemetry} with a
 * seeded fake DDB and asserts byte-identical output to the pre-T4.1 code at {@code b0b21f8b5}
 * (reviewer-confirmed in {@code review-g4-6-cycle1.md}).  The golden fixture was generated
 * by {@link FWTelemetryProcessorGoldenGeneratorTest} (disabled) and committed.
 *
 * <p>Cases covered:
 * <ol>
 *   <li>Snappy-compressed proto, versioned IDs, known VIN</li>
 *   <li>Uncompressed proto</li>
 *   <li>Double-wrapped (inner has VIN/ts)</li>
 *   <li>Double-wrapped (inner has no VIN/ts)</li>
 *   <li>String signal ({@code Vehicle.MultiRisingEdgeTrigger})</li>
 *   <li>DTC_INFO by name</li>
 *   <li>DTC_INFO by ID 901</li>
 *   <li>Unknown signal ID</li>
 *   <li>Empty data field (W1 — no records)</li>
 *   <li>Missing data field (W1 — no records)</li>
 *   <li>Invalid base64 (W1 — no records)</li>
 *   <li>Base64 of non-proto bytes (W1 — no records)</li>
 *   <li>Proto without decoder_sync_id (W1 — record emitted)</li>
 *   <li>Double-wrapped, inner data empty (W1 — record emitted)</li>
 *   <li>Campaign ID "@abc" (W1 — {code "campaignSyncId":""} present)</li>
 *   <li>Double value not set</li>
 *   <li>Complex-typed signal (signal_0)</li>
 *   <li>Repeated signal (buffer&gt;1)</li>
 *   <li>Not JSON (W1 — no records)</li>
 *   <li>ts missing</li>
 *   <li>vehicleId missing</li>
 *   <li>Null input (W1 — no records)</li>
 *   <li>data is a number (W1 — no records)</li>
 *   <li>Zero-byte proto (empty VehicleData — record emitted)</li>
 *   <li>Named CMS fields (Vehicle.Speed maps to "speed", Latitude maps to "lat")</li>
 *   <li><strong>W3 fix</strong> — Snappy upload whose 123-byte uncompressed proto has first
 *       compressed byte 0x7B='{'; was dropped before T4.1 and is now decoded. This is the
 *       <em>only case not taken from the pre-T4.1 code</em> (accepted exception to T5.1's
 *       no-output-change rule; see decisions.md "Groups 4-6, cycle 2" W3).</li>
 * </ol>
 *
 * <p>Mutation log:
 * <pre>
 * MUTANT-STRIP-BEFORE-CHECK:
 *   Change: strip campaignSyncId BEFORE the null check (pre-T4.1 bug)
 *   → case 15 ("@abc"): campaignSyncId key omitted instead of ""  → golden fails ✓
 *
 * MUTANT-FAILURE-REASON-IGNORED:
 *   Change: use upload.decoderSyncId.isEmpty() as failure sentinel (reverts W1 fix)
 *   → cases 13, 14, 24: records not emitted (treated as failure)  → golden fails ✓
 *
 * MUTANT-RESOLVER-RESULT-IGNORED:
 *   Change: signalNameResolver.resolve() always returns empty → signal_&lt;id&gt; everywhere
 *   → cases 1-8: Vehicle.Speed becomes signal_1, etc.             → golden fails ✓
 *
 * MUTANT-VIN-FAILURE-CACHED:
 *   (Covered by DdbVehicleIdResolverTest.failure_not_cached)      → not applicable here
 * </pre>
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored F7.1b Critical 2 / Critical 3 / Warning 1
 */
public class FWTelemetryProcessorGoldenTest {

    private static final String VEHICLES_TABLE = "cms-staging-storage-vehicles";
    private static final String DECODER_TABLE  = "cms-staging-decoder-manifest";
    private static final String REGION         = "us-west-2";
    private static final ObjectMapper MAPPER   = new ObjectMapper();
    private static final String GOLDEN_RESOURCE = "/fwe-decode-parity/golden-cases.jsonl";

    @Before
    public void setUp() {
        FWTelemetryProcessor.setDdbForTest(null);
    }

    @Test
    public void output_is_byte_identical_to_golden_for_all_27_cases() throws Exception {
        List<String> expectedLines = loadGolden();
        List<String> actualLines   = runAllCases();

        assertEquals("total record count must match golden", expectedLines.size(), actualLines.size());
        for (int i = 0; i < expectedLines.size(); i++) {
            assertEquals("record " + i + " must be byte-identical to golden",
                    expectedLines.get(i).trim(), actualLines.get(i).trim());
        }
    }

    /**
     * Per case, the RECORDS_DECODED and RECORDS_FAILED increments equal the pre-T4.1 code's
     * (reviewer harness at b0b21f8b5, review-g4-6-cycle1.md Warning 1). Case 25 is the last
     * case taken from the old code. Cases 26 and 27 are accepted exceptions to T5.1's
     * no-output-change rule.
     * Empty or missing data (09, 10) is a silent skip.
     * Mutation: count FAILURE_NO_DATA as a failure → cases 09 and 10 fail here.
     */
    @Test
    public void counters_match_pre_t41_per_case() throws Exception {
        // {decodedDelta, failedDelta} for cases 01..27.
        long[][] expected = {
            {1, 0}, {1, 0}, {1, 0}, {1, 0}, {1, 0}, {1, 0}, {1, 0}, {1, 0},  // 01-08
            {0, 0}, {0, 0}, {0, 1}, {0, 1},                                  // 09-12
            {1, 0}, {1, 0}, {1, 0}, {1, 0}, {1, 0}, {1, 0},                  // 13-18
            {0, 1}, {1, 0}, {1, 0}, {0, 1}, {0, 1}, {1, 0},                  // 19-24
            {1, 0},                                                          // 25
            {1, 0},                                                          // 26 W3 fix (not from pre-T4.1)
            {0, 1},                                                          // 27 X7: inner JSON, no data field (T7.0, not from pre-T4.1)
        };
        List<CaseInput> cases = buildCases();
        assertEquals(expected.length, cases.size());
        for (int i = 0; i < cases.size(); i++) {
            CaseInput c = cases.get(i);
            FWTelemetryProcessor.setDdbForTest(c.ddb);
            long[] before = FWTelemetryProcessor.recordCountersForTest();
            FWTelemetryProcessor.decodeFWTelemetry(c.input, VEHICLES_TABLE, DECODER_TABLE, REGION);
            long[] after = FWTelemetryProcessor.recordCountersForTest();
            assertEquals("case " + c.name + ": decoded delta", expected[i][0], after[0] - before[0]);
            assertEquals("case " + c.name + ": failed delta", expected[i][1], after[1] - before[1]);
        }
    }

    // ── Case runner ───────────────────────────────────────────────────────────

    /**
     * Runs all 27 cases and returns the concatenated output records.
     * Each case gets a fresh CountingFakeDdb injected via setDdbForTest.
     */
    static List<String> runAllCases() throws Exception {
        List<String> all = new ArrayList<>();
        for (CaseInput c : buildCases()) {
            FWTelemetryProcessor.setDdbForTest(c.ddb);
            List<String> recs = FWTelemetryProcessor.decodeFWTelemetry(
                    c.input, VEHICLES_TABLE, DECODER_TABLE, REGION);
            all.addAll(recs);
        }
        return all;
    }

    // ── Case definitions ──────────────────────────────────────────────────────

    static final class CaseInput {
        final String name;
        final String input;
        final DynamoDbClient ddb;
        CaseInput(String name, String input, DynamoDbClient ddb) {
            this.name = name; this.input = input; this.ddb = ddb;
        }
    }

    static List<CaseInput> buildCases() throws Exception {
        String dtc = "{\"DetectedDTCs\":[{\"DTCAndSnapshot\":{\"dtcCodes\":[{\"DTC\":\"C1234\",\"status\":9}]}}]}";
        byte[] base = vd("camp@abcdef123456", "dm@h1")
                .addCapturedSignals(dbl(1, -100, 42.5))
                .addCapturedSignals(dbl(9008, -50, 30.1))
                .build().toByteArray();

        List<CaseInput> cases = new ArrayList<>();

        // 01 Snappy, versioned IDs, known VIN — VINKNOWN→VEH-KNOWN, signals 1,8 resolved
        cases.add(new CaseInput("01 snappy, versioned ids, known VIN",
                env("VINKNOWN", 1000, b64(snappy(base))), standard()));

        // 02 Uncompressed proto
        cases.add(new CaseInput("02 uncompressed proto",
                env("VIN2", 1001, b64(base)), standard()));

        // 03 Double-wrapped (inner has VIN/ts)
        String inner = env("VININNER", 2002, b64(snappy(base)));
        cases.add(new CaseInput("03 double-wrapped",
                env("VINOUTER", 1002, b64(inner.getBytes(StandardCharsets.UTF_8))), standard()));

        // 04 Double-wrapped, inner has no VIN/ts
        String innerNoMeta = "{\"data\":\"" + b64(snappy(base)) + "\"}";
        cases.add(new CaseInput("04 double-wrapped, inner has no vin/ts",
                env("VINOUTER", 1003, b64(innerNoMeta.getBytes(StandardCharsets.UTF_8))), standard()));

        // 05 String signal (Vehicle.MultiRisingEdgeTrigger)
        cases.add(new CaseInput("05 string signal (trigger name)",
                env("VIN5", 1004, b64(snappy(vd("camp", "dm@h1")
                        .addCapturedSignals(str(5, 0, "brake_event"))
                        .addCapturedSignals(dbl(1, 0, 10)).build().toByteArray()))), standard()));

        // 06 DTC_INFO by name (signal 7 → Vehicle.ECU1.DTC_INFO)
        cases.add(new CaseInput("06 DTC_INFO by name",
                env("VIN6", 1005, b64(snappy(vd("camp", "dm@h1")
                        .addCapturedSignals(str(7, 0, dtc)).build().toByteArray()))), standard()));

        // 07 DTC_INFO by ID 901 (name = signal_901)
        cases.add(new CaseInput("07 DTC_INFO by id 901",
                env("VIN7", 1006, b64(snappy(vd("camp", "dm@h1")
                        .addCapturedSignals(str(901, 0, dtc)).build().toByteArray()))), standard()));

        // 08 Unknown signal ID (9999 not in DDB → signal_9999)
        cases.add(new CaseInput("08 unknown signal id",
                env("VIN8", 1007, b64(snappy(vd("camp", "dm@h1")
                        .addCapturedSignals(dbl(9999, 0, 1.5)).build().toByteArray()))), standard()));

        // 09 Empty data field (W1: no records)
        cases.add(new CaseInput("09 empty data", env("VIN9", 1008, ""), standard()));

        // 10 Missing data field (W1: no records)
        cases.add(new CaseInput("10 missing data field",
                "{\"vehicleId\":\"VIN10\",\"ts\":1009}", standard()));

        // 11 Invalid base64 (W1: no records)
        cases.add(new CaseInput("11 invalid base64",
                env("VIN11", 1010, "!!!not-base64!!!"), standard()));

        // 12 Base64 of non-proto bytes (W1: no records)
        cases.add(new CaseInput("12 base64 of non-proto bytes",
                env("VIN12", 1011, b64(new byte[]{(byte) 0xff, (byte) 0xff, (byte) 0xff})), standard()));

        // 13 Proto without decoder_sync_id (W1 fix: record emitted with decoderManifest:"")
        cases.add(new CaseInput("13 proto without decoder_sync_id",
                env("VIN13", 1012, b64(snappy(vd("camp", null)
                        .addCapturedSignals(dbl(1, 0, 3.0)).build().toByteArray()))), standard()));

        // 14 Double-wrapped, inner data empty (W1 fix: record emitted)
        cases.add(new CaseInput("14 double-wrapped, inner data empty",
                env("VIN14", 1013, b64("{\"data\":\"\"}".getBytes(StandardCharsets.UTF_8))),
                standard()));

        // 15 Campaign ID "@abc" (W1 fix: strip-after-check → "campaignSyncId":"")
        cases.add(new CaseInput("15 campaign id '@abc'",
                env("VIN15", 1014, b64(snappy(vd("@abc", "dm@h1")
                        .addCapturedSignals(dbl(1, 0, 3.0)).build().toByteArray()))), standard()));

        // 16 Value not set (default double = 0.0)
        cases.add(new CaseInput("16 value not set",
                env("VIN16", 1015, b64(snappy(vd("camp", "dm@h1")
                        .addCapturedSignals(CapturedSignal.newBuilder().setSignalId(1)
                                .setRelativeTimeMs(0).build())
                        .build().toByteArray()))), standard()));

        // 17 Complex-typed signal: primitive_type_in_signal set, so the legacy signal_id
        // field reads 0 and the pre-T4.1 code keyed the value "signal_0". The live path
        // keeps that output. Mutation: name complex samples by their resolved name →
        // "Vehicle.Speed" instead of "signal_0" → this case fails.
        cases.add(new CaseInput("17 complex-typed signal",
                env("VIN17", 1016, b64(snappy(vd("camp", "dm@h1")
                        .addCapturedSignals(CapturedSignal.newBuilder().setRelativeTimeMs(0)
                                .setPrimitiveTypeInSignal(
                                        PrimitiveTypeInComplexCapturedSignal.newBuilder().setSignalId(1).build())
                                .setDoubleValue(7.0).build())
                        .build().toByteArray()))), standard()));

        // 18 Repeated signal (buffer>1): last value wins
        cases.add(new CaseInput("18 repeated signal (buffer>1)",
                env("VIN18", 1017, b64(snappy(vd("camp", "dm@h1")
                        .addCapturedSignals(dbl(1, -200, 1))
                        .addCapturedSignals(dbl(1, -100, 2))
                        .addCapturedSignals(dbl(1, -300, 3))
                        .build().toByteArray()))), standard()));

        // 19 Not JSON (W1: no records)
        cases.add(new CaseInput("19 not JSON", "this is not json", standard()));

        // 20 ts missing (defaults to 0)
        cases.add(new CaseInput("20 ts missing",
                "{\"vehicleId\":\"VIN20\",\"data\":\"" + b64(snappy(base)) + "\"}", standard()));

        // 21 vehicleId missing (defaults to "")
        cases.add(new CaseInput("21 vehicleId missing",
                "{\"ts\":1020,\"data\":\"" + b64(snappy(base)) + "\"}", standard()));

        // 22 Null input (W1: no records)
        cases.add(new CaseInput("22 null input", null, standard()));

        // 23 data is a number (W1: no records)
        cases.add(new CaseInput("23 data is a number",
                "{\"vehicleId\":\"VIN23\",\"ts\":1022,\"data\":12345}", standard()));

        // 24 Zero-byte proto (W1 fix: empty VehicleData is NOT a failure → record emitted)
        cases.add(new CaseInput("24 zero-byte proto (empty VehicleData)",
                env("VIN24", 1023, b64(snappy(new byte[0]))), standard()));

        // 25 Named CMS fields: Vehicle.Speed→speed, Vehicle.CurrentLocation.Latitude→lat
        // Uses same input as case 01 but with a DDB fake that returns CMS catalog data.
        // The catalog scan returns {vss_path:Vehicle.Speed, json_field:speed} and
        // {vss_path:Vehicle.CurrentLocation.Latitude, json_field:lat}.
        cases.add(new CaseInput("25 named CMS fields",
                env("VINKNOWN", 1000, b64(snappy(base))), withCmsFields()));

        // 26 Snappy upload whose uncompressed proto is exactly 123 bytes.
        // The first byte of the Snappy output is 0x7B = '{' (the varint encoding of 123).
        // Before the W3 fix this was dropped as a failure; after the fix it decodes.
        //
        // NOTE: This is the ONLY case not taken from the pre-T4.1 code (b0b21f8b5).
        // It is an accepted exception to T5.1's no-output-change rule, recorded in
        // decisions.md "Groups 4-6, cycle 2" W3.
        //
        // Proto structure (123 bytes total — assertion below):
        //   campaign_sync_id = "camp_case26_snappy_123byte_" (27 chars) → 29 bytes
        //   decoder_sync_id  = "dm@h1" (5 chars)                        →  7 bytes
        //   collection_event_id = 42                                     →  2 bytes
        //   collection_event_time_ms_epoch = 1796152390000L              →  7 bytes
        //   6 × captured_signals (signalId=1, rel=0 omitted, dbl=42.5)  → 78 bytes
        //   total: 29+7+2+7+78 = 123 bytes
        byte[] proto26 = VehicleData.newBuilder()
                .setCampaignSyncId("camp_case26_snappy_123byte_")  // 27 chars
                .setDecoderSyncId("dm@h1")
                .setCollectionEventId(42)
                .setCollectionEventTimeMsEpoch(1_796_152_390_000L)
                .addCapturedSignals(dbl(1, 0, 42.5))
                .addCapturedSignals(dbl(1, 0, 42.5))
                .addCapturedSignals(dbl(1, 0, 42.5))
                .addCapturedSignals(dbl(1, 0, 42.5))
                .addCapturedSignals(dbl(1, 0, 42.5))
                .addCapturedSignals(dbl(1, 0, 42.5))
                .build().toByteArray();
        assertEquals("proto26 must be exactly 123 bytes for the first-byte Snappy test",
                123, proto26.length);
        byte[] proto26Compressed = snappy(proto26);
        assertEquals("First Snappy byte of proto26 must be 0x7B = '{'",
                (byte) 0x7B, proto26Compressed[0]);
        cases.add(new CaseInput("26 Snappy 123-byte proto (W3 fix, only non-pre-T4.1 case)",
                env("VIN26", 1025, proto26Compressed), standard()));

        // 27 Double-wrapped upload whose inner JSON object has no "data" field (probe X7).
        //
        // Before the W3 fix this gave a 0-sample success (a "ghost" record with the outer VIN
        // and "signals":{}). After the fix it is a counted failure because the JSON bytes are
        // treated as the payload directly, Snappy rejects them, and proto-parse fails.
        //
        // This is an accepted exception to T5.1's no-output-change rule, like case 26.
        // See review-g4-6-cycle3.md Suggestion 1a and decisions.md "Groups 4-6, cycle 3".
        //
        // NOTE: This case is NOT taken from the pre-T4.1 code (b0b21f8b5).
        // It is an accepted difference: pre-T4.1 produced a 0-sample success (1 record);
        // current code produces a counted failure (0 records).
        //
        // T7.0 (Mutation guard for case 27):
        // MD-W3-NODATACHECK: restoring `asText("")` so any parsed JSON counts as a double
        // wrap → the JSON bytes become a valid inner data field → proto-parse of the base64
        // of "VIN27_INNER" proto bytes succeeds (or fails differently) → counter row changes.
        // The `counters_match_pre_t41_per_case` assertion catches it ({0,1} → {1,0} or other).
        byte[] innerNoDataJson = "{\"vehicleId\":\"VIN27_INNER\",\"ts\":27000}"
                .getBytes(StandardCharsets.UTF_8);
        cases.add(new CaseInput("27 double-wrapped, inner JSON has no data field (T7.0, not from pre-T4.1)",
                env("VIN27", 27001, innerNoDataJson), standard()));

        return cases;
    }

    // ── DDB fakes ─────────────────────────────────────────────────────────────

    /**
     * Standard fake: signals 1,5,7,9008 resolved (9008, not 8: 8 is retired into value-map ID 140, U3); VINKNOWN → VEH-KNOWN; all scans empty.
     * Matches the reviewer's CountingDdb.
     */
    static FakeGoldenDdb standard() {
        FakeGoldenDdb fake = new FakeGoldenDdb(false);
        fake.addSignal("DECODER#dm@h1#1", 1, "Vehicle.Speed");
        fake.addSignal("DECODER#dm@h1#1", 5, "Vehicle.MultiRisingEdgeTrigger");
        fake.addSignal("DECODER#dm@h1#1", 7, "Vehicle.ECU1.DTC_INFO");
        fake.addSignal("DECODER#dm@h1#1", 9008, "Vehicle.CurrentLocation.Latitude");
        fake.addSignal("DECODER#dm#1", 1, "Vehicle.Speed");
        fake.addSignal("DECODER#dm#1", 5, "Vehicle.MultiRisingEdgeTrigger");
        fake.addSignal("DECODER#dm#1", 7, "Vehicle.ECU1.DTC_INFO");
        fake.addSignal("DECODER#dm#1", 9008, "Vehicle.CurrentLocation.Latitude");
        fake.knownVins.put("VINKNOWN", "VEH-KNOWN");
        return fake;
    }

    /**
     * CMS-fields fake: same as standard() plus a signal-catalog scan that returns
     * Vehicle.Speed→speed and Vehicle.CurrentLocation.Latitude→lat.
     */
    static FakeGoldenDdb withCmsFields() {
        FakeGoldenDdb fake = standard();
        fake.hasCmsFields = true;
        return fake;
    }

    static class FakeGoldenDdb implements DynamoDbClient {
        final Map<String, List<Map<String, AttributeValue>>> queryData = new HashMap<>();
        final Map<String, String> knownVins = new HashMap<>();
        boolean hasCmsFields;

        FakeGoldenDdb(boolean hasCmsFields) { this.hasCmsFields = hasCmsFields; }

        void addSignal(String pk, int id, String name) {
            queryData.computeIfAbsent(pk, k -> new ArrayList<>()).add(Map.of(
                    "signalId", AttributeValue.builder().n(String.valueOf(id)).build(),
                    "fullyQualifiedName", AttributeValue.builder().s(name).build()));
        }

        @Override
        public QueryResponse query(QueryRequest req) {
            if (VehicleIdByVin.VIN_INDEX.equals(req.indexName())) {
                String vin = req.expressionAttributeValues().get(":v").s();
                String vid = knownVins.get(vin);
                if (vid != null) {
                    return QueryResponse.builder().items(List.of(
                            Map.of("vehicleId", AttributeValue.builder().s(vid).build()))).build();
                }
                return QueryResponse.builder().items(Collections.emptyList()).build();
            }
            String pk = req.expressionAttributeValues().getOrDefault(":pk",
                    AttributeValue.builder().s("").build()).s();
            List<Map<String, AttributeValue>> items =
                    queryData.getOrDefault(pk, Collections.emptyList());
            return QueryResponse.builder().items(items).build();
        }

        @Override
        public ScanResponse scan(ScanRequest req) {
            if (hasCmsFields && req.tableName() != null &&
                    req.tableName().contains("signal-catalog")) {
                // Return catalog entries so ensureCmsFieldsLoaded populates both
                // CMS_FIELDS_BY_ID (by signal_id) and CMS_FIELDS (by vss_path).
                // Case 25 uses signal IDs 1 (Vehicle.Speed) and 9008 (Vehicle.CurrentLocation.Latitude).
                // Synthetic 9008, not 8: 8 is retired into 140 (retired-ids-6.1.json), a value-map ID
                // (U3), whose map would drop 30.1. 9008 is not retired, so the catalog carries id=9008.
                return ScanResponse.builder().items(List.of(
                        Map.of("signal_id", AttributeValue.builder().n("1").build(),
                               "vss_path", AttributeValue.builder().s("Vehicle.Speed").build(),
                               "json_field", AttributeValue.builder().s("speed").build()),
                        Map.of("signal_id", AttributeValue.builder().n("9008").build(),
                               "vss_path",
                               AttributeValue.builder().s("Vehicle.CurrentLocation.Latitude").build(),
                               "json_field", AttributeValue.builder().s("lat").build())
                )).build();
            }
            return ScanResponse.builder().items(Collections.emptyList()).build();
        }

        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() {}
    }

    // ── Proto / encode helpers ────────────────────────────────────────────────

    static VehicleData.Builder vd(String campaignSyncId, String decoderSyncId) {
        VehicleData.Builder b = VehicleData.newBuilder()
                .setCollectionEventId(42)
                .setCollectionEventTimeMsEpoch(1_796_152_390_000L);
        if (campaignSyncId != null) b.setCampaignSyncId(campaignSyncId);
        if (decoderSyncId  != null) b.setDecoderSyncId(decoderSyncId);
        return b;
    }

    static CapturedSignal dbl(int id, long rel, double v) {
        return CapturedSignal.newBuilder()
                .setSignalId(id).setRelativeTimeMs(rel).setDoubleValue(v).build();
    }

    static CapturedSignal str(int id, long rel, String v) {
        return CapturedSignal.newBuilder()
                .setSignalId(id).setRelativeTimeMs(rel).setStringValue(v).build();
    }

    static String env(String vin, long ts, String data) {
        return "{\"vehicleId\":\"" + vin + "\",\"ts\":" + ts + ",\"data\":\"" + data + "\"}";
    }

    static String env(String vin, long ts, byte[] dataBytes) {
        return env(vin, ts, b64(dataBytes));
    }

    static String b64(byte[] b) {
        return Base64.getEncoder().encodeToString(b);
    }

    static byte[] snappy(byte[] b) throws Exception {
        return org.xerial.snappy.Snappy.compress(b);
    }

    // ── Golden fixture loader ─────────────────────────────────────────────────

    private List<String> loadGolden() throws Exception {
        try (InputStream is = getClass().getResourceAsStream(GOLDEN_RESOURCE)) {
            if (is == null) {
                fail("Golden fixture not found: " + GOLDEN_RESOURCE
                        + " — run FWTelemetryProcessorGoldenGeneratorTest to generate it");
            }
            return readNonBlankLines(is);
        }
    }

    static List<String> readNonBlankLines(InputStream is) throws Exception {
        List<String> lines = new ArrayList<>();
        try (BufferedReader br = new BufferedReader(
                new InputStreamReader(is, StandardCharsets.UTF_8))) {
            String line;
            while ((line = br.readLine()) != null) {
                if (!line.isBlank()) lines.add(line.trim());
            }
        }
        return lines;
    }
}
