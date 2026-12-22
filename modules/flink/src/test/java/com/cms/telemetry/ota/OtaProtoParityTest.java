// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.ota;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;
import static org.junit.Assume.assumeTrue;

import java.io.File;
import java.nio.file.Files;
import java.security.MessageDigest;

import org.junit.Test;

/**
 * The OTA wire proto in this module is a byte-for-byte copy of the SDV repo's
 * {@code edge/ota-extension/proto/meridian/ota/v1/ota.proto} (SDV OTA v1a). The SDV repo is read from
 * {@code SDV_REPO_PATH}, else the sibling {@code ../guidance-for-software-defined-vehicles-on-aws} of this repo.
 * The copy is always checked against {@link #PINNED_SHA256}, which is updated on purpose together with the copy; only
 * the extra comparison with the SDV repo is skipped when that repo is absent.
 */
public class OtaProtoParityTest {

    /** SHA-256 of the SDV repo's {@code ota.proto} this copy was taken from. Update together with the copy. */
    static final String PINNED_SHA256 = "cb07244a1b73cc072d8f630ccae0a748257ab0ccdaa6499ff5daaa327830a69d";

    private static final String REL = "edge/ota-extension/proto/meridian/ota/v1/ota.proto";

    private static File moduleCopy() {
        return new File(System.getProperty("user.dir"), "src/main/proto/meridian/ota/v1/ota.proto");
    }

    private static File sdvRepo() {
        String env = System.getenv("SDV_REPO_PATH");
        if (env != null && !env.trim().isEmpty()) {
            return new File(env.trim());
        }
        // user.dir is modules/flink under surefire; the CMS repo root is two levels up.
        File cmsRoot = new File(System.getProperty("user.dir")).getAbsoluteFile().getParentFile().getParentFile();
        return new File(cmsRoot.getParentFile(), "guidance-for-software-defined-vehicles-on-aws");
    }

    private static String sha256(File f) throws Exception {
        byte[] d = MessageDigest.getInstance("SHA-256").digest(Files.readAllBytes(f.toPath()));
        StringBuilder sb = new StringBuilder();
        for (byte b : d) {
            sb.append(String.format("%02x", b));
        }
        return sb.toString();
    }

    @Test
    public void copyMatchesThePinnedSha256() throws Exception {
        assertTrue("module copy missing: " + moduleCopy(), moduleCopy().isFile());
        assertEquals("ota.proto copy drifted from the pinned SDV version; recopy it and update PINNED_SHA256 together",
                PINNED_SHA256, sha256(moduleCopy()));
    }

    @Test
    public void copyMatchesTheSdvRepoByteForByte() throws Exception {
        File source = new File(sdvRepo(), REL);
        assumeTrue("SDV repo not found; set SDV_REPO_PATH=<path to guidance-for-software-defined-vehicles-on-aws>",
                source.isFile());
        assertTrue("module copy missing: " + moduleCopy(), moduleCopy().isFile());
        assertEquals("ota.proto drifted from " + source, sha256(source), sha256(moduleCopy()));
    }

    @Test
    public void generatedClassesComeFromTheCopy() {
        // The copy is compiled by the module's protoc plugin (java_package com.meridian.ota.v1).
        assertEquals("meridian.ota.v1.OtaOffer", com.meridian.ota.v1.OtaOffer.getDescriptor().getFullName());
        assertEquals(8, com.meridian.ota.v1.OtaStatus.getDescriptor().findFieldByName("seq").getNumber());
    }
}
