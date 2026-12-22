package com.cms.fwelakewriter;

import com.cms.fwedecode.ActiveDtcs;
import com.cms.fwedecode.DecodedUpload;
import com.esotericsoftware.kryo.Kryo;
import com.esotericsoftware.kryo.io.Input;
import com.esotericsoftware.kryo.io.Output;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;

import java.io.ByteArrayOutputStream;
import java.util.Arrays;
import java.util.Collections;
import java.util.List;

import static org.junit.jupiter.api.Assertions.*;

/**
 * Kryo round-trip tests for {@link DecodedUploadKryoSerializer}.
 *
 * <p>These tests validate that {@link DecodedUpload#activeDtcs} survives Kryo
 * serialization correctly, covering:
 * <ul>
 *   <li>null activeDtcs round-trips to null</li>
 *   <li>empty codes list round-trips to a non-null empty list</li>
 *   <li>mixed-case + duplicate codes come back byte-exact and in order</li>
 *   <li>negative and positive snapshotTimeMs values are preserved exactly</li>
 * </ul>
 *
 * <p>spec: 2026-12-02-fwe-edge-interfaces T5.2 (Kryo path for the keyBy shuffle)
 *
 * <p>Mutation log (testing.md § "Mutation testing at the green boundary"):
 * <pre>
 * M-KRYO-NULL (write null activeDtcs as present — omit the boolean false guard):
 *   Change: always write "true" for hasDtcs, even when u.activeDtcs == null,
 *           then read back snapshotTimeMs=0 and codes=[].
 *   → test_kryo_null_activeDtcs_round_trips_to_null FAIL ✓ caught
 *     (round-trip produces an empty ActiveDtcs instead of null; assertNull fails)
 *   Mutation tried: reverted before commit (G5F.4).
 *
 * M-KRYO-EMPTY (write empty list as absent — treat isEmpty as null):
 *   Change: in write(), if codes.isEmpty() write false (absent) instead of true+0.
 *   → test_kryo_empty_codes_round_trips_to_non_null_empty FAIL ✓ caught
 *     (round-trip produces null instead of non-null empty list; assertNotNull fails)
 *   Mutation tried: reverted before commit (G5F.4).
 *
 * M-KRYO-CASE (toUpperCase codes on write):
 *   Change: in write(), output.writeString(code.toUpperCase()) for each code.
 *   → test_kryo_mixed_case_codes_round_trip_exact FAIL ✓ caught
 *     ("p0171" written as "P0171" → round-trip yields "P0171" ≠ "p0171"; assertEquals fails)
 *   Mutation tried: reverted before commit (G5F.4).
 *
 * M-KRYO-DEDUP (deduplicate codes on write):
 *   Change: in write(), use a LinkedHashSet to deduplicate before writing.
 *   → test_kryo_mixed_case_codes_round_trip_exact FAIL ✓ caught
 *     (3 codes deduplicated to 2 → size ≠ 3; assertEquals(3, codes.size()) fails)
 *   Mutation tried: reverted before commit (G5F.4).
 * </pre>
 */
class DecodedUploadKryoSerializerTest {

    private Kryo kryo;
    private DecodedUploadKryoSerializer serializer;

    @BeforeEach
    void setUp() {
        kryo = new Kryo();
        serializer = new DecodedUploadKryoSerializer();
        kryo.register(DecodedUpload.class, serializer);
        kryo.register(com.cms.fwedecode.Sample.class, new SampleKryoSerializer());
    }

    // ── Round-trip helper ──────────────────────────────────────────────────────

    private DecodedUpload roundTrip(DecodedUpload u) {
        ByteArrayOutputStream baos = new ByteArrayOutputStream();
        Output out = new Output(baos);
        serializer.write(kryo, out, u);
        out.flush();
        Input in = new Input(baos.toByteArray());
        return serializer.read(kryo, in, DecodedUpload.class);
    }

    /** Build a minimal DecodedUpload with the given activeDtcs. */
    private static DecodedUpload upload(ActiveDtcs dtcs) {
        return new DecodedUpload(
                "vehicle-kryo", "VINTEST", 5_000_000L, 4_900_000L, 42L,
                "dm@abc", "camp@xyz", "sha256test", null,
                Collections.emptyList(), dtcs);
    }

    // ── MUST 1: null activeDtcs round-trips to null ────────────────────────────

    /**
     * Mutation M-KRYO-NULL: omitting the boolean false guard makes the reader interpret
     * "no dtcs" as "empty dtcs" and returns a non-null ActiveDtcs.
     */
    @Test
    void test_kryo_null_activeDtcs_round_trips_to_null() {
        DecodedUpload orig = upload(null /* activeDtcs */);
        DecodedUpload result = roundTrip(orig);

        // M-KRYO-NULL: without the false guard, read() would create an ActiveDtcs with
        // snapshotTimeMs=0 and codes=[]; assertNull(result.activeDtcs) would fail ✓ caught.
        assertNull(result.activeDtcs,
                "M-KRYO-NULL: null activeDtcs must round-trip to null, not an empty ActiveDtcs. "
                + "Omitting the hasDtcs=false write causes read() to produce a non-null value.");
        assertEquals("vehicle-kryo", result.vehicleId);
        assertEquals("VINTEST",      result.vin);
    }

    // ── MUST 2: empty codes list round-trips to non-null empty list ────────────

    /**
     * Mutation M-KRYO-EMPTY: treating isEmpty() as null on write causes read() to return null
     * instead of a non-null empty ActiveDtcs.
     */
    @Test
    void test_kryo_empty_codes_round_trips_to_non_null_empty() {
        ActiveDtcs emptyDtcs = new ActiveDtcs(1_234_567L, Collections.emptyList());
        DecodedUpload orig = upload(emptyDtcs);
        DecodedUpload result = roundTrip(orig);

        // M-KRYO-EMPTY: if write() treats isEmpty as absent, read() returns null;
        // assertNotNull catches it ✓.
        assertNotNull(result.activeDtcs,
                "M-KRYO-EMPTY: empty codes list must round-trip to a non-null ActiveDtcs "
                + "(distinct from absent/null). Treating isEmpty as absent fails here.");
        // M-KRYO-EMPTY: if treated as absent, codesSize would not be read → codes is null ✓.
        assertNotNull(result.activeDtcs.codes, "codes list must not be null for empty list");
        assertEquals(0, result.activeDtcs.codes.size(),
                "empty list must remain empty after round-trip");
        assertEquals(1_234_567L, result.activeDtcs.snapshotTimeMs,
                "snapshotTimeMs must be preserved for empty-codes case");
    }

    // ── MUST 3: mixed-case + duplicate codes round-trip byte-exact ────────────

    /**
     * Mutation M-KRYO-CASE: toUpperCase on write causes "p0171" → "P0171";
     * assertEquals("p0171", ...) fails ✓.
     * Mutation M-KRYO-DEDUP: deduplication on write gives size 2 instead of 3;
     * assertEquals(3, codes.size()) fails ✓.
     */
    @Test
    void test_kryo_mixed_case_codes_round_trip_exact() {
        List<String> originalCodes = Arrays.asList("p0171", "P0300", "P0300");
        ActiveDtcs dtcs = new ActiveDtcs(9_000_000L, originalCodes);
        DecodedUpload orig = upload(dtcs);
        DecodedUpload result = roundTrip(orig);

        assertNotNull(result.activeDtcs, "activeDtcs must survive round-trip");
        List<String> codes = result.activeDtcs.codes;

        // M-KRYO-DEDUP: deduplicated → size=2 → assertEquals(3,...) FAIL ✓ caught.
        assertEquals(3, codes.size(),
                "M-KRYO-DEDUP: all 3 codes (including duplicate P0300) must survive; "
                + "deduplication on write gives size=2 → FAIL ✓");
        // M-KRYO-CASE: toUpperCase → codes.get(0)="P0171" ≠ "p0171" → FAIL ✓ caught.
        assertEquals("p0171", codes.get(0),
                "M-KRYO-CASE: lowercase code must remain lowercase; toUpperCase → 'P0171' → FAIL ✓");
        assertEquals("P0300", codes.get(1), "second code preserved");
        assertEquals("P0300", codes.get(2),
                "M-KRYO-DEDUP: duplicate third code must be present; dedup removes it → FAIL ✓");
        assertEquals(9_000_000L, result.activeDtcs.snapshotTimeMs);
    }

    // ── MUST 4a: negative snapshotTimeMs preserved ────────────────────────────

    @Test
    void test_kryo_negative_snapshotTimeMs_preserved() {
        long negativeMs = -500_000L;
        ActiveDtcs dtcs = new ActiveDtcs(negativeMs, Collections.singletonList("P0001"));
        DecodedUpload orig = upload(dtcs);
        DecodedUpload result = roundTrip(orig);

        assertNotNull(result.activeDtcs);
        assertEquals(negativeMs, result.activeDtcs.snapshotTimeMs,
                "negative snapshotTimeMs must be preserved exactly across Kryo round-trip");
        assertEquals("P0001", result.activeDtcs.codes.get(0));
    }

    // ── MUST 4b: positive snapshotTimeMs preserved ────────────────────────────

    @Test
    void test_kryo_positive_snapshotTimeMs_preserved() {
        long positiveMs = 1_796_152_390_383L;  // realistic recent epoch
        ActiveDtcs dtcs = new ActiveDtcs(positiveMs, Arrays.asList("p0171", "P0300", "P0300"));
        DecodedUpload orig = upload(dtcs);
        DecodedUpload result = roundTrip(orig);

        assertNotNull(result.activeDtcs);
        assertEquals(positiveMs, result.activeDtcs.snapshotTimeMs,
                "positive snapshotTimeMs must be preserved exactly across Kryo round-trip");
        assertEquals(3, result.activeDtcs.codes.size(),
                "all 3 codes preserved for positive snapshotTimeMs case");
        assertEquals("p0171", result.activeDtcs.codes.get(0));
        assertEquals("P0300", result.activeDtcs.codes.get(1));
        assertEquals("P0300", result.activeDtcs.codes.get(2));
    }
}
