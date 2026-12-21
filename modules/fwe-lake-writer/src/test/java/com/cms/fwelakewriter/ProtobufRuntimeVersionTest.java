package com.cms.fwelakewriter;

import org.junit.jupiter.api.Test;

import java.io.File;
import java.util.jar.JarFile;

import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertTrue;

/**
 * The protobuf-java runtime this module resolves carries the CVE-2024-7254 fix
 * (GHSA-735f-pc8j-v9w8: stack overflow parsing deeply nested groups; fixed in 3.25.5,
 * 4.27.5 and 4.28.2). FWE uploads are untrusted car input, so a downgrade through
 * {@code protobuf.version} or a transitive dependency winning nearest-first must fail here.
 *
 * <p>Reads {@code Bundle-Version} from the manifest of the jar {@code com.google.protobuf.Message}
 * is loaded from (protobuf-java ships no Maven {@code pom.properties}), not the pom text, so it
 * checks what Maven actually resolved.
 *
 * <h3>Mutation log</h3>
 * <ul>
 *   <li>M1: {@code protobuf.version} 3.25.9 to 3.25.1 in modules/fwe-lake-writer/pom.xml (its
 *       {@code dependencyManagement} pin wins over fwe-decode's): fails
 *       ({@code protobuf-java 3.25.1 ... is below the CVE-2024-7254 fix}).</li>
 * </ul>
 * Issue: {@code issues/2026-12-11-protobuf-java-cve-2024-7254/}.
 */
class ProtobufRuntimeVersionTest {

    @Test
    void resolved_protobuf_java_has_cve_2024_7254_fix() throws Exception {
        File jar = new File(com.google.protobuf.Message.class
                .getProtectionDomain().getCodeSource().getLocation().toURI());
        String version;
        try (JarFile jf = new JarFile(jar)) {
            version = jf.getManifest().getMainAttributes().getValue("Bundle-Version");
        }
        assertNotNull(version, "no Bundle-Version in " + jar);
        assertTrue(isFixed(version),
                "protobuf-java " + version + " (" + jar.getName() + ") is below the CVE-2024-7254 fix");
    }

    static boolean isFixed(String version) {
        String[] parts = version.split("[.-]");
        int major = Integer.parseInt(parts[0]);
        int minor = Integer.parseInt(parts[1]);
        int patch = parts.length > 2 ? Integer.parseInt(parts[2]) : 0;
        if (major == 3) {
            return minor > 25 || (minor == 25 && patch >= 5);
        }
        if (major == 4) {
            return minor > 28 || (minor == 28 && patch >= 2) || (minor == 27 && patch >= 5);
        }
        return major > 4;
    }

    @Test
    void version_rule_matches_the_advisory() {
        assertFalse(isFixed("3.25.1"));
        assertFalse(isFixed("3.25.4"));
        assertTrue(isFixed("3.25.5"));
        assertTrue(isFixed("3.25.9"));
        assertFalse(isFixed("4.27.4"));
        assertTrue(isFixed("4.27.5"));
        assertFalse(isFixed("4.28.1"));
        assertTrue(isFixed("4.28.2"));
        assertFalse(isFixed("2.5.0"));
    }
}
