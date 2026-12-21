package com.cms.fwelakewriter;

import org.junit.jupiter.api.Test;

import java.io.IOException;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.util.zip.ZipEntry;
import java.util.zip.ZipFile;

import static org.junit.jupiter.api.Assertions.*;

/**
 * Failsafe integration test: opens the built shaded JAR and asserts its contents.
 *
 * <p>Run as part of {@code mvn verify} (failsafe {@code integration-test} phase, after the
 * {@code package} phase has produced the shaded JAR).
 *
 * <p>Assertions:
 * <ul>
 *   <li>{@code org/apache/hadoop/conf/Configuration.class} is present (from
 *       {@code flink-s3-fs-hadoop} bundled content).</li>
 *   <li>{@code org/apache/iceberg/aws/glue/GlueCatalog.class} is present (from
 *       {@code iceberg-flink-runtime-1.20} bundled content).</li>
 *   <li>{@code org/apache/iceberg/aws/s3/S3FileIO.class} is present (from
 *       {@code iceberg-flink-runtime-1.20} bundled content).</li>
 *   <li>No {@code io/netty/} classes are present ({@code netty-nio-client} excluded from
 *       {@code aws-msk-iam-auth}; no async SDK client needed).</li>
 *   <li>If present, {@code META-INF/services/software.amazon.awssdk.http.async.SdkAsyncHttpService}
 *       does NOT name Netty (the services file from {@code aws-msk-iam-auth} is filtered out
 *       by the shade plugin).</li>
 * </ul>
 *
 * <p>Mutation W-M3: dropping {@code flink-s3-fs-hadoop} from the shade {@code artifactSet.includes}
 * removes {@code Configuration.class} from the JAR → first assertion FAIL.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored F11.2
 *
 * <p>Mutation log (testing.md § "Mutation testing at the green boundary"):
 * <pre>
 * M-SHADE-HADOOP (W-M3: flink-s3-fs-hadoop removed from shade includes):
 *   Change: remove {@code <include>org.apache.flink:flink-s3-fs-hadoop</include>}
 *   → built_jar_contains_required_classes_and_no_netty FAIL ✓ caught
 *     (org/apache/hadoop/conf/Configuration.class not found in JAR)
 *   Mutation tried and confirmed: reverted before commit (F11.2).
 * </pre>
 */
class BuiltJarIT {

    private static final String JAR_PATH = "target/fwe-lake-writer-1.0.0.jar";

    private static final String ASYNC_SERVICE_FILE =
            "META-INF/services/software.amazon.awssdk.http.async.SdkAsyncHttpService";

    @Test
    void built_jar_contains_required_classes_and_no_netty() throws IOException {
        try (ZipFile zip = new ZipFile(JAR_PATH)) {

            // ── Required classes ──────────────────────────────────────────────
            // W-M3: drop flink-s3-fs-hadoop from shade → Configuration.class absent → FAIL
            assertNotNull(
                    zip.getEntry("org/apache/hadoop/conf/Configuration.class"),
                    "W-M3: JAR must contain org/apache/hadoop/conf/Configuration.class "
                    + "(from flink-s3-fs-hadoop bundled content)");

            assertNotNull(
                    zip.getEntry("org/apache/iceberg/aws/glue/GlueCatalog.class"),
                    "JAR must contain GlueCatalog.class "
                    + "(from iceberg-flink-runtime-1.20 bundled content)");

            assertNotNull(
                    zip.getEntry("org/apache/iceberg/aws/s3/S3FileIO.class"),
                    "JAR must contain S3FileIO.class "
                    + "(from iceberg-flink-runtime-1.20 bundled content)");

            // ── No Netty classes ──────────────────────────────────────────────
            // netty-nio-client excluded from aws-msk-iam-auth; no io/netty/* should be present.
            long nettyCount = zip.stream()
                    .filter(e -> e.getName().startsWith("io/netty/"))
                    .count();
            assertEquals(0L, nettyCount,
                    "JAR must not contain io/netty/ classes; found " + nettyCount
                    + " (netty-nio-client must be excluded from aws-msk-iam-auth)");

            // ── Service file must not name Netty ──────────────────────────────
            // The shade filter on aws-msk-iam-auth excludes the NettySdkAsyncHttpService
            // registration; after filtering the services file should be absent or empty.
            ZipEntry serviceEntry = zip.getEntry(ASYNC_SERVICE_FILE);
            if (serviceEntry != null) {
                byte[] buf;
                try (InputStream is = zip.getInputStream(serviceEntry)) {
                    buf = is.readAllBytes();
                }
                String content = new String(buf, StandardCharsets.UTF_8);
                assertFalse(content.contains("Netty"),
                        "META-INF/services/...SdkAsyncHttpService must not name Netty "
                        + "(shade filter on aws-msk-iam-auth must exclude the entry). "
                        + "Current content:\n" + content);
            }
        }
    }
}
