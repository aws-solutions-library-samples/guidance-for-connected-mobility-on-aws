package com.cms.fwelakewriter;

import com.cms.fwedecode.*;
import org.apache.flink.table.data.GenericRowData;
import org.apache.flink.table.data.StringData;
import org.apache.flink.table.data.TimestampData;
import org.junit.jupiter.api.Test;

import java.io.BufferedReader;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.util.*;
import java.util.concurrent.atomic.AtomicLong;
import java.util.function.LongConsumer;

import static org.junit.jupiter.api.Assertions.*;

/**
 * Tests for {@link SampleRows}: column order, routing, plausibility gating, complex-type
 * skipping, and a fixture test over the 505-upload JSONL file.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T7.1b
 *
 * <p>Mutation log (testing.md § "Mutation testing at the green boundary"):
 *
 * <pre>
 * M-S1 (columns 2 and 3 swapped — signal_id and signal_name transposed):
 *   Applied: in sampleRow(), set field[2] = str(sample.signalName) and
 *            field[3] = sample.signalId (swapped from spec order).
 *   → test_signal_row_field_2_is_signal_id_int FAIL ✓ caught
 *     (field[2] is a StringData under M-S1, not an Integer; assertion fails)
 * </pre>
 *
 * <pre>
 * M-S2 (complex sample guard removed — complexType samples are written):
 *   Applied: removed "if (sample.complexType) { complexSkipped++; continue; }"
 *   → test_complex_typed_sample_produces_no_rows FAIL ✓ caught
 *     (the synthetic complex-typed sample appears in signalRows; size assertion fails)
 * </pre>
 *
 * <pre>
 * M-S3 (plausibility branch removed — all samples route to signal/location tables):
 *   Applied: removed the PlausibilityResult check; all non-complex samples go to router.
 *   → test_too_old_sample_goes_to_errors_only FAIL ✓ caught
 *     (the too-old sample appears in signalRows instead of errorRows; both assertions fail)
 * </pre>
 */
class SampleRowsTest {

    // ── Location prefixes from fwe_lake.yaml ─────────────────────────────────

    private static final List<String> LOCATION_PREFIXES = List.of(
            "Vehicle.CurrentLocation.",
            "Vehicle.Fleet.Geofence.Center.",
            "Vehicle.CMS.Fleet.Geofence.Center.");

    // ── Plausibility: 8 days old + 5 minutes ahead (from fwe_lake.yaml / spec D4) ──
    private static final long MAX_AGE_SEC   = 8L * 24 * 3600;  // 8 days (7-day TTL + 1-day slack)
    private static final long MAX_AHEAD_SEC = 300L;             // 5 minutes

    // ── Wide plausibility for fixture test: 2 years + 1 hour ahead ──────────
    private static final Plausibility WIDE_PLAUSIBILITY = new Plausibility(
            730L * 24 * 3600,   // 730 days (Plausibility.MAX_AGE_SECONDS_LIMIT floor)
            3_600L);            // 1 hour (Plausibility.MAX_AHEAD_SECONDS_LIMIT floor)

    private static final Plausibility NARROW_PLAUSIBILITY = new Plausibility(MAX_AGE_SEC, MAX_AHEAD_SEC);

    private final SampleRouter router   = new SampleRouter(LOCATION_PREFIXES, java.util.Set.of(219, 220, 233, 234));
    private final SampleRows   narrowRows = new SampleRows(router, NARROW_PLAUSIBILITY);
    private final SampleRows   wideRows   = new SampleRows(router, WIDE_PLAUSIBILITY);

    // ── Received time for synthetic tests ────────────────────────────────────
    private static final long RECV_MS = 1_796_200_000_000L; // arbitrary recent epoch ms

    // ── no-op consumer ───────────────────────────────────────────────────────
    private static final LongConsumer NO_OP = count -> {};

    // ── Helpers ───────────────────────────────────────────────────────────────

    private static Sample dbl(String signalName, long sampleTimeMs, double value) {
        // Synthetic IDs 9042/9043: 42 and 43 are retired IDs (retired-ids-6.1.json), which SampleRows remaps.
        return new Sample("v1", signalName, 9042, sampleTimeMs, value,
                "decoder@abc", "campaign@abc123", false);
    }

    private static Sample str(String signalName, long sampleTimeMs, String value) {
        return new Sample("v1", signalName, 9043, sampleTimeMs, value,
                "decoder@abc", "campaign@abc123", false);
    }

    private static Sample complex(String signalName, long sampleTimeMs) {
        // complexType = true
        return new Sample("v1", signalName, 44, sampleTimeMs, 1.0,
                "decoder@abc", "campaign@abc123", true /* complexType */);
    }

    private static DecodedUpload upload(List<Sample> samples) {
        return new DecodedUpload(
                "vehicle-1", "VIN001", RECV_MS,
                RECV_MS - 100, 999L,
                "decoder@abc", "campaign@abc123",
                "deadbeef", null /* failureReason */,
                samples);
    }

    private static DecodedUpload failedUpload(String reason) {
        return new DecodedUpload(
                "vehicle-1", "VIN001", RECV_MS,
                RECV_MS, 0L,
                "", null, null,
                reason,
                Collections.emptyList());
    }

    // ══════════════════════════════════════════════════════════════════════════
    // ── Failed-decode tests ───────────────────────────────────────────────────
    // ══════════════════════════════════════════════════════════════════════════

    @Test
    void test_failed_decode_produces_exactly_one_error_row() {
        DecodedUpload failed = failedUpload("InvalidProtocolBufferException: ...");
        SampleRows.Result r = narrowRows.convert(failed, NO_OP);
        assertEquals(0, r.signalRows.size(),   "no signal rows for a failed decode");
        assertEquals(0, r.locationRows.size(), "no location rows for a failed decode");
        assertEquals(1, r.errorRows.size(),    "exactly one error row for a failed decode");
    }

    @Test
    void test_failed_decode_error_row_has_15_fields() {
        SampleRows.Result r = narrowRows.convert(failedUpload("boom"), NO_OP);
        assertEquals(15, r.errorRows.get(0).getArity());
    }

    @Test
    void test_failed_decode_error_row_reason_at_field_14() {
        String reason = "InvalidProtocolBufferException: test";
        SampleRows.Result r = narrowRows.convert(failedUpload(reason), NO_OP);
        GenericRowData row = r.errorRows.get(0);
        assertEquals(StringData.fromString(reason), row.getField(14),
                "error_reason must be at index 14 (last column)");
    }

    @Test
    void test_failed_decode_received_time_at_field_8() {
        SampleRows.Result r = narrowRows.convert(failedUpload("boom"), NO_OP);
        GenericRowData row = r.errorRows.get(0);
        assertEquals(TimestampData.fromEpochMillis(RECV_MS), row.getField(8),
                "received_time (field 8) must be populated even for a failed decode");
    }

    @Test
    void test_failed_decode_sample_level_fields_are_null() {
        SampleRows.Result r = narrowRows.convert(failedUpload("boom"), NO_OP);
        GenericRowData row = r.errorRows.get(0);
        // signal_id (2), signal_name (3), value_double (4), value_string (5),
        // sample_time (6), collection_event_time (7), collection_event_id (9) → null
        assertNull(row.getField(2),  "signal_id null for failed decode");
        assertNull(row.getField(3),  "signal_name null for failed decode");
        assertNull(row.getField(4),  "value_double null for failed decode");
        assertNull(row.getField(5),  "value_string null for failed decode");
        assertNull(row.getField(6),  "sample_time null for failed decode");
        assertNull(row.getField(7),  "collection_event_time null for failed decode");
        assertNull(row.getField(9),  "collection_event_id null for failed decode");
    }

    // ══════════════════════════════════════════════════════════════════════════
    // ── Plausibility gating (mutant M-S3) ─────────────────────────────────────
    // ══════════════════════════════════════════════════════════════════════════

    /**
     * A sample that is too old must land in {@code sample_errors}, NOT in signal_samples.
     *
     * <p>Mutation M-S3: removing the plausibility branch routes it to signal_samples;
     * both assertions below catch that.
     */
    @Test
    void test_too_old_sample_goes_to_errors_only() {
        long tooOldMs = RECV_MS - (MAX_AGE_SEC * 1_000L) - 1_000L; // 1 s past the age limit
        Sample old = dbl("Vehicle.Speed", tooOldMs, 60.0);
        SampleRows.Result r = narrowRows.convert(upload(List.of(old)), NO_OP);
        // Mutation M-S3: without the check, old sample ends up in signalRows
        assertEquals(0, r.signalRows.size(),
                "M-S3: too-old sample must NOT appear in signal_samples");
        assertEquals(1, r.errorRows.size(),
                "M-S3: too-old sample must appear in sample_errors");
    }

    @Test
    void test_too_old_error_row_has_reason_older_than_max_ttl() {
        long tooOldMs = RECV_MS - (MAX_AGE_SEC * 1_000L) - 1_000L;
        Sample old = dbl("Vehicle.Speed", tooOldMs, 60.0);
        SampleRows.Result r = narrowRows.convert(upload(List.of(old)), NO_OP);
        GenericRowData row = r.errorRows.get(0);
        assertEquals(StringData.fromString("older_than_max_ttl"), row.getField(14),
                "error_reason must be 'older_than_max_ttl' for a too-old sample");
    }

    @Test
    void test_too_ahead_sample_goes_to_errors_only() {
        long tooAheadMs = RECV_MS + (MAX_AHEAD_SEC * 1_000L) + 1_000L; // 1 s past the ahead limit
        Sample ahead = dbl("Vehicle.Speed", tooAheadMs, 60.0);
        SampleRows.Result r = narrowRows.convert(upload(List.of(ahead)), NO_OP);
        assertEquals(0, r.signalRows.size(),
                "too-ahead sample must NOT appear in signal_samples");
        assertEquals(1, r.errorRows.size(),
                "too-ahead sample must appear in sample_errors");
    }

    @Test
    void test_too_ahead_error_row_has_reason_ahead_of_arrival() {
        long tooAheadMs = RECV_MS + (MAX_AHEAD_SEC * 1_000L) + 1_000L;
        Sample ahead = dbl("Vehicle.Speed", tooAheadMs, 60.0);
        SampleRows.Result r = narrowRows.convert(upload(List.of(ahead)), NO_OP);
        assertEquals(StringData.fromString("ahead_of_arrival"), r.errorRows.get(0).getField(14));
    }

    @Test
    void test_plausible_sample_does_not_appear_in_error_rows() {
        Sample plausible = dbl("Vehicle.Speed", RECV_MS - 1_000L, 60.0);
        SampleRows.Result r = narrowRows.convert(upload(List.of(plausible)), NO_OP);
        assertEquals(1, r.signalRows.size(),   "plausible sample must appear in signal_samples");
        assertEquals(0, r.errorRows.size(),    "plausible sample must NOT appear in sample_errors");
    }

    // ══════════════════════════════════════════════════════════════════════════
    // ── Complex-type skipping (mutant M-S2) ───────────────────────────────────
    // ══════════════════════════════════════════════════════════════════════════

    /**
     * A complex-typed sample must not produce any row in any output table.
     *
     * <p>Mutation M-S2: removing the complexType guard writes the sample to signal_samples;
     * the size assertion catches that.
     */
    @Test
    void test_complex_typed_sample_produces_no_rows() {
        Sample cmplx = complex("Vehicle.Speed", RECV_MS - 100L);
        SampleRows.Result r = narrowRows.convert(upload(List.of(cmplx)), NO_OP);
        // Mutation M-S2: without the guard, the complex sample appears in signalRows
        assertEquals(0, r.signalRows.size(),
                "M-S2: complex-typed sample must NOT appear in signal_samples");
        assertEquals(0, r.locationRows.size(), "complex-typed sample not in location_samples");
        assertEquals(0, r.errorRows.size(),    "complex-typed sample not in sample_errors");
    }

    @Test
    void test_complex_typed_sample_increments_counter() {
        Sample cmplx1 = complex("Vehicle.Speed", RECV_MS - 100L);
        Sample cmplx2 = complex("Vehicle.RPM",   RECV_MS - 200L);
        AtomicLong skipped = new AtomicLong(0L);
        narrowRows.convert(upload(List.of(cmplx1, cmplx2)), skipped::addAndGet);
        assertEquals(2L, skipped.get(), "counter must receive total complex samples skipped");
    }

    @Test
    void test_no_complex_samples_does_not_invoke_counter() {
        Sample normal = dbl("Vehicle.Speed", RECV_MS - 100L, 60.0);
        AtomicLong skipped = new AtomicLong(-1L); // sentinel; must stay -1 if not called
        narrowRows.convert(upload(List.of(normal)), count -> skipped.set(count));
        assertEquals(-1L, skipped.get(), "consumer must NOT be called when no complex samples");
    }

    // ══════════════════════════════════════════════════════════════════════════
    // ── Column order: 14-column signal/location rows (mutant M-S1) ────────────
    // ══════════════════════════════════════════════════════════════════════════

    /**
     * field[2] must be the signal_id (Integer), not the signal_name (StringData).
     *
     * <p>Mutation M-S1: swapping field[2] and field[3] puts a StringData at [2];
     * this assertion catches it.
     */
    @Test
    void test_signal_row_field_2_is_signal_id_int() {
        int expectedSignalId = 9042;
        // The helper dbl() creates a Sample with signalId = 9042
        Sample s = dbl("Vehicle.Speed", RECV_MS - 100L, 60.0);
        SampleRows.Result r = narrowRows.convert(upload(List.of(s)), NO_OP);
        Object field2 = r.signalRows.get(0).getField(2);
        // Mutation M-S1: swapping [2] and [3] puts a StringData here, not an Integer
        assertInstanceOf(Integer.class, field2,
                "M-S1: field[2] must be Integer (signal_id), not StringData (signal_name). "
                + "Swapping [2] and [3] would put a StringData at [2].");
        assertEquals(expectedSignalId, (Integer) field2);
    }

    @Test
    void test_signal_row_field_3_is_signal_name_string_data() {
        Sample s = dbl("Vehicle.Speed", RECV_MS - 100L, 60.0);
        SampleRows.Result r = narrowRows.convert(upload(List.of(s)), NO_OP);
        Object field3 = r.signalRows.get(0).getField(3);
        assertInstanceOf(StringData.class, field3,
                "field[3] must be StringData (signal_name)");
        assertEquals(StringData.fromString("Vehicle.Speed"), field3);
    }

    @Test
    void test_signal_row_has_14_fields() {
        Sample s = dbl("Vehicle.Speed", RECV_MS - 100L, 60.0);
        SampleRows.Result r = narrowRows.convert(upload(List.of(s)), NO_OP);
        assertEquals(14, r.signalRows.get(0).getArity());
    }

    @Test
    void test_signal_row_full_column_order() {
        // Build a double-valued sample with known field values
        long sampleMs  = RECV_MS - 1_000L;
        long eventMs   = RECV_MS - 100L;
        long recvMs    = RECV_MS;
        long eventId   = 999L;
        int  signalId  = 9042;
        double val     = 123.45;
        String signalName   = "Vehicle.Speed";
        String decoderSyncId   = "decoder@abc";
        String campaignSyncId  = "campaign@abc123";
        String vehicleId       = "vehicle-1";
        String vin             = "VIN001";

        Sample s = new Sample(vehicleId, signalName, signalId, sampleMs, val,
                decoderSyncId, campaignSyncId, false);
        DecodedUpload u = new DecodedUpload(vehicleId, vin, recvMs, eventMs, eventId,
                decoderSyncId, campaignSyncId, "sha256", null, List.of(s));
        SampleRows.Result r = narrowRows.convert(u, NO_OP);
        GenericRowData row = r.signalRows.get(0);

        // 0: vehicle_id
        assertEquals(StringData.fromString(vehicleId), row.getField(0));
        // 1: vin
        assertEquals(StringData.fromString(vin), row.getField(1));
        // 2: signal_id (int)
        assertEquals(signalId, row.getField(2));
        // 3: signal_name
        assertEquals(StringData.fromString(signalName), row.getField(3));
        // 4: value_double (non-null for double sample)
        assertEquals(val, row.getField(4));
        // 5: value_string (null for double sample)
        assertNull(row.getField(5));
        // 6: sample_time
        assertEquals(TimestampData.fromEpochMillis(sampleMs), row.getField(6));
        // 7: collection_event_time
        assertEquals(TimestampData.fromEpochMillis(eventMs), row.getField(7));
        // 8: received_time
        assertEquals(TimestampData.fromEpochMillis(recvMs), row.getField(8));
        // 9: collection_event_id (long)
        assertEquals(eventId, row.getField(9));
        // 10: campaign_sync_id
        assertEquals(StringData.fromString(campaignSyncId), row.getField(10));
        // 11: campaign_name (part before '@')
        assertEquals(StringData.fromString("campaign"), row.getField(11));
        // 12: decoder_sync_id
        assertEquals(StringData.fromString(decoderSyncId), row.getField(12));
        // 13: writer_version
        assertEquals(StringData.fromString(SampleRows.WRITER_VERSION), row.getField(13));
    }

    // ══════════════════════════════════════════════════════════════════════════
    // ── Error row: 15-column layout, error_reason last ────────────────────────
    // ══════════════════════════════════════════════════════════════════════════

    @Test
    void test_error_row_has_15_fields() {
        Sample old = dbl("Vehicle.Speed", RECV_MS - (MAX_AGE_SEC * 1_000L) - 1L, 1.0);
        SampleRows.Result r = narrowRows.convert(upload(List.of(old)), NO_OP);
        assertEquals(15, r.errorRows.get(0).getArity());
    }

    @Test
    void test_error_row_error_reason_is_last_field_14() {
        Sample old = dbl("Vehicle.Speed", RECV_MS - (MAX_AGE_SEC * 1_000L) - 1L, 1.0);
        SampleRows.Result r = narrowRows.convert(upload(List.of(old)), NO_OP);
        GenericRowData row = r.errorRows.get(0);
        // Field 14 is the LAST column (error_reason); anything earlier is not error_reason.
        assertEquals(StringData.fromString("older_than_max_ttl"), row.getField(14));
        // Field 13 is writer_version, not error_reason
        assertEquals(StringData.fromString(SampleRows.WRITER_VERSION), row.getField(13));
    }

    // ══════════════════════════════════════════════════════════════════════════
    // ── String signals and MultiRisingEdgeTrigger ──────────────────────────────
    // ══════════════════════════════════════════════════════════════════════════

    /**
     * {@code Vehicle.MultiRisingEdgeTrigger} is a string-valued signal from 2a.
     * It must land in {@code value_string} (field 5) with {@code value_double} null.
     */
    @Test
    void test_multi_rising_edge_trigger_lands_in_value_string() {
        Sample trigger = str("Vehicle.MultiRisingEdgeTrigger", RECV_MS - 50L, "triggered");
        SampleRows.Result r = narrowRows.convert(upload(List.of(trigger)), NO_OP);
        assertEquals(1, r.signalRows.size(), "MultiRisingEdgeTrigger routes to signal_samples");
        GenericRowData row = r.signalRows.get(0);
        assertNull(row.getField(4),  "value_double must be null for a string signal");
        assertEquals(StringData.fromString("triggered"), row.getField(5),
                "value_string must hold the trigger name");
    }

    @Test
    void test_string_signal_value_double_is_null() {
        Sample dtc = str("Vehicle.ECU1.DTC_INFO", RECV_MS - 50L, "{\"codes\":[]}");
        SampleRows.Result r = narrowRows.convert(upload(List.of(dtc)), NO_OP);
        assertNull(r.signalRows.get(0).getField(4), "value_double null for string signal");
    }

    @Test
    void test_double_signal_value_string_is_null() {
        Sample spd = dbl("Vehicle.Speed", RECV_MS - 50L, 55.0);
        SampleRows.Result r = narrowRows.convert(upload(List.of(spd)), NO_OP);
        assertNull(r.signalRows.get(0).getField(5), "value_string null for double signal");
    }

    // ══════════════════════════════════════════════════════════════════════════
    // ── Routing: location vs signal ────────────────────────────────────────────
    // ══════════════════════════════════════════════════════════════════════════

    @Test
    void test_location_signal_routes_to_location_rows() {
        Sample loc = dbl("Vehicle.CurrentLocation.Latitude", RECV_MS - 50L, 48.0);
        SampleRows.Result r = narrowRows.convert(upload(List.of(loc)), NO_OP);
        assertEquals(1, r.locationRows.size(), "location signal must go to locationRows");
        assertEquals(0, r.signalRows.size(),   "location signal must not go to signalRows");
    }

    @Test
    void test_geofence_center_routes_to_location_rows() {
        Sample geo = dbl("Vehicle.CMS.Fleet.Geofence.Center.Longitude", RECV_MS - 50L, -73.0);
        SampleRows.Result r = narrowRows.convert(upload(List.of(geo)), NO_OP);
        assertEquals(1, r.locationRows.size());
    }

    @Test
    void test_navigation_heading_routes_to_signal_rows() {
        // Vehicle.CMS.Navigation.Heading does not start with any location prefix
        Sample hdg = dbl("Vehicle.CMS.Navigation.Heading", RECV_MS - 50L, 270.0);
        SampleRows.Result r = narrowRows.convert(upload(List.of(hdg)), NO_OP);
        assertEquals(1, r.signalRows.size());
        assertEquals(0, r.locationRows.size());
    }

    // ══════════════════════════════════════════════════════════════════════════
    // ── campaign_name extraction ──────────────────────────────────────────────
    // ══════════════════════════════════════════════════════════════════════════

    @Test
    void test_campaign_name_extracted_before_at() {
        assertEquals("my-campaign", SampleRows.campaignName("my-campaign@abc123"));
    }

    @Test
    void test_campaign_name_whole_string_when_no_at() {
        assertEquals("my-campaign", SampleRows.campaignName("my-campaign"));
    }

    @Test
    void test_campaign_name_null_when_input_null() {
        assertNull(SampleRows.campaignName(null));
    }

    @Test
    void test_campaign_name_in_signal_row_field_11() {
        // campaignSyncId = "campaign@abc123" → campaign_name = "campaign"
        Sample s = dbl("Vehicle.Speed", RECV_MS - 50L, 1.0);
        SampleRows.Result r = narrowRows.convert(upload(List.of(s)), NO_OP);
        assertEquals(StringData.fromString("campaign"), r.signalRows.get(0).getField(11));
    }

    @Test
    void test_campaign_name_null_when_no_campaign_sync_id() {
        // Build an upload with null campaignSyncId
        Sample s = new Sample("v1", "Vehicle.Speed", 1, RECV_MS - 50L, 1.0, "dec", null, false);
        DecodedUpload u = new DecodedUpload("v1", "VIN", RECV_MS, RECV_MS, 1L,
                "dec", null, "sha", null, List.of(s));
        SampleRows.Result r = narrowRows.convert(u, NO_OP);
        assertNull(r.signalRows.get(0).getField(10), "campaign_sync_id must be null");
        assertNull(r.signalRows.get(0).getField(11), "campaign_name must be null when sync_id null");
    }

    // ══════════════════════════════════════════════════════════════════════════
    // ── Fixture test: 505 uploads, 11,727 rows ────────────────────────────────
    // ══════════════════════════════════════════════════════════════════════════

    /**
     * Fixture test using {@code staging-2026-12-01T19.jsonl} (505 uploads, 11,727 samples).
     *
     * <p>Decodes all uploads with {@link NoopSignalNameResolver} (signal names → "signal_&lt;id&gt;")
     * and a wide plausibility window, then asserts:
     * <ul>
     *   <li>Total rows across all three tables = 11,727</li>
     *   <li>location/signal split matches an independent count computed here from signal names</li>
     * </ul>
     *
     * <p>With the noop resolver, all signal names are "signal_&lt;id&gt;" — none start with a
     * location prefix, so the independent count produces 0 location samples and all non-complex,
     * plausible samples go to signal_samples.
     */
    @Test
    void test_fixture_total_11727_rows_and_location_signal_split() throws Exception {
        FweUploadDecoder decoder = new FweUploadDecoder(
                new NoopSignalNameResolver(),
                vin -> vin);  // VehicleIdResolver: identity

        List<DecodedUpload> uploads = loadFixture(decoder);

        // ── Independent reference counts ─────────────────────────────────────
        // For each sample that is non-complex and within the wide plausibility window,
        // determine its target table using the same router and plausibility settings as
        // the SampleRows instance under test, and count independently.
        long refSignal   = 0L;
        long refLocation = 0L;
        long refError    = 0L;  // only from failed decodes; plausibility failures = 0 (wide window)
        long refSkipped  = 0L;  // complex-typed samples

        for (DecodedUpload u : uploads) {
            if (u.failureReason != null) {
                refError++;   // one error row per failed decode
                continue;
            }
            for (Sample s : u.samples) {
                if (s.complexType) {
                    refSkipped++;
                    continue;
                }
                PlausibilityResult pr = WIDE_PLAUSIBILITY.check(s.sampleTimeMs, u.receivedTimeMs);
                if (pr != PlausibilityResult.PLAUSIBLE) {
                    refError++;
                    continue;
                }
                SampleTable target = router.route(s);
                if (target == SampleTable.LOCATION_SAMPLES) refLocation++;
                else                                         refSignal++;
            }
        }

        // ── Run SampleRows ────────────────────────────────────────────────────
        AtomicLong skippedByHook = new AtomicLong(0L);
        long totalSignal   = 0L;
        long totalLocation = 0L;
        long totalError    = 0L;

        for (DecodedUpload u : uploads) {
            SampleRows.Result r = wideRows.convert(u, skippedByHook::addAndGet);
            totalSignal   += r.signalRows.size();
            totalLocation += r.locationRows.size();
            totalError    += r.errorRows.size();
        }

        long totalRows = totalSignal + totalLocation + totalError;

        // ── Assertions ────────────────────────────────────────────────────────

        // The fixture golden count: 11,727 samples (from fwe-decode T4.1 golden test).
        // complex + plausibility_failures + written rows = 11,727
        assertEquals(11_727L, totalRows + skippedByHook.get(),
                "total written rows + skipped complex should equal 11,727 fixture samples");

        // Primary assertion: total written rows must equal the reference count.
        assertEquals(refSignal + refLocation + refError, totalRows,
                "total written rows must match independent reference count");

        // Split: signal vs location (with noop resolver, all signal names are signal_<id>
        // → 0 location; both assertions still verify the router is applied correctly)
        assertEquals(refSignal,   totalSignal,   "signal_samples count matches reference");
        assertEquals(refLocation, totalLocation, "location_samples count matches reference");
        assertEquals(refError,    totalError,    "sample_errors count matches reference");
        assertEquals(refSkipped,  skippedByHook.get(),
                "complex-skipped count matches reference");

        // Log the split for the hand-back note (visible in surefire reports)
        System.out.printf(
                "[fixture split] signal=%d location=%d errors=%d skipped=%d total_written=%d%n",
                totalSignal, totalLocation, totalError, skippedByHook.get(), totalRows);
    }

    /**
     * Same fixture with the staging decoder manifest's real names
     * ({@code fwe-uploads/cms-fleet-v3-signal-names.json}), so the location split is exercised.
     * The reference split uses literal prefixes, not the router under test.
     * Mutation: router sends everything to signal_samples → location count 0 → caught.
     */
    @Test
    void test_fixture_with_manifest_names_splits_location_rows() throws Exception {
        Map<Integer, String> names = loadNames();
        FweUploadDecoder decoder = new FweUploadDecoder(id -> names, vin -> vin);
        List<DecodedUpload> uploads = loadFixture(decoder);

        long refLocation = 0L, refSignal = 0L;
        for (DecodedUpload u : uploads) {
            assertNull(u.failureReason, "fixture uploads all decode");
            for (Sample s : u.samples) {
                if (s.signalName.startsWith("Vehicle.CurrentLocation.")
                        || s.signalName.startsWith("Vehicle.Fleet.Geofence.Center.")) refLocation++;
                else refSignal++;
            }
        }
        long location = 0L, signal = 0L, errors = 0L;
        for (DecodedUpload u : uploads) {
            SampleRows.Result r = wideRows.convert(u, n -> { });
            location += r.locationRows.size();
            signal += r.signalRows.size();
            errors += r.errorRows.size();
        }
        assertTrue(refLocation > 0, "the fixture carries location signals");
        assertEquals(11_727L, refLocation + refSignal);
        assertEquals(refLocation, location, "location_samples");
        assertEquals(refSignal, signal, "signal_samples");
        assertEquals(0L, errors, "no errors in the fixture");
        System.out.printf("[fixture split, named] signal=%d location=%d%n", signal, location);
    }

    private static Map<Integer, String> loadNames() throws Exception {
        InputStream is = SampleRowsTest.class.getClassLoader()
                .getResourceAsStream("fwe-uploads/cms-fleet-v3-signal-names.json");
        assertNotNull(is, "fwe-uploads/cms-fleet-v3-signal-names.json not on the test classpath");
        com.fasterxml.jackson.databind.JsonNode root =
                new com.fasterxml.jackson.databind.ObjectMapper().readTree(is);
        Map<Integer, String> out = new HashMap<>();
        root.path("signals").fields().forEachRemaining(e ->
                out.put(Integer.parseInt(e.getKey()), e.getValue().asText()));
        return out;
    }

    // ── Fixture loading helper ─────────────────────────────────────────────────

    private static List<DecodedUpload> loadFixture(FweUploadDecoder decoder) throws Exception {
        // The fixture is on the test classpath at fwe-uploads/staging-2026-12-01T19.jsonl
        // (added via <testResource> in pom.xml, same pattern as modules/flink).
        InputStream is = SampleRowsTest.class.getClassLoader()
                .getResourceAsStream("fwe-uploads/staging-2026-12-01T19.jsonl");
        assertNotNull(is,
                "Fixture file fwe-uploads/staging-2026-12-01T19.jsonl not found on classpath. "
                + "Ensure the <testResource> in pom.xml is configured correctly.");

        List<DecodedUpload> uploads = new ArrayList<>();
        try (BufferedReader br = new BufferedReader(
                new InputStreamReader(is, StandardCharsets.UTF_8))) {
            String line;
            while ((line = br.readLine()) != null) {
                if (!line.isBlank()) {
                    uploads.add(decoder.decode(line));
                }
            }
        }
        return uploads;
    }

    // ══════════════════════════════════════════════════════════════════════════
    // ── T5.2: DTC row tests ───────────────────────────────────────────────────
    // ══════════════════════════════════════════════════════════════════════════
    //
    // Mutation log (testing.md § "Mutation testing at the green boundary"):
    //
    // T5.2-M-NULL (row written when activeDtcs is null):
    //   Change: remove "if (upload.activeDtcs != null)" in SampleRows.convert()
    //   → test_dtc_zero_rows_when_absent FAIL ✓ caught
    //     (a row is emitted even when activeDtcs is null; size assertion fails)
    //   Mutation tried: reverted before commit (T5.2).
    //
    // T5.2-M-EMPTY (empty list dropped):
    //   Change: guard "if (!upload.activeDtcs.codes.isEmpty()) dtcRows.add(...)"
    //   → test_dtc_empty_code_list_kept FAIL ✓ caught
    //     (no row written for empty-codes snapshot; size assertion fails)
    //   Mutation tried: reverted before commit (T5.2).
    //
    // T5.2-M-CODE (a code changed):
    //   Change: codes.stream().map(String::toUpperCase)... in dtcRow()
    //   → test_dtc_one_row_per_upload_with_dtc_data FAIL ✓ caught
    //     (uppercased codes != expected codes; list assertion fails)
    //   Mutation tried: reverted before commit (T5.2).
    //
    // T5.2-M-PART (partition on received_time):
    //   Change: row.setField(2, ts(upload.receivedTimeMs)) in dtcRow()
    //   → test_dtc_implausible_snapshot_time_to_errors FAIL ✓ caught
    //     (plausibility checks receivedMs vs receivedMs → always PLAUSIBLE;
    //      implausible snapshot never fails; errorRows.size()==0 not 1; FAIL ✓)
    //   Mutation tried: reverted before commit (T5.2).

    /** Build a minimal DecodedUpload with only the activeDtcs field set. */
    private static DecodedUpload dtcOnly(long receivedMs, ActiveDtcs dtcs) {
        return new DecodedUpload(
                "vehicle-1", "VIN001", receivedMs, receivedMs, 1L,
                "decoder@abc", "campaign@def", "sha256abc", null,
                Collections.emptyList(), dtcs);
    }

    @Test
    void test_dtc_one_row_per_upload_with_dtc_data() {
        // activeDtcs non-null, plausible (1 s before received).
        // Mixed-case + duplicate codes: "p0171" (lower), "P0300" (upper), "P0300" (dup).
        // This combination exercises the toUpperCase mutant (lower "p0171" would become
        // "P0171") AND the de-duplicate mutant (dup "P0300" would be removed → size 2 ≠ 3).
        final long receivedMs  = RECV_MS;
        final long snapshotMs  = receivedMs - 1_000L;
        // T5.2-M-CODE note: the previous version used all-uppercase codes ("P0171","P0300")
        // so a toUpperCase mutant would have left codes unchanged and NOT been caught here.
        // Now uses mixed-case + duplicate so both mutants are genuinely caught.
        List<String> codes = Arrays.asList("p0171", "P0300", "P0300");
        ActiveDtcs dtcs = new ActiveDtcs(snapshotMs, codes);

        SampleRows.Result result = wideRows.convert(dtcOnly(receivedMs, dtcs), NO_OP);

        // Mutation T5.2-M-NULL: null guard removed → dtcRows would be 1 even for null input;
        // but this test verifies the non-null case → 1 row ✓.
        assertEquals(1, result.dtcRows.size(),
                "T5.2: exactly one DTC row for non-null, plausible activeDtcs");
        assertEquals(0, result.errorRows.size(), "no error rows for plausible DTC snapshot");
        assertEquals(0, result.signalRows.size(), "no signal rows — upload has no samples");

        GenericRowData row = result.dtcRows.get(0);
        assertEquals(StringData.fromString("vehicle-1"),  row.getString(0), "vehicle_id");
        assertEquals(StringData.fromString("VIN001"),     row.getString(1), "vin");
        assertEquals(snapshotMs, row.getTimestamp(2, 3).getMillisecond(),   "snapshot_time");
        assertEquals(receivedMs, row.getTimestamp(3, 3).getMillisecond(),   "received_time");
        // Mutation T5.2-M-CODE (toUpperCase): "p0171" → "P0171" → arr.getString(0) ≠ "p0171" → FAIL ✓
        // Mutation T5.2-M-DEDUP (deduplicate): 3 codes → 2 codes → size ≠ 3 → FAIL ✓
        Object codesField = row.getArray(4);
        assertNotNull(codesField, "active_dtc_codes must not be null");
        org.apache.flink.table.data.ArrayData arr =
                (org.apache.flink.table.data.ArrayData) codesField;
        assertEquals(3, arr.size(), "three codes (p0171, P0300, P0300 — duplicate kept)");
        assertEquals("p0171", arr.getString(0).toString(),
                "first code must be lowercase as sent (toUpperCase mutant → 'P0171' → FAIL ✓)");
        assertEquals("P0300", arr.getString(1).toString(), "second code");
        assertEquals("P0300", arr.getString(2).toString(),
                "third code is duplicate of second — must be kept (dedup mutant removes it → FAIL ✓)");
        assertEquals(StringData.fromString("campaign"),  row.getString(6), "campaign_name");
        assertEquals(StringData.fromString(SampleRows.WRITER_VERSION), row.getString(8));
    }

    @Test
    void test_dtc_zero_rows_when_absent() {
        // activeDtcs == null → no DTC row (Mutation T5.2-M-NULL catches null guard removal)
        SampleRows.Result result = wideRows.convert(dtcOnly(RECV_MS, null), NO_OP);
        // Mutation T5.2-M-NULL: removing null guard → dtcRows.size()==1 → FAIL ✓ caught
        assertEquals(0, result.dtcRows.size(),
                "T5.2: zero DTC rows when activeDtcs is null; "
                + "T5.2-M-NULL: removing null guard emits a row → FAIL ✓ caught");
        assertEquals(0, result.errorRows.size(), "no error rows for null activeDtcs");
    }

    @Test
    void test_dtc_empty_code_list_kept() {
        // activeDtcs with empty codes → still one row (codes NOT dropped)
        final long snapshotMs = RECV_MS - 100L;
        ActiveDtcs emptyDtcs = new ActiveDtcs(snapshotMs, Collections.emptyList());
        SampleRows.Result result = wideRows.convert(dtcOnly(RECV_MS, emptyDtcs), NO_OP);
        // Mutation T5.2-M-EMPTY: isEmpty() guard → dtcRows.size()==0 → FAIL ✓ caught
        assertEquals(1, result.dtcRows.size(),
                "T5.2: empty code list must still produce one DTC row; "
                + "T5.2-M-EMPTY: isEmpty() guard drops it → FAIL ✓ caught");
        GenericRowData row = result.dtcRows.get(0);
        org.apache.flink.table.data.ArrayData arr =
                (org.apache.flink.table.data.ArrayData) row.getArray(4);
        assertNotNull(arr, "active_dtc_codes array must not be null for empty list");
        assertEquals(0, arr.size(), "empty code list → zero-element array (not null)");
    }

    @Test
    void test_dtc_implausible_snapshot_time_to_errors() {
        // snapshotTime 100 days before received → older_than_max_ttl
        final long snapshotMs = RECV_MS - (100L * 24 * 3600 * 1000);
        ActiveDtcs oldDtcs = new ActiveDtcs(snapshotMs, Collections.singletonList("P1234"));
        SampleRows.Result result = narrowRows.convert(dtcOnly(RECV_MS, oldDtcs), NO_OP);
        assertEquals(0, result.dtcRows.size(),
                "T5.2: implausible snapshotTime must NOT write a DTC row");
        // Mutation T5.2-M-PART: comparing receivedMs vs receivedMs → always PLAUSIBLE →
        // no error row → assertEquals(1, 0) FAIL ✓ caught
        assertEquals(1, result.errorRows.size(),
                "T5.2: implausible snapshotTime must route to sample_errors (same as 2b); "
                + "T5.2-M-PART: ts(receivedMs) makes check trivially PLAUSIBLE → 0 errors → FAIL ✓");
        GenericRowData errRow = result.errorRows.get(0);
        String reason = errRow.getString(14).toString();
        assertTrue(reason.contains("older_than_max_ttl") || reason.contains("ahead_of_arrival"),
                "error_reason must be a plausibility reason: " + reason);
    }

    /**
     * Review g3d4a W6 (spec 2026-12-07 D8): the build that converts to VSS 6.1 units at ingest stamps 1.1.0, so the
     * lake rewrite can tell its rows from 1.0.0's old-unit rows. Mutant: WRITER_VERSION back to "1.0.0" -> fails.
     */
    @Test
    void writerVersionMarksTheVss61IngestConversionBuild() {
        assertEquals("1.1.0", SampleRows.WRITER_VERSION);
    }
}
