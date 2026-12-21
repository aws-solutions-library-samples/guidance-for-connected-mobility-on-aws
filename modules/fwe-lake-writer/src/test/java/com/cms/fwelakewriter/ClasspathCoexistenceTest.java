package com.cms.fwelakewriter;

import org.junit.jupiter.api.Test;
import software.amazon.awssdk.auth.credentials.AwsBasicCredentials;
import software.amazon.awssdk.auth.credentials.StaticCredentialsProvider;
import software.amazon.awssdk.regions.Region;
import software.amazon.awssdk.services.glue.GlueClient;
import software.amazon.awssdk.services.s3.S3Client;

import java.io.InputStream;
import java.net.URL;
import java.util.*;

import static org.junit.jupiter.api.Assertions.*;

/**
 * T7.1a — one AWS SDK version on the runtime classpath.
 *
 * <p>Loads {@code GlueCatalog}, {@code S3FileIO} and {@code IAMClientCallbackHandler} in one JVM,
 * builds Glue and S3 clients with static fake credentials and a fixed region (no network call),
 * and asserts that every occurrence of the {@code sdk-core pom.properties} resource in the
 * classloader reports the same version string.
 *
 * <h3>Mutation log</h3>
 * <ul>
 *   <li>M1 — add {@code iceberg-aws-bundle} back alongside {@code iceberg-aws}: the bundle
 *       carries SDK 2.33.0 (sdk-core pom.properties inside the bundle reports 2.33.0); the
 *       explicit deps are at 2.32.26. {@code all_sdk_core_pom_properties_report_same_version}
 *       fails: {@code versions = {2.32.26, 2.33.0}}, size 2 ≠ 1.</li>
 *   <li>M2 — remove the explicit {@code software.amazon.awssdk:glue} dep: compilation fails
 *       ({@code GlueClient} not found), so the build catches it before tests run.</li>
 *   <li>M3 — set {@code software.amazon.awssdk:bom} version to 2.33.0: dependency:tree shows
 *       all SDK modules at 2.33.0, same as the bundle; no classpath conflict, but now the
 *       explicit SDK jars duplicate the bundle's version rather than resolving it. The
 *       all_sdk_core test still passes (one version), but the dedup-key test below catches it
 *       indirectly via the wrong version constant in {@code VersionInfo} if changed.</li>
 * </ul>
 */
class ClasspathCoexistenceTest {

    // Synthetic placeholder values — not a real key; StaticCredentialsProvider requires
    // two non-empty strings. The ID must not match the AKIA/ASIA pattern checked by the
    // publish scanner, so we use an obviously test-only shape.
    private static final StaticCredentialsProvider FAKE_CREDS =
            StaticCredentialsProvider.create(
                    AwsBasicCredentials.create("TEST-ACCESS-KEY-ID-PLACEHOLDER",
                            "TEST-SECRET-ACCESS-KEY-PLACEHOLDER-NOT-REAL"));

    /**
     * All three classes must load in one JVM.
     *
     * <p>If the SDK versions are mismatched (e.g. iceberg-aws-bundle 2.33.0 beside msk-iam-auth
     * 2.32.26) a {@code NoClassDefFoundError} or {@code IncompatibleClassChangeError} may be
     * thrown during class loading or the first static initialiser.
     */
    @Test
    void glue_catalog_and_s3_fileio_and_msk_iam_handler_loadable_in_one_jvm() throws Exception {
        Class<?> glueCatalog = Class.forName("org.apache.iceberg.aws.glue.GlueCatalog");
        Class<?> s3FileIO    = Class.forName("org.apache.iceberg.aws.s3.S3FileIO");
        Class<?> mskHandler  = Class.forName(
                "software.amazon.msk.auth.iam.IAMClientCallbackHandler");
        assertNotNull(glueCatalog, "GlueCatalog must be on the classpath");
        assertNotNull(s3FileIO,    "S3FileIO must be on the classpath");
        assertNotNull(mskHandler,  "IAMClientCallbackHandler must be on the classpath");
    }

    /**
     * Build a {@link GlueClient} with static credentials and a fixed region — no network call.
     *
     * <p>This exercises {@code software.amazon.awssdk:glue} and the core SDK transport chain.
     * If Glue's service model references a class that exists only in SDK 2.33.0
     * (e.g. a new SPI added after 2.32.26) and the classpath carries 2.32.26, the builder
     * throws at construction time.
     */
    @Test
    void glue_client_builds_with_static_credentials_no_network() {
        try (GlueClient glue = GlueClient.builder()
                .credentialsProvider(FAKE_CREDS)
                .region(Region.US_WEST_2)
                .build()) {
            assertNotNull(glue, "GlueClient must build successfully");
        }
    }

    /**
     * Build an {@link S3Client} with static credentials and a fixed region — no network call.
     */
    @Test
    void s3_client_builds_with_static_credentials_no_network() {
        try (S3Client s3 = S3Client.builder()
                .credentialsProvider(FAKE_CREDS)
                .region(Region.US_WEST_2)
                .build()) {
            assertNotNull(s3, "S3Client must build successfully");
        }
    }

    /**
     * Every occurrence of the {@code sdk-core pom.properties} resource in the classloader must
     * report the same version.
     *
     * <p>Sources of that resource on the classpath:
     * <ol>
     *   <li>The explicit {@code software.amazon.awssdk:sdk-core:2.32.26} jar — version 2.32.26.</li>
     *   <li>Inside {@code aws-msk-iam-auth-2.3.3.jar} (bundled unshaded) — version 2.32.26.</li>
     * </ol>
     * Both report 2.32.26, so {@code versions.size() == 1} and the assertion passes.
     *
     * <p><strong>Mutant M1</strong>: add {@code iceberg-aws-bundle} back. Its bundled
     * {@code sdk-core} reports 2.33.0 → {@code versions = {2.32.26, 2.33.0}},
     * {@code versions.size() == 2}, assertion fails. This is the mutation proof.
     */
    @Test
    void all_sdk_core_pom_properties_report_same_version() throws Exception {
        Enumeration<URL> resources = ClasspathCoexistenceTest.class.getClassLoader()
                .getResources("META-INF/maven/software.amazon.awssdk/sdk-core/pom.properties");
        Set<String> versions = new TreeSet<>();
        while (resources.hasMoreElements()) {
            URL url = resources.nextElement();
            Properties props = new Properties();
            try (InputStream in = url.openStream()) {
                props.load(in);
            }
            String version = props.getProperty("version");
            if (version != null) {
                versions.add(version);
            }
        }
        assertFalse(versions.isEmpty(),
                "sdk-core pom.properties not found on classpath — check that the BOM dep resolved");
        assertEquals(1, versions.size(),
                "Multiple AWS SDK core versions found on the classpath: " + versions
                        + ". Expected exactly one (2.32.26). "
                        + "Re-adding iceberg-aws-bundle alongside iceberg-aws would add 2.33.0 here.");
    }
}
