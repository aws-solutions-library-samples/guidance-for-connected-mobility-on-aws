package com.cms.telemetry;

import com.amazonaws.iot.autobahn.schemas.DecoderManifestOuterClass.*;
import org.junit.Test;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Paths;

import static org.junit.Assert.*;

/**
 * Tests for CampaignSyncProcessor.parseManifest(byte[]) (FG2.1).
 *
 * <p>Covers:
 * <ul>
 *   <li>Bytes-level parse of the committed DecoderManifest.bin: 271 signal IDs
 *       (including 901-909 custom-decoding), sync_id = "cms-fleet-v3".
 *   <li>Returns null for an empty byte array (blank sync_id — unusable binary).
 *   <li>Returns null for a binary with a sync_id but no signals.
 * </ul>
 *
 * <p>Mutant M7: custom-decoding signals left out of the signal set — the 901-909
 * assertion fails because those IDs would be missing.
 */
public class CampaignSyncProcessorManifestTest {

    /** Path to the committed binary, relative to the modules/flink working directory. */
    private static final String MANIFEST_BIN =
            "../../deployment/fwe-config/DecoderManifest.bin";

    // ─────────────────────────────────────────────────────────────────────────
    // 1. Committed binary: 271 IDs, sync_id "cms-fleet-v3", 901-909 included
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void committedBinary_parsedCorrectly() throws Exception {
        byte[] bytes = readBin(MANIFEST_BIN);
        CampaignSyncProcessor.ManifestInfo info = CampaignSyncProcessor.parseManifest(bytes);

        assertNotNull("committed binary must parse to a non-null ManifestInfo", info);

        // sync_id: the versioned "cms-fleet-v3@<12 hex>" the generator writes (spec 2026-12-01 D1); checked by
        // shape, not by a fixed hash, so a new committed build (e.g. D10's version 2) doesn't break it.
        assertTrue("syncId must be cms-fleet-v3@<12 hex>, was " + info.syncId,
                info.syncId.matches("cms-fleet-v3@[0-9a-f]{12}"));
        assertEquals("baseName must equal cms-fleet-v3", "cms-fleet-v3", info.baseName);

        // Signal IDs: every CAN, OBD and custom-decoding ID in the binary, counted here independently.
        DecoderManifest dm = DecoderManifest.parseFrom(bytes);
        java.util.Set<Integer> expected = new java.util.HashSet<>();
        for (CANSignal s : dm.getCanSignalsList()) expected.add((int) s.getSignalId());
        for (OBDPIDSignal s : dm.getObdPidSignalsList()) expected.add((int) s.getSignalId());
        for (CustomDecodingSignal s : dm.getCustomDecodingSignalsList()) expected.add((int) s.getSignalId());
        assertEquals("signal ID set must equal the binary's IDs", expected, info.signalIds);
        assertTrue("the committed build has at least the 271 IDs of the first versioned build",
                info.signalIds.size() >= 271);

        // IDs 901-909 must be present (custom-decoding / UDS signals)
        // Mutant M7 guard: if custom-decoding signals are left out, 901-909 are missing.
        for (int id = 901; id <= 909; id++) {
            assertTrue("signal ID " + id + " must be in the manifest set",
                    info.signalIds.contains(id));
        }

        // bytes must equal what was read
        assertArrayEquals("bytes field must equal the input bytes", bytes, info.bytes);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 2. Empty binary → null (blank sync_id)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void emptyBinary_returnsNull() throws Exception {
        // An empty byte array parses to a DecoderManifest with a blank sync_id.
        // The method must return null so the sync is skipped rather than sending
        // zero schemes to every car (FWE would reject the empty manifest, but the
        // empty collection-schemes message would still stop collection).
        CampaignSyncProcessor.ManifestInfo info =
                CampaignSyncProcessor.parseManifest(new byte[0]);
        assertNull("empty binary must return null", info);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 3. Signal-free binary → null (no signals means every row gets
    //    MANIFEST_MISMATCH or FETCH_SIGNAL_UNDECODABLE)
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void signalFreeBinary_returnsNull() throws Exception {
        // A DecoderManifest with only a sync_id and no signals.
        byte[] bytes = DecoderManifest.newBuilder()
                .setSyncId("cms-fleet-v3@cafebabe0000")
                .build()
                .toByteArray();
        CampaignSyncProcessor.ManifestInfo info = CampaignSyncProcessor.parseManifest(bytes);
        assertNull("binary with no signals must return null", info);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 4. Blank sync_id with signals → null
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void blankSyncId_withSignals_returnsNull() throws Exception {
        // sync_id is left blank (empty string), even though signals are present.
        byte[] bytes = DecoderManifest.newBuilder()
                .setSyncId("")
                .addCanSignals(
                        com.amazonaws.iot.autobahn.schemas.DecoderManifestOuterClass.CANSignal
                                .newBuilder().setSignalId(1).build())
                .build()
                .toByteArray();
        CampaignSyncProcessor.ManifestInfo info = CampaignSyncProcessor.parseManifest(bytes);
        assertNull("binary with blank sync_id must return null", info);
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 5. Valid binary with one CAN signal → non-null, ID in set
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void validBinary_oneCanSignal_nonNull() throws Exception {
        byte[] bytes = DecoderManifest.newBuilder()
                .setSyncId("cms-test@aabbccddee11")
                .addCanSignals(
                        com.amazonaws.iot.autobahn.schemas.DecoderManifestOuterClass.CANSignal
                                .newBuilder().setSignalId(42).build())
                .build()
                .toByteArray();
        CampaignSyncProcessor.ManifestInfo info = CampaignSyncProcessor.parseManifest(bytes);
        assertNotNull(info);
        assertEquals("cms-test@aabbccddee11", info.syncId);
        assertEquals("cms-test", info.baseName);
        assertEquals(1, info.signalIds.size());
        assertTrue(info.signalIds.contains(42));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 6. T5.1b — STRING CAN signal is in stringSignalIds (and signalIds)
    //    MUTANT M-str: if stringSignalIds is left empty, this assertion fails ✓
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void stringCanSignal_inStringSignalIds() throws Exception {
        // CAN signal 55 is STRING; CAN signal 56 is FLOAT64 (default)
        byte[] bytes = DecoderManifest.newBuilder()
                .setSyncId("cms-test@aabbccddee11")
                .addCanSignals(
                        com.amazonaws.iot.autobahn.schemas.DecoderManifestOuterClass.CANSignal
                                .newBuilder().setSignalId(55)
                                .setPrimitiveType(PrimitiveType.STRING)
                                .build())
                .addCanSignals(
                        com.amazonaws.iot.autobahn.schemas.DecoderManifestOuterClass.CANSignal
                                .newBuilder().setSignalId(56).build())
                .build()
                .toByteArray();
        CampaignSyncProcessor.ManifestInfo info = CampaignSyncProcessor.parseManifest(bytes);
        assertNotNull(info);
        // Both signals must be in signalIds
        assertTrue("STRING signal must be in signalIds",     info.signalIds.contains(55));
        assertTrue("non-STRING signal must be in signalIds", info.signalIds.contains(56));
        // Only the STRING signal must be in stringSignalIds
        // M-str MUTANT catch: if stringSignalIds is empty → assertion below fails ✓
        assertTrue("STRING signal must be in stringSignalIds",  info.stringSignalIds.contains(55));
        assertFalse("FLOAT64 signal must NOT be in stringSignalIds", info.stringSignalIds.contains(56));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 7. T5.1b — STRING OBD signal is in stringSignalIds
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void stringOBDSignal_inStringSignalIds() throws Exception {
        byte[] bytes = DecoderManifest.newBuilder()
                .setSyncId("cms-obd@aabbccddeeff")
                .addObdPidSignals(
                        com.amazonaws.iot.autobahn.schemas.DecoderManifestOuterClass.OBDPIDSignal
                                .newBuilder().setSignalId(77)
                                .setPrimitiveType(PrimitiveType.STRING)
                                .build())
                .build()
                .toByteArray();
        CampaignSyncProcessor.ManifestInfo info = CampaignSyncProcessor.parseManifest(bytes);
        assertNotNull(info);
        assertTrue("OBD STRING signal must be in stringSignalIds", info.stringSignalIds.contains(77));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 8. T5.1b — STRING CustomDecoding signal is in stringSignalIds
    // ─────────────────────────────────────────────────────────────────────────

    @Test
    public void stringCustomDecodingSignal_inStringSignalIds() throws Exception {
        byte[] bytes = DecoderManifest.newBuilder()
                .setSyncId("cms-cd@aabbccddeeff")
                .addCustomDecodingSignals(
                        com.amazonaws.iot.autobahn.schemas.DecoderManifestOuterClass.CustomDecodingSignal
                                .newBuilder().setSignalId(99)
                                .setPrimitiveType(PrimitiveType.STRING)
                                .build())
                .build()
                .toByteArray();
        CampaignSyncProcessor.ManifestInfo info = CampaignSyncProcessor.parseManifest(bytes);
        assertNotNull(info);
        assertTrue("CustomDecoding STRING signal must be in stringSignalIds",
                info.stringSignalIds.contains(99));
    }

    // ─────────────────────────────────────────────────────────────────────────
    // 9. T5.1b — stringSignalIds is unmodifiable
    // ─────────────────────────────────────────────────────────────────────────

    @Test(expected = UnsupportedOperationException.class)
    public void stringSignalIds_isUnmodifiable() throws Exception {
        byte[] bytes = DecoderManifest.newBuilder()
                .setSyncId("cms-test@aabb")
                .addCanSignals(
                        com.amazonaws.iot.autobahn.schemas.DecoderManifestOuterClass.CANSignal
                                .newBuilder().setSignalId(1)
                                .setPrimitiveType(PrimitiveType.STRING)
                                .build())
                .build()
                .toByteArray();
        CampaignSyncProcessor.ManifestInfo info = CampaignSyncProcessor.parseManifest(bytes);
        assertNotNull(info);
        info.stringSignalIds.add(999); // must throw
    }

    // ─────────────────────────────────────────────────────────────────────────
    // Helpers
    // ─────────────────────────────────────────────────────────────────────────

    private static byte[] readBin(String path) throws IOException {
        return Files.readAllBytes(Paths.get(path));
    }
}
