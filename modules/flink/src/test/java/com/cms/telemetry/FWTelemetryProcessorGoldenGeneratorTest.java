package com.cms.telemetry;

import org.junit.Ignore;
import org.junit.Test;

import java.io.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.*;
import java.util.List;

/**
 * Generator for the golden fixture used by {@link FWTelemetryProcessorGoldenTest}.
 *
 * <p>This test is intentionally {@link Ignore}d.  To run it locally, remove the
 * {@code @Ignore} annotation (do not commit that removal), then run:
 *
 * <pre>
 * mvn -pl modules/flink test -Dtest=FWTelemetryProcessorGoldenGeneratorTest -DskipTests=false -Dsurefire.failIfNoSpecifiedTests=false
 * </pre>
 *
 * <p>The generated file must be committed alongside the code change.  After
 * regenerating, run {@code FWTelemetryProcessorGoldenTest} to confirm the
 * new golden is internally consistent.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored F7.1b Critical 3 (generator committed @Ignore)
 */
@Ignore("Generator — run manually to regenerate the golden fixture; not part of normal CI")
public class FWTelemetryProcessorGoldenGeneratorTest {

    private static final String GOLDEN_PATH =
            "src/test/resources/fwe-decode-parity/golden-cases.jsonl";

    @Test
    public void generate() throws Exception {
        List<String> records = FWTelemetryProcessorGoldenTest.runAllCases();

        Path out = Paths.get(GOLDEN_PATH);
        Files.createDirectories(out.getParent());
        try (BufferedWriter bw = Files.newBufferedWriter(out, StandardCharsets.UTF_8)) {
            for (String rec : records) {
                bw.write(rec.trim());
                bw.newLine();
            }
        }
        System.out.printf("Written %d records to %s%n", records.size(), out.toAbsolutePath());
    }
}
