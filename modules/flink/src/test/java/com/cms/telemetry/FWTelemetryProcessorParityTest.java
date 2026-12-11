package com.cms.telemetry;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.junit.Before;
import org.junit.Test;

import java.io.BufferedReader;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.util.*;

import static org.junit.Assert.*;

/**
 * Parity test for spec 2026-12-01-fwe-every-sample-stored T5.1:
 * the FWTelemetryProcessor.decodeFWTelemetry output for the original fields
 * must be byte-identical to the pre-T4.1 golden after stripping the T7.2
 * additions ({@code vehicleTime}, {@code signalTimes}).
 *
 * <p>Golden fixture in {@code src/test/resources/fwe-decode-parity/golden-output.jsonl}
 * was generated from the pre-T4.1 code at {@code b0b21f8b5} by
 * {@code FWTelemetryProcessorGoldenGeneratorTest} (disabled, see the {@code @Ignore} in
 * that file; run it once to regenerate the fixture if the parity breaks intentionally).
 * The golden reflects the output of the original {@code FWTelemetryProcessor} before the
 * T4.1 / F7.1b refactoring that delegates parsing to {@code FweUploadDecoder}.
 *
 * <p>T7.2: {@code vehicleTime} and {@code signalTimes} are stripped from the actual output
 * before comparison. The staging fixture has buffer=1 everywhere, so signal values are
 * unchanged by T7.2's largest-sampleTimeMs rule.
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T5.1 / T7.2
 */
public class FWTelemetryProcessorParityTest {

    private static final String FIXTURE_RESOURCE  = "/fwe-uploads/staging-2026-12-01T19.jsonl";
    private static final String GOLDEN_RESOURCE   = "/fwe-decode-parity/golden-output.jsonl";
    private static final ObjectMapper MAPPER = new ObjectMapper();

    @Before
    public void setUp() {
        // Empty FakeDecoderDdb: signal names → "signal_<id>", vehicleId → VIN.
        FWTelemetryProcessor.setDdbForTest(new FWTelemetryProcessorSyncIdTest.FakeDecoderDdb());
    }

    @Test
    public void output_is_byte_identical_to_golden_fixture() throws Exception {
        List<String> inputs  = loadLines(FIXTURE_RESOURCE);
        List<String> expected = loadLines(GOLDEN_RESOURCE);

        List<String> actual = new ArrayList<>();
        for (String line : inputs) {
            if (line.isBlank()) continue;
            List<String> recs = FWTelemetryProcessor.decodeFWTelemetry(
                    line.trim(),
                    "cms-staging-storage-vehicles",
                    "cms-staging-decoder-manifest",
                    "us-west-2");
            actual.addAll(recs);
        }

        assertEquals("record count must match golden fixture", expected.size(), actual.size());
        for (int i = 0; i < expected.size(); i++) {
            // T7.2: strip vehicleTime/signalTimes from actual before comparing.
            // The golden was generated pre-T7.2 and does not have these fields.
            // The staging fixture has buffer=1 everywhere so signal values are
            // unchanged by the largest-sampleTimeMs rule.
            assertEquals(
                    "record " + i + " must be byte-identical to golden fixture (minus T7.2 fields)",
                    expected.get(i).trim(),
                    stripT72Fields(actual.get(i).trim()));
        }
    }

    /** Remove vehicleTime and signalTimes (added in T7.2) so we can compare to the pre-T7.2 golden. */
    private String stripT72Fields(String json) throws Exception {
        ObjectNode node = (ObjectNode) MAPPER.readTree(json);
        node.remove("vehicleTime");
        node.remove("signalTimes");
        return MAPPER.writeValueAsString(node);
    }

    private List<String> loadLines(String resource) throws Exception {
        try (InputStream is = getClass().getResourceAsStream(resource);
             BufferedReader br = new BufferedReader(
                     new InputStreamReader(is, StandardCharsets.UTF_8))) {
            List<String> lines = new ArrayList<>();
            String line;
            while ((line = br.readLine()) != null) {
                if (!line.isBlank()) lines.add(line);
            }
            return lines;
        }
    }
}
