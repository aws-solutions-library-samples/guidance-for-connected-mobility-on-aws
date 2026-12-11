package com.cms.fwedecode;

import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.CapturedSignal;
import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.DtcData;
import com.amazonaws.iot.autobahn.schemas.VehicleDataOuterClass.VehicleData;
import org.junit.jupiter.api.Test;

import java.util.Base64;
import java.util.Collections;
import java.util.List;

import static org.junit.jupiter.api.Assertions.*;

/**
 * Tests for {@link DecodedUpload#activeDtcs} population (T5.1).
 *
 * <p>Mutation log (spec T5.1 / testing.md § "Mutation testing at the green boundary"):
 *
 * <pre>
 * MUTANT-DTC-CASE (upper-case codes on the way in):
 *   Change: dtc.getActiveDtcCodesList() → dtc.getActiveDtcCodesList().stream()
 *           .map(String::toUpperCase).collect(...)
 *   → test_dtc_codes_exact_strings FAIL ✓ caught ("p0171b" vs "P0171B")
 * </pre>
 *
 * <pre>
 * MUTANT-DTC-EMPTY-TO-NULL (return null when codes list is empty):
 *   Change: return new ActiveDtcs(...) → if (codes.isEmpty()) return null; else ...
 *   → test_dtc_zero_codes_non_null_empty_list FAIL ✓ caught (assertNotNull fails)
 * </pre>
 *
 * <pre>
 * MUTANT-DTC-IGNORE-RELATIVE (ignore relative_time_ms, use collectionEventTimeMs only):
 *   Change: snapshotTimeMs = collectionEventTimeMs + dtc.getRelativeTimeMs()
 *        to: snapshotTimeMs = collectionEventTimeMs
 *   → test_dtc_snapshot_time_uses_relative_time_ms FAIL ✓ caught
 *   → test_dtc_negative_relative_time_ms FAIL ✓ caught
 * </pre>
 *
 * <pre>
 * MUTANT-DTC-REVERSE-ORDER (reverse codes list before wrapping):
 *   Change: new ArrayList<>(dtc.getActiveDtcCodesList())
 *        to: (reverse it) Collections.reverse(list); ...
 *   → test_dtc_codes_exact_strings FAIL ✓ caught ("p0562" before "P0171B" vs after)
 * </pre>
 *
 * <p>spec: 2026-12-02-fwe-edge-interfaces T5.1
 */
class ActiveDtcsDecoderTest {

    private static final FweUploadDecoder NOOP =
            new FweUploadDecoder(new NoopSignalNameResolver(), vin -> vin);

    // ── Build helpers (reuse FweUploadDecoderTest.buildIotJson pattern) ──────

    private static String iotJson(VehicleData vd) throws Exception {
        byte[] proto = vd.toByteArray();
        String b64 = Base64.getEncoder().encodeToString(proto);
        return "{\"vehicleId\":\"TESTVIN\",\"ts\":9000,\"data\":\"" + b64 + "\"}";
    }

    private static VehicleData.Builder baseVehicleData() {
        return VehicleData.newBuilder()
                .setDecoderSyncId("manifest@test")
                .setCollectionEventTimeMsEpoch(1_000_000L)
                .addCapturedSignals(CapturedSignal.newBuilder()
                        .setSignalId(1).setDoubleValue(0.0).setRelativeTimeMs(0));
    }

    // ── MUST 1a: null when no dtc_data ───────────────────────────────────────

    @Test
    void test_no_dtc_data_gives_null_activeDtcs() throws Exception {
        // VehicleData with no DtcData proto field set at all.
        VehicleData vd = baseVehicleData().build();
        DecodedUpload u = NOOP.decode(iotJson(vd));

        assertNull(u.failureReason, "Decode must succeed: " + u.failureReason);
        assertNull(u.activeDtcs,
                "activeDtcs must be null when VehicleData has no dtc_data field. "
                + "MUTANT-DTC-EMPTY-TO-NULL would not affect this case, but "
                + "any implementation that always creates an ActiveDtcs would fail here.");
    }

    // ── MUST 1b: snapshotTimeMs = collectionEventTimeMs + relative_time_ms ──

    @Test
    void test_dtc_snapshot_time_uses_relative_time_ms() throws Exception {
        // relative_time_ms = +500 → snapshotTimeMs = 1_000_000 + 500 = 1_000_500
        VehicleData vd = baseVehicleData()
                .setDtcData(DtcData.newBuilder()
                        .setRelativeTimeMs(500L)
                        .addActiveDtcCodes("P0300"))
                .build();
        DecodedUpload u = NOOP.decode(iotJson(vd));

        assertNull(u.failureReason);
        assertNotNull(u.activeDtcs);
        assertEquals(1_000_500L, u.activeDtcs.snapshotTimeMs,
                "snapshotTimeMs must be collectionEventTimeMs(1_000_000) + relative_time_ms(500). "
                + "MUTANT-DTC-IGNORE-RELATIVE would produce 1_000_000.");
    }

    @Test
    void test_dtc_negative_relative_time_ms() throws Exception {
        // relative_time_ms = -2500 → snapshotTimeMs = 1_000_000 + (-2500) = 997_500
        VehicleData vd = baseVehicleData()
                .setDtcData(DtcData.newBuilder()
                        .setRelativeTimeMs(-2500L)
                        .addActiveDtcCodes("P0562"))
                .build();
        DecodedUpload u = NOOP.decode(iotJson(vd));

        assertNull(u.failureReason);
        assertNotNull(u.activeDtcs);
        assertEquals(997_500L, u.activeDtcs.snapshotTimeMs,
                "Negative relative_time_ms must be applied: 1_000_000 + (-2500) = 997_500. "
                + "MUTANT-DTC-IGNORE-RELATIVE would produce 1_000_000.");
    }

    // ── MUST 1c: codes exactly as sent (order, case, duplicates) ─────────────

    @Test
    void test_dtc_codes_exact_strings() throws Exception {
        // Mixed-case codes, specific order, one duplicate — all must be preserved.
        VehicleData vd = baseVehicleData()
                .setDtcData(DtcData.newBuilder()
                        .setRelativeTimeMs(0L)
                        .addActiveDtcCodes("p0171b")   // lowercase
                        .addActiveDtcCodes("P0562")    // uppercase
                        .addActiveDtcCodes("p0171b")   // duplicate of first
                        .addActiveDtcCodes("C1234"))   // non-P code
                .build();
        DecodedUpload u = NOOP.decode(iotJson(vd));

        assertNull(u.failureReason);
        assertNotNull(u.activeDtcs);
        List<String> codes = u.activeDtcs.codes;
        assertEquals(4, codes.size(), "All 4 codes including duplicate must be present. "
                + "MUTANT-DTC-REVERSE-ORDER would still have size 4 but different order.");
        assertEquals("p0171b", codes.get(0),
                "First code must be lowercase as sent. MUTANT-DTC-CASE would upper-case it.");
        assertEquals("P0562",  codes.get(1));
        assertEquals("p0171b", codes.get(2),
                "Duplicate must be kept at index 2.");
        assertEquals("C1234",  codes.get(3),
                "Non-P code at index 3; MUTANT-DTC-REVERSE-ORDER would put it at index 0.");
    }

    // ── MUST 1d: immutability ─────────────────────────────────────────────────

    @Test
    void test_activeDtcs_codes_list_is_unmodifiable() throws Exception {
        VehicleData vd = baseVehicleData()
                .setDtcData(DtcData.newBuilder()
                        .setRelativeTimeMs(0L)
                        .addActiveDtcCodes("P0300"))
                .build();
        DecodedUpload u = NOOP.decode(iotJson(vd));

        assertNull(u.failureReason);
        assertNotNull(u.activeDtcs);
        assertThrows(UnsupportedOperationException.class,
                () -> u.activeDtcs.codes.add("INJECTED"),
                "codes must be unmodifiable");
    }

    // ── MUST 2: zero codes → non-null with empty list ─────────────────────────

    @Test
    void test_dtc_zero_codes_non_null_empty_list() throws Exception {
        // DtcData is present but has no active_dtc_codes entries.
        VehicleData vd = baseVehicleData()
                .setDtcData(DtcData.newBuilder().setRelativeTimeMs(100L))
                .build();
        DecodedUpload u = NOOP.decode(iotJson(vd));

        assertNull(u.failureReason);
        // MUST: non-null, distinct from absent (which is null).
        // MUTANT-DTC-EMPTY-TO-NULL would return null here — this assertion catches it.
        assertNotNull(u.activeDtcs,
                "activeDtcs must be NON-NULL when dtc_data is present but has zero codes. "
                + "MUTANT-DTC-EMPTY-TO-NULL would return null — caught here.");
        assertTrue(u.activeDtcs.codes.isEmpty(),
                "codes must be empty (not null) for a DtcData with zero codes.");
        assertEquals(1_000_100L, u.activeDtcs.snapshotTimeMs,
                "snapshotTimeMs must still use relative_time_ms even with zero codes.");
    }

    // ── MUST 3: old 10-arg constructor still compiles and works ──────────────

    @Test
    void test_legacy_constructor_gives_null_activeDtcs() {
        // The 10-arg constructor used by existing callers must compile and pass null.
        DecodedUpload u = new DecodedUpload(
                "vehicleId", "VIN", 1000L, 2000L, 3L,
                "dm@h", "camp@h", "sha", null,
                Collections.emptyList());
        assertNull(u.activeDtcs,
                "10-arg legacy constructor must produce null activeDtcs.");
        assertEquals("vehicleId", u.vehicleId);
        assertEquals("VIN", u.vin);
    }

    // ── MUST 4: existing decoder output for uploads without dtc_data unchanged ─

    @Test
    void test_upload_without_dtc_field_produces_same_samples() throws Exception {
        // Build an upload that resembles the real golden fixture (no DtcData).
        // The important invariant: activeDtcs is null, samples are populated normally.
        VehicleData vd = VehicleData.newBuilder()
                .setDecoderSyncId("manifest@abc")
                .setCampaignSyncId("camp@xyz")
                .setCollectionEventTimeMsEpoch(5_000_000L)
                .addCapturedSignals(CapturedSignal.newBuilder()
                        .setSignalId(10).setDoubleValue(55.0).setRelativeTimeMs(100))
                .addCapturedSignals(CapturedSignal.newBuilder()
                        .setSignalId(11).setDoubleValue(60.0).setRelativeTimeMs(-50))
                .build();
        DecodedUpload u = NOOP.decode(iotJson(vd));

        assertNull(u.failureReason);
        assertNull(u.activeDtcs, "No dtc_data → activeDtcs must be null");
        assertEquals(2, u.samples.size());
        assertEquals(5_000_100L, u.samples.get(0).sampleTimeMs);
        assertEquals(4_999_950L, u.samples.get(1).sampleTimeMs);
    }

    // ── Distinct: null vs empty list ──────────────────────────────────────────

    @Test
    void test_null_activeDtcs_vs_empty_codes_are_distinct() throws Exception {
        // absent dtc_data → null; present with zero codes → non-null + empty list
        VehicleData absent = baseVehicleData().build();
        VehicleData zeroCodes = baseVehicleData()
                .setDtcData(DtcData.newBuilder().setRelativeTimeMs(0L))
                .build();

        DecodedUpload uAbsent = NOOP.decode(iotJson(absent));
        DecodedUpload uZero   = NOOP.decode(iotJson(zeroCodes));

        assertNull(uAbsent.activeDtcs, "Absent dtc_data must produce null activeDtcs");
        assertNotNull(uZero.activeDtcs, "Present dtc_data with 0 codes must be non-null");
        assertTrue(uZero.activeDtcs.codes.isEmpty());
    }
}
