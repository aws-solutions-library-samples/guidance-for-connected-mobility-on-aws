// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertArrayEquals;
import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

import java.io.IOException;
import java.io.InputStream;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.List;

import org.junit.Assume;
import org.junit.BeforeClass;
import org.junit.Test;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.google.protobuf.ByteString;
import com.meridian.ota.v1.MerkleProof;
import com.meridian.ota.v1.MerkleSide;
import com.meridian.ota.v1.MerkleStep;

/**
 * Pins {@link OtaMerkle} to the vectors shared with {@code services/ota/merkle.py} (SDV OTA v1a D28 encoding). The
 * resource {@code ota/merkle_vectors.json} is a byte-for-byte copy of the Python fixture.
 */
public class OtaMerkleTest {

    private static final String RESOURCE = "/ota/merkle_vectors.json";
    private static final Path PYTHON_FIXTURE = Paths.get("../../services/ota/tests/fixtures/merkle_vectors.json");

    private static byte[] raw;
    private static JsonNode vectors;

    @BeforeClass
    public static void load() throws IOException {
        try (InputStream in = OtaMerkleTest.class.getResourceAsStream(RESOURCE)) {
            if (in == null) {
                throw new IllegalStateException("missing test resource " + RESOURCE);
            }
            raw = in.readAllBytes();
        }
        vectors = new ObjectMapper().readTree(raw);
    }

    @Test
    public void copyMatchesPythonFixtureByteForByte() throws Exception {
        Assume.assumeTrue("Python fixture not found at " + PYTHON_FIXTURE.toAbsolutePath() + "; skipping copy pin",
                Files.isRegularFile(PYTHON_FIXTURE));
        assertEquals("ota/merkle_vectors.json drifted from services/ota/tests/fixtures/merkle_vectors.json",
                hex(sha256(Files.readAllBytes(PYTHON_FIXTURE))), hex(sha256(raw)));
    }

    @Test
    public void vectorsArePresent() {
        assertEquals(5, vectors.get("sets").size());
        assertEquals(7, vectors.get("negative").size());
        assertEquals(1, vectors.get("boundary").size());
        assertEquals(32, OtaMerkle.MAX_PROOF_STEPS);
    }

    @Test
    public void rootsMatchVectors() {
        for (JsonNode set : vectors.get("sets")) {
            assertEquals("root of " + set.get("vins"), set.get("root").asText(), hex(OtaMerkle.root(vins(set))));
        }
    }

    @Test
    public void proofsMatchVectorsAndVerify() {
        for (JsonNode set : vectors.get("sets")) {
            List<String> vins = vins(set);
            byte[] root = unhex(set.get("root").asText());
            assertEquals(vins.size(), set.get("proofs").size());
            for (JsonNode p : set.get("proofs")) {
                String vin = p.get("vin").asText();
                MerkleProof expected = proof(p.get("steps"));
                MerkleProof actual = OtaMerkle.proof(vins, vin);
                assertEquals("proof of " + vin, expected, actual);
                assertTrue("verify " + vin, OtaMerkle.verify(vin, actual, root));
            }
        }
    }

    @Test
    public void inputOrderAndDuplicatesDoNotChangeTheRoot() {
        for (JsonNode set : vectors.get("sets")) {
            List<String> vins = new ArrayList<>(vins(set));
            Collections.reverse(vins);
            vins.addAll(vins(set));
            assertEquals(set.get("root").asText(), hex(OtaMerkle.root(vins)));
        }
    }

    @Test
    public void negativeVectorsDoNotVerify() {
        for (JsonNode n : vectors.get("negative")) {
            assertFalse("negative vector " + n.get("case").asText() + " verified",
                    OtaMerkle.verify(n.get("vin").asText(), proof(n.get("steps")), unhex(n.get("root").asText())));
        }
    }

    @Test
    public void thirtyTwoStepBoundaryVerifies() {
        JsonNode b = vectors.get("boundary").get(0);
        MerkleProof proof = proof(b.get("steps"));
        assertEquals(32, proof.getStepsCount());
        assertTrue(OtaMerkle.verify(b.get("vin").asText(), proof, unhex(b.get("root").asText())));
    }

    @Test
    public void nonMemberProofIsRefused() {
        List<String> vins = vins(vectors.get("sets").get(3));
        try {
            OtaMerkle.proof(vins, "MER00000000000999");
            fail("proof of a non-member must throw");
        } catch (IllegalArgumentException expected) {
            // refused
        }
        try {
            OtaMerkle.proof(vins, null);
            fail("proof of a null VIN must throw");
        } catch (IllegalArgumentException expected) {
            // refused
        }
    }

    @Test
    public void emptyOrNonAsciiSetIsRefused() {
        for (List<String> bad : Arrays.<List<String>>asList(Collections.emptyList(),
                Collections.singletonList("MER\u00e900000000001"), Collections.singletonList(null))) {
            try {
                OtaMerkle.root(bad);
                fail("root of " + bad + " must throw");
            } catch (IllegalArgumentException expected) {
                // refused
            }
        }
    }

    @Test
    public void malformedProofsDoNotVerify() {
        JsonNode set = vectors.get("sets").get(3);
        String vin = set.get("proofs").get(0).get("vin").asText();
        byte[] root = unhex(set.get("root").asText());
        MerkleProof good = OtaMerkle.proof(vins(set), vin);
        assertTrue(OtaMerkle.verify(vin, good, root));

        MerkleProof unspecified = good.toBuilder()
                .setSteps(0, good.getSteps(0).toBuilder().setSide(MerkleSide.MERKLE_SIDE_UNSPECIFIED)).build();
        assertFalse(OtaMerkle.verify(vin, unspecified, root));

        MerkleProof shortSibling = good.toBuilder()
                .setSteps(0, good.getSteps(0).toBuilder().setSibling(good.getSteps(0).getSibling().substring(1)))
                .build();
        assertFalse(OtaMerkle.verify(vin, shortSibling, root));

        assertFalse(OtaMerkle.verify(null, good, root));
        assertFalse(OtaMerkle.verify(vin, null, root));
        assertFalse(OtaMerkle.verify(vin, good, null));
        assertFalse(OtaMerkle.verify(vin, good, Arrays.copyOf(root, 31)));
        assertFalse(OtaMerkle.verify("MER\u00e900000000001", good, root));
    }

    private static List<String> vins(JsonNode set) {
        List<String> out = new ArrayList<>();
        for (JsonNode v : set.get("vins")) {
            out.add(v.asText());
        }
        return out;
    }

    private static MerkleProof proof(JsonNode steps) {
        MerkleProof.Builder b = MerkleProof.newBuilder();
        for (JsonNode s : steps) {
            String side = s.get("side").asText();
            MerkleSide ms;
            if ("L".equals(side)) {
                ms = MerkleSide.MERKLE_SIDE_LEFT;
            } else if ("R".equals(side)) {
                ms = MerkleSide.MERKLE_SIDE_RIGHT;
            } else {
                throw new IllegalStateException("bad side in vector: " + side);
            }
            b.addSteps(MerkleStep.newBuilder().setSibling(ByteString.copyFrom(unhex(s.get("sibling").asText())))
                    .setSide(ms));
        }
        return b.build();
    }

    private static byte[] sha256(byte[] data) throws Exception {
        return MessageDigest.getInstance("SHA-256").digest(data);
    }

    private static String hex(byte[] b) {
        StringBuilder sb = new StringBuilder(b.length * 2);
        for (byte x : b) {
            sb.append(String.format("%02x", x & 0xff));
        }
        return sb.toString();
    }

    private static byte[] unhex(String s) {
        byte[] out = new byte[s.length() / 2];
        for (int i = 0; i < out.length; i++) {
            out[i] = (byte) Integer.parseInt(s.substring(2 * i, 2 * i + 2), 16);
        }
        return out;
    }
}
