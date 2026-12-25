// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.ArrayList;
import java.util.Collection;
import java.util.List;
import java.util.TreeSet;

import com.google.protobuf.ByteString;
import com.meridian.ota.v1.MerkleProof;
import com.meridian.ota.v1.MerkleSide;
import com.meridian.ota.v1.MerkleStep;

/**
 * Wave VIN Merkle tree, the Java twin of {@code services/ota/merkle.py} (SDV OTA v1a D27 W1, encoding fixed in D28).
 *
 * <pre>
 *   leaf = SHA-256(0x00 || VIN ASCII)
 *   node = SHA-256(0x01 || left || right)
 * </pre>
 *
 * Leaves are the sorted, de-duplicated VIN set; an odd last node is promoted, not duplicated. A step's side is the
 * position of the sibling. Proofs of more than {@link #MAX_PROOF_STEPS} steps are refused. Both implementations are
 * pinned by the shared {@code merkle_vectors.json}.
 */
public final class OtaMerkle {

    /** The car refuses proofs longer than this. */
    public static final int MAX_PROOF_STEPS = 32;

    private static final int HASH_LEN = 32;
    private static final byte LEAF_PREFIX = 0x00;
    private static final byte NODE_PREFIX = 0x01;

    private OtaMerkle() {
    }

    /**
     * Returns the 32-byte root over the sorted, de-duplicated VIN set.
     *
     * @throws IllegalArgumentException if the set is empty or a VIN is null or not ASCII
     */
    public static byte[] root(Collection<String> vins) {
        List<byte[]> level = leaves(sortedSet(vins));
        while (level.size() > 1) {
            level = nextLevel(level);
        }
        return level.get(0);
    }

    /**
     * Returns the proof for {@code vin} in the set.
     *
     * @throws IllegalArgumentException if {@code vin} is not a member, the set is invalid, or the proof would exceed
     *     {@link #MAX_PROOF_STEPS} steps
     */
    public static MerkleProof proof(Collection<String> vins, String vin) {
        return new Tree(vins).proof(vin);
    }

    /**
     * The tree over one VIN set, built once (every leaf and node hashed) so each {@link #proof} is O(log n): the sync
     * app keeps one per wave in operator memory instead of rebuilding it for every offer.
     */
    public static final class Tree {
        private final List<String> ordered;
        /** levels.get(0) are the leaves; the last level is the root alone. */
        private final List<List<byte[]>> levels = new ArrayList<>();

        /** @throws IllegalArgumentException if the set is empty or a VIN is null or not ASCII */
        public Tree(Collection<String> vins) {
            ordered = sortedSet(vins);
            List<byte[]> level = leaves(ordered);
            levels.add(level);
            while (level.size() > 1) {
                level = nextLevel(level);
                levels.add(level);
            }
        }

        public byte[] root() {
            return levels.get(levels.size() - 1).get(0).clone();
        }

        /**
         * As {@link OtaMerkle#proof(Collection, String)} over this tree's set.
         *
         * @throws IllegalArgumentException if {@code vin} is not a member or the proof would exceed
         *     {@link #MAX_PROOF_STEPS} steps
         */
        public MerkleProof proof(String vin) {
            int idx = vin == null ? -1 : java.util.Collections.binarySearch(ordered, vin);
            if (idx < 0) {
                throw new IllegalArgumentException("VIN is not a member of the wave set");
            }
            MerkleProof.Builder proof = MerkleProof.newBuilder();
            for (int l = 0; l + 1 < levels.size(); l++) {
                List<byte[]> level = levels.get(l);
                int sib = idx ^ 1;
                if (sib < level.size()) { // an odd last node is promoted with no step
                    proof.addSteps(MerkleStep.newBuilder()
                            .setSibling(ByteString.copyFrom(level.get(sib)))
                            .setSide(sib < idx ? MerkleSide.MERKLE_SIDE_LEFT : MerkleSide.MERKLE_SIDE_RIGHT));
                }
                idx /= 2;
            }
            if (proof.getStepsCount() > MAX_PROOF_STEPS) {
                throw new IllegalArgumentException("proof exceeds " + MAX_PROOF_STEPS + " steps");
            }
            return proof.build();
        }
    }

    /**
     * Returns true iff {@code proof} leads from leaf({@code vin}) to {@code root}. Any malformed input (null, non-ASCII
     * VIN, more than {@link #MAX_PROOF_STEPS} steps, a sibling not 32 bytes, an unspecified side) returns false.
     */
    public static boolean verify(String vin, MerkleProof proof, byte[] root) {
        if (vin == null || proof == null || root == null || root.length != HASH_LEN || !isAscii(vin)) {
            return false;
        }
        if (proof.getStepsCount() > MAX_PROOF_STEPS) {
            return false;
        }
        byte[] h = leafHash(vin);
        for (MerkleStep step : proof.getStepsList()) {
            byte[] sib = step.getSibling().toByteArray();
            if (sib.length != HASH_LEN) {
                return false;
            }
            if (step.getSide() == MerkleSide.MERKLE_SIDE_LEFT) {
                h = nodeHash(sib, h);
            } else if (step.getSide() == MerkleSide.MERKLE_SIDE_RIGHT) {
                h = nodeHash(h, sib);
            } else {
                return false;
            }
        }
        return MessageDigest.isEqual(h, root);
    }

    static byte[] leafHash(String vin) {
        MessageDigest md = sha256();
        md.update(LEAF_PREFIX);
        md.update(ascii(vin));
        return md.digest();
    }

    static byte[] nodeHash(byte[] left, byte[] right) {
        MessageDigest md = sha256();
        md.update(NODE_PREFIX);
        md.update(left);
        md.update(right);
        return md.digest();
    }

    private static List<String> sortedSet(Collection<String> vins) {
        if (vins == null) {
            throw new IllegalArgumentException("null VIN set");
        }
        TreeSet<String> set = new TreeSet<>();
        for (String v : vins) {
            if (v == null || !isAscii(v)) {
                throw new IllegalArgumentException("VIN must be non-null ASCII");
            }
            set.add(v);
        }
        if (set.isEmpty()) {
            throw new IllegalArgumentException("empty VIN set");
        }
        // String natural order is UTF-16 code-unit order, which equals Python's sorted() for ASCII.
        return new ArrayList<>(set);
    }

    private static List<byte[]> leaves(List<String> ordered) {
        List<byte[]> out = new ArrayList<>(ordered.size());
        for (String v : ordered) {
            out.add(leafHash(v));
        }
        return out;
    }

    private static List<byte[]> nextLevel(List<byte[]> level) {
        List<byte[]> out = new ArrayList<>((level.size() + 1) / 2);
        for (int i = 0; i + 1 < level.size(); i += 2) {
            out.add(nodeHash(level.get(i), level.get(i + 1)));
        }
        if (level.size() % 2 == 1) {
            out.add(level.get(level.size() - 1));
        }
        return out;
    }

    /** Printable ASCII only (0x20-0x7E), the rule {@code OtaOfferIds} applies, so a VIN in a tree also has an offerId. */
    private static boolean isAscii(String s) {
        for (int i = 0; i < s.length(); i++) {
            if (s.charAt(i) < 0x20 || s.charAt(i) > 0x7E) {
                return false;
            }
        }
        return true;
    }

    private static byte[] ascii(String s) {
        byte[] out = new byte[s.length()];
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if (c < 0x20 || c > 0x7E) {
                throw new IllegalArgumentException("VIN must be printable ASCII");
            }
            out[i] = (byte) c;
        }
        return out;
    }

    private static MessageDigest sha256() {
        try {
            return MessageDigest.getInstance("SHA-256");
        } catch (NoSuchAlgorithmException e) {
            throw new IllegalStateException("SHA-256 unavailable", e);
        }
    }
}
