// SPDX-License-Identifier: Apache-2.0
/*
 * Tests for StateTemplateSyncIds.
 *
 * Both Python and Java read the same vector file at:
 *   modules/flink/src/test/resources/state_template_sync_id_vectors.json
 *
 * Pinned: signals [2,1,1] + periodic 5000ms encode to wire bytes
 *   22 03 08 88 27 2a 02 01 02
 * and produce sync ID lks:periodic-5000@a9e3a54df501.
 *
 * Spec: .kiro/specs/2026-12-01-fwe-last-known-state § D2.
 */
package com.cms.telemetry;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.Test;

import java.io.InputStream;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;

import static org.junit.Assert.*;

public class StateTemplateSyncIdsTest {

    private static final ObjectMapper MAPPER = new ObjectMapper();

    private JsonNode loadVectors() throws Exception {
        try (InputStream is = getClass().getClassLoader()
                .getResourceAsStream("state_template_sync_id_vectors.json")) {
            assertNotNull("state_template_sync_id_vectors.json not found on classpath", is);
            return MAPPER.readTree(is);
        }
    }

    // ── Pinned wire-bytes test ───────────────────────────────────────────────

    @Test
    public void testPinnedEncodedBytes() throws Exception {
        // signals [2,1,1] + periodic 5000ms → 22 03 08 88 27 2a 02 01 02
        List<Integer> ids = StateTemplateSyncIds.normalizeSignalIds(Arrays.asList(2, 1, 1));
        byte[] b = StateTemplateSyncIds.encodeTemplateInfo(ids, 5000L);
        byte[] expected = new byte[]{
            (byte) 0x22, (byte) 0x03, (byte) 0x08, (byte) 0x88,
            (byte) 0x27, (byte) 0x2a, (byte) 0x02, (byte) 0x01, (byte) 0x02
        };
        assertArrayEquals(
            "pinned bytes for [2,1,1] + periodic 5000ms must equal 22 03 08 88 27 2a 02 01 02",
            expected, b);
    }

    @Test
    public void testPinnedSyncId() throws Exception {
        String result = StateTemplateSyncIds.syncId(
            "periodic-5000", Arrays.asList(2, 1, 1), 5000L);
        assertEquals("pinned sync_id mismatch",
            "lks:periodic-5000@a9e3a54df501", result);
    }

    // ── Vector file: sync ID cases ───────────────────────────────────────────

    @Test
    public void testSyncIdVectors() throws Exception {
        JsonNode vectors = loadVectors();
        JsonNode cases = vectors.get("syncIdCases");
        assertNotNull(cases);
        assertTrue("syncIdCases must be non-empty", cases.size() >= 10);

        for (JsonNode c : cases) {
            String name = c.get("name").asText();
            List<Integer> rawIds = jsonArrayToIntList(c.get("signalIds"));
            Long periodMs = extractPeriodMs(c.get("strategy"));
            String expectedSyncId = c.get("syncId").asText();
            String expectedHex = c.get("encodedHex").asText();
            List<Integer> expectedNormed = jsonArrayToIntList(c.get("normalizedIds"));

            // normalize
            List<Integer> normed = StateTemplateSyncIds.normalizeSignalIds(rawIds);
            assertEquals("[" + name + "] normalizedIds mismatch", expectedNormed, normed);

            // encode bytes
            byte[] b = StateTemplateSyncIds.encodeTemplateInfo(normed, periodMs);
            assertEquals("[" + name + "] encodedHex mismatch\n  expected: " + expectedHex +
                         "\n  got:      " + toHex(b),
                expectedHex, toHex(b));

            // sync_id
            String result = StateTemplateSyncIds.syncId(name, rawIds, periodMs);
            assertEquals("[" + name + "] syncId mismatch", expectedSyncId, result);
            assertTrue("[" + name + "] syncId must start with lks:",
                result.startsWith(StateTemplateSyncIds.SYNC_ID_PREFIX));
        }
    }

    // ── Vector file: parse cases ─────────────────────────────────────────────

    @Test
    public void testParseCases() throws Exception {
        JsonNode vectors = loadVectors();
        for (JsonNode c : vectors.get("parseCases")) {
            String input = c.get("input").asText();
            boolean expectedValid = c.get("valid").asBoolean();
            String[] result = StateTemplateSyncIds.parseSyncId(input);
            if (expectedValid) {
                assertNotNull("parseSyncId(" + input + ") should be valid, got null", result);
                assertEquals("name for " + input, c.get("name").asText(), result[0]);
                assertEquals("hash for " + input, c.get("hash").asText(), result[1]);
            } else {
                assertNull("parseSyncId(" + input + ") should be invalid, got " +
                    (result != null ? Arrays.toString(result) : "null"), result);
            }
        }
    }

    // ── Vector file: bad names ────────────────────────────────────────────────

    @Test
    public void testBadNames() throws Exception {
        JsonNode vectors = loadVectors();
        for (JsonNode c : vectors.get("badNames")) {
            String name = c.get("name").asText();
            String reason = c.get("reason").asText();
            String err = StateTemplateSyncIds.validateName(name);
            assertNotNull("validateName(" + name + ") should fail (" + reason + ")", err);
        }
    }

    // ── Normalize: de-duplication ─────────────────────────────────────────────

    @Test
    public void testNormalizeSortsAndDeduplicates() {
        List<Integer> result = StateTemplateSyncIds.normalizeSignalIds(
            Arrays.asList(5, 3, 1, 3, 2));
        assertEquals(Arrays.asList(1, 2, 3, 5), result);
    }

    @Test(expected = IllegalArgumentException.class)
    public void testNormalizeEmptyThrows() {
        StateTemplateSyncIds.normalizeSignalIds(new ArrayList<>());
    }

    // ── parseSyncId: direct tests ─────────────────────────────────────────────

    @Test
    public void testParseValid() {
        String[] result = StateTemplateSyncIds.parseSyncId("lks:my-template@a9e3a54df501");
        assertNotNull(result);
        assertEquals("my-template", result[0]);
        assertEquals("a9e3a54df501", result[1]);
    }

    @Test
    public void testParseRejectsTwoAtSigns() {
        // 'a@b' contains '@' which is not in the name charset → invalid
        String[] result = StateTemplateSyncIds.parseSyncId("lks:a@b@c0ffee111111");
        assertNull("name part 'a@b' contains '@', should be invalid", result);
    }

    @Test
    public void testParseMissingPrefix() {
        assertNull(StateTemplateSyncIds.parseSyncId("campaign:foo@a9e3a54df501"));
        assertNull(StateTemplateSyncIds.parseSyncId("foo@a9e3a54df501"));
    }

    @Test
    public void testParseBadHash() {
        assertNull(StateTemplateSyncIds.parseSyncId("lks:foo@abc"));           // too short
        assertNull(StateTemplateSyncIds.parseSyncId("lks:foo@ABC123abc123"));  // uppercase
        assertNull(StateTemplateSyncIds.parseSyncId("lks:foo@a9e3a54df5011")); // 13 chars
    }

    @Test
    public void testParseNoAtSeparator() {
        assertNull(StateTemplateSyncIds.parseSyncId("lks:foo"));
    }

    @Test
    public void testParseEmptyName() {
        assertNull(StateTemplateSyncIds.parseSyncId("lks:@a9e3a54df501"));
    }

    // ── sync_id properties ────────────────────────────────────────────────────

    @Test
    public void testSyncIdOnChangeDiffersFromPeriodic() {
        String sidOn = StateTemplateSyncIds.syncId("t", Arrays.asList(1), null);
        String sidPe = StateTemplateSyncIds.syncId("t", Arrays.asList(1), 5000L);
        assertNotEquals("on-change and periodic must differ", sidOn, sidPe);
    }

    @Test
    public void testSyncIdPeriodAffectsHash() {
        String sid1 = StateTemplateSyncIds.syncId("t", Arrays.asList(1), 1000L);
        String sid2 = StateTemplateSyncIds.syncId("t", Arrays.asList(1), 2000L);
        assertNotEquals("different periods must differ", sid1, sid2);
    }

    @Test
    public void testSyncIdSignalSetAffectsHash() {
        String sid1 = StateTemplateSyncIds.syncId("t", Arrays.asList(1), null);
        String sid2 = StateTemplateSyncIds.syncId("t", Arrays.asList(1, 2), null);
        assertNotEquals("different signal sets must differ", sid1, sid2);
    }

    // ── Helpers ──────────────────────────────────────────────────────────────

    private static List<Integer> jsonArrayToIntList(JsonNode arr) {
        List<Integer> list = new ArrayList<>();
        for (JsonNode n : arr) {
            list.add(n.intValue());
        }
        return list;
    }

    private static Long extractPeriodMs(JsonNode strategy) {
        if (strategy.has("periodic")) {
            return strategy.get("periodic").get("periodMs").asLong();
        }
        return null; // onChange
    }

    private static String toHex(byte[] b) {
        StringBuilder sb = new StringBuilder(b.length * 2);
        for (byte v : b) {
            sb.append(String.format("%02x", v & 0xFF));
        }
        return sb.toString();
    }

    @Test
    public void testSyncIdRefusesInvalidNameAndPeriod() {
        assertTrue(StateTemplateSyncIds.syncId("vehicle-status", Arrays.asList(1), 5000L).startsWith("lks:vehicle-status@"));
        for (String bad : new String[]{"a/b", "a@b", ""}) {
            try {
                StateTemplateSyncIds.syncId(bad, Arrays.asList(1), 5000L);
                fail("expected IllegalArgumentException for name " + bad);
            } catch (IllegalArgumentException expected) {
                // refused
            }
        }
        for (long badPeriod : new long[]{0L, 999L, 86_400_001L}) {
            try {
                StateTemplateSyncIds.syncId("vehicle-status", Arrays.asList(1), badPeriod);
                fail("expected IllegalArgumentException for period " + badPeriod);
            } catch (IllegalArgumentException expected) {
                // refused
            }
        }
    }
}
