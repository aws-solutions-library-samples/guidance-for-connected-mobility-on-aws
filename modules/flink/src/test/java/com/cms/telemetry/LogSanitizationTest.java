package com.cms.telemetry;

import org.apache.logging.log4j.Level;
import org.apache.logging.log4j.LogManager;
import org.apache.logging.log4j.core.LogEvent;
import org.apache.logging.log4j.core.LoggerContext;
import org.apache.logging.log4j.core.appender.AbstractAppender;
import org.apache.logging.log4j.core.config.Configuration;
import org.apache.logging.log4j.core.config.LoggerConfig;
import org.apache.logging.log4j.core.config.Property;
import org.junit.After;
import org.junit.Before;
import org.junit.Test;
import software.amazon.awssdk.services.dynamodb.DynamoDbClient;

import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import static org.junit.Assert.*;

/**
 * T12.2 — Log-sanitisation regression test.
 *
 * <p>Verifies that car-reachable text (IoT-rule JSON preview, vehicleId, rawDtc,
 * failureReason, exception messages) passes through
 * {@link CampaignSchemeValidator#sanitize} before reaching log lines written by
 * {@link FWTelemetryProcessor} and {@link EventDrivenTelemetryProcessor}.
 *
 * <h3>Runtime mutation guards</h3>
 * <ul>
 *   <li>MUTANT-PREVIEW-UNSANITIZED — remove sanitize() on preview/failureReason at
 *       FWTelemetryProcessor:296
 *       → {@code preview_control_chars_are_escaped_in_log} fails ✓</li>
 *   <li>MUTANT-VEHICLEID-UNSANITIZED — remove sanitize() on vehicleId at
 *       FWTelemetryProcessor:588 (trip lookup WARN, exercised via fake DecodedUpload)
 *       → {@code vehicleid_control_chars_are_escaped_in_log} fails ✓</li>
 * </ul>
 *
 * <h3>Source-scan mutation guards</h3>
 * <p>Covers all seven original reviewer-unwrapped sites.  When sanitize() is removed
 * at any of these, the sensitive name appears as a direct argument and the scan fails:
 * <ul>
 *   <li>FWTelemetryProcessor:255  — e.getMessage() + preview (outer-overload catch;
 *       dead code in unit tests — only the scan guards it)</li>
 *   <li>FWTelemetryProcessor:296  — failureReason + preview ← also runtime test</li>
 *   <li>FWTelemetryProcessor:413  — e.getMessage() + preview (inner-overload catch;
 *       dead code in unit tests)</li>
 *   <li>FWTelemetryProcessor:588  — vehicleId (trip lookup) ← also runtime test</li>
 *   <li>FWTelemetryProcessor:710  — e.getMessage() + preview (FWDecodeFunction;
 *       dead code in unit tests)</li>
 *   <li>EventDrivenTelemetryProcessor:355 — vehicleId (no-signals-mapped LOG.info)</li>
 *   <li>EventDrivenTelemetryProcessor:377 — vehicleId + e.getMessage() (Redis-write-failed)</li>
 * </ul>
 * Additional CW.* sites added in F17.2 and also scan-guarded:
 * :278 preview (CW.info raw-input), :298 failureReason+preview (CW.warn fail-reason),
 * :404 vehicleId (CW.info decoded-record), :415 e.getMessage()+preview (CW.warn fail),
 * :464 rawDtc (LOG.warn DTC-decode), :494 vehicleId+e.getMessage() (LOG.warn parseDtcInfo).
 *
 * <p>Mutation log (run from {@code /tmp/t122-probe} by the reviewer, then locally):
 * <pre>
 *   M296  (remove sanitize at :296)  → preview_control_chars_are_escaped_in_log FAILS ✓
 *   M255  (remove sanitize at :255)  → source_scan FAILS ✓  (was: survived, now fixed)
 *   M413  (remove sanitize at :413)  → source_scan FAILS ✓  (was: survived, now fixed)
 *   M588  (remove sanitize at :588)  → vehicleid_control_chars_are_escaped_in_log FAILS ✓
 *   M710  (remove sanitize at :710)  → source_scan FAILS ✓  (was: survived, now fixed)
 *   ME355 (remove sanitize at ED:355)→ source_scan FAILS ✓  (was: survived, now fixed)
 *   ME377 (remove sanitize at ED:377)→ source_scan FAILS ✓  (was: survived, now fixed)
 *   ED355-json, FW723-vin, FW724-campaignSyncId (review-g10-12-cycle2) → source_scan FAILS ✓
 *   L7 (unwrapped vin after a format string containing "sanitize(") → source_scan FAILS ✓
 * </pre>
 *
 * <p>spec: 2026-12-01-fwe-every-sample-stored T12.2 / Fix Group 12 F17.2
 */
public class LogSanitizationTest {

    // ── Capturing appender ────────────────────────────────────────────────────

    private static final class CapturingAppender extends AbstractAppender {
        private final List<LogEvent> events = new ArrayList<>();

        CapturingAppender(String name) {
            super(name, null, null, true, Property.EMPTY_ARRAY);
        }

        @Override
        public void append(LogEvent event) {
            events.add(event.toImmutable());
        }

        /** Returns the formatted message text of every captured event. */
        List<String> messages() {
            List<String> out = new ArrayList<>();
            for (LogEvent e : events) out.add(e.getMessage().getFormattedMessage());
            return out;
        }

        void clear() { events.clear(); }
    }

    private static final String FW_LOGGER = FWTelemetryProcessor.class.getName();
    private static final String ED_LOGGER = EventDrivenTelemetryProcessor.class.getName();

    private CapturingAppender cap;
    /** Saved logger configs so tearDown can remove the appender from the right places. */
    private LoggerConfig fwLc;
    private LoggerConfig edLc;

    /**
     * A DynamoDB client whose every call throws (the interface's default methods throw
     * UnsupportedOperationException), so the trip and CMS-field lookups fail and log
     * without any network call (review-g10-12-cycle2 Warning 3).
     */
    static final class ThrowingDdb implements DynamoDbClient {
        @Override public String serviceName() { return "dynamodb"; }
        @Override public void close() { }
    }

    @Before
    public void setUp() {
        FWTelemetryProcessor.setDdbForTest(new ThrowingDdb());

        cap = new CapturingAppender("T12.2-CapturingAppender");
        cap.start();

        LoggerContext ctx = (LoggerContext) LogManager.getContext(false);
        Configuration config = ctx.getConfiguration();
        config.addAppender(cap);

        fwLc = config.getLoggerConfig(FW_LOGGER);
        fwLc.addAppender(cap, Level.WARN, null);

        // Also attach to EventDrivenTelemetryProcessor's logger so that
        // any runtime EventDriven log events are captured too.
        edLc = config.getLoggerConfig(ED_LOGGER);
        if (edLc != fwLc) {
            edLc.addAppender(cap, Level.WARN, null);
        }

        ctx.updateLoggers();
    }

    @After
    public void tearDown() {
        LoggerContext ctx = (LoggerContext) LogManager.getContext(false);
        Configuration config = ctx.getConfiguration();

        fwLc.removeAppender(cap.getName());
        if (edLc != fwLc) {
            edLc.removeAppender(cap.getName());
        }
        config.getAppenders().remove(cap.getName());
        ctx.updateLoggers();

        cap.stop();
    }

    // ── Helpers ───────────────────────────────────────────────────────────────

    /**
     * Returns {@code true} iff {@code s} contains a raw control character
     * (U+0000–U+001F or U+007F).
     */
    private static boolean hasRawControlChar(String s) {
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if (c < 0x20 || c == 0x7f) return true;
        }
        return false;
    }

    private static String escape(String s) {
        return s.replace("\n", "\\n").replace("\u001b", "\\u001b");
    }

    /**
     * Returns {@code true} iff {@code text.charAt(idx)} is inside a Java
     * double-quoted string literal.  Handles {@code \"} escape sequences.
     */
    private static boolean isInStringLiteral(String text, int idx) {
        boolean inStr = false;
        for (int i = 0; i < idx; i++) {
            char c = text.charAt(i);
            if (c == '\\' && i + 1 < text.length()) { i++; continue; } // skip escaped char
            if (c == '"') inStr = !inStr;
        }
        return inStr;
    }

    /**
     * Returns {@code true} iff the identifier (or method call) starting at
     * {@code nameStart} in {@code text} sits inside a {@code sanitize(…)} call:
     * any unclosed {@code (} to its left, walking outward, is preceded by the
     * identifier {@code sanitize}. Parentheses inside string literals are skipped,
     * so a format string containing {@code sanitize(} doesn't count.
     */
    private static boolean isInsideSanitize(String text, int nameStart) {
        int depth = 0;
        for (int i = nameStart - 1; i >= 0; i--) {
            char c = text.charAt(i);
            if ((c == ')' || c == '(') && isInStringLiteral(text, i)) continue;  // parens in a format string
            if (c == ')') {
                depth++;
            } else if (c == '(') {
                if (depth == 0) {
                    // An enclosing (.  Read the identifier before it: sanitize(...) anywhere
                    // in the chain of enclosing calls means the logged text is sanitized
                    // (e.g. sanitize(SyncIds.baseName(campaignSyncId))). Otherwise keep
                    // walking outward; reaching the LOG/CW call's own ( means unwrapped.
                    int end = i;
                    while (end > 0 && Character.isWhitespace(text.charAt(end - 1))) end--;
                    int start = end;
                    while (start > 0 && Character.isJavaIdentifierPart(text.charAt(start - 1))) start--;
                    if ("sanitize".equals(text.substring(start, end))) return true;
                } else {
                    depth--;
                }
            }
        }
        return false;
    }

    // ── Tests ─────────────────────────────────────────────────────────────────

    /**
     * Passes an IoT-rule JSON containing a raw newline ({@code \n}) and ANSI
     * escape sequence ({@code \u001b[31m}) in the vehicleId field.  The JSON is
     * invalid (the raw newline makes the vehicleId string value malformed), so
     * {@code FweUploadDecoder.decode} sets {@code failureReason} to a
     * Jackson exception message whose {@code [Source: …]} section embeds the
     * car-supplied text.  FWTelemetryProcessor:296 logs that failureReason.
     *
     * <p>MUTANT-PREVIEW-UNSANITIZED: removing the sanitize() wrap on the preview
     * or failureReason arg at :296 lets raw {@code '\n'} and {@code '\u001b'}
     * through — the assertion on {@link #hasRawControlChar} fails ✓.
     */
    @Test
    public void preview_control_chars_are_escaped_in_log() {
        String maliciousVehicleId = "VIN\nINJECTED-NEXT-LOG-LINE\u001b[31mRED";
        String maliciousInput = "{\"vehicleId\":\"" + maliciousVehicleId
                + "\",\"data\":\"notbase64_will_fail_decode_intentionally\"}";

        FWTelemetryProcessor.decodeFWTelemetry(
                maliciousInput, "cms-test-vehicles", "cms-test-decoder", "us-east-1");

        List<String> msgs = cap.messages();
        assertFalse("Expected at least one WARN log from the decode failure", msgs.isEmpty());
        for (String msg : msgs) {
            assertFalse(
                "Logged message must not contain raw control characters (log injection); got: "
                    + escape(msg),
                hasRawControlChar(msg));
        }
    }

    /**
     * Constructs a {@link com.cms.fwedecode.DecodedUpload} whose
     * {@code vehicleId} contains an escaped {@code \n} and {@code \u001b}, with
     * {@code failureReason=null} so the main processing path is taken.  The DDB
     * scan inside {@code resolveActiveTrip} fails ({@link ThrowingDdb} throws on every call), which
     * triggers FWTelemetryProcessor:588's {@code LOG.warn("Trip lookup failed for
     * {}: {}", sanitize(vehicleId), …)}.
     *
     * <p>MUTANT-VEHICLEID-UNSANITIZED: removing sanitize() at :588 lets raw control
     * characters from {@code vehicleId} through — the assertion fails ✓.
     */
    @Test
    public void vehicleid_control_chars_are_escaped_in_log() {
        String maliciousVehicleId = "VIN\nINJECTED-NEXT-LOG-LINE\u001b[31mRED";

        // Build a DecodedUpload whose vehicleId carries the control chars but whose
        // failureReason is null — this bypasses the early-return failure check and
        // lets the main processing loop (including resolveActiveTrip) run.
        com.cms.fwedecode.DecodedUpload upload = new com.cms.fwedecode.DecodedUpload(
                maliciousVehicleId,         // vehicleId — contains \n and \u001b
                "some-vin",                  // vin
                System.currentTimeMillis(),  // receivedTimeMs
                0L,                          // collectionEventTimeMs
                0L,                          // collectionEventId
                "",                          // decoderSyncId
                null,                        // campaignSyncId
                null,                        // contentSha256
                null,                        // failureReason=null → success path
                Collections.emptyList());    // samples (empty → no signals emitted)

        cap.clear(); // start fresh so only vehicleId-path WARNs are checked
        FWTelemetryProcessor.decodeFWTelemetry(
                upload, "{}", "cms-test-vehicles", "cms-test-decoder", "us-east-1");

        // resolveActiveTrip(maliciousVehicleId, "cms-test-trips", "us-east-1") makes
        // a DDB scan that fails (ThrowingDdb) → catch logs vehicleId at :588. No AWS call:
        // DynamoDB is stubbed and surefire disables CloudWatchLogger.
        // ensureCmsFieldsLoaded may also log at "CMS field mapping failed" — both are
        // captured and checked.
        List<String> msgs = cap.messages();
        assertFalse("Expected at least one WARN log from the vehicleId processing path",
                msgs.isEmpty());
        for (String msg : msgs) {
            assertFalse(
                "Logged message must not contain raw control characters (vehicleId test); got: "
                    + escape(msg),
                hasRawControlChar(msg));
        }
    }

    /**
     * Source scan: every {@code LOG.*}/{@code CW.*} call site in both processor
     * sources that names one of the sensitive variables must pass that value through
     * {@link CampaignSchemeValidator#sanitize}.
     *
     * <p>When the sanitize() wrapper is removed at any guarded site, the sensitive
     * name appears as a direct argument to LOG/CW, and this test fails.  This
     * covers sites that are dead code for unit tests (e.g., :255 outer-catch,
     * :710 FWDecodeFunction, EventDriven :355/:377 which need live Redis).
     *
     * <p>Sensitive names checked: {@code vehicleId}, {@code preview},
     * {@code field}, {@code rawDtc}, {@code failureReason}, {@code getMessage()},
     * {@code json} (except {@code json.length()} and null checks), {@code vin}, {@code campaignSyncId}.
     */
    @Test
    public void source_scan_every_log_cw_site_wraps_sensitive_args() throws Exception {
        // json: raw upload text (EventDriven :355); vin and campaignSyncId: car-supplied upload fields
        // (review-g10-12-cycle2 Warning 2). json.length() and json == null are allowed unwrapped.
        String[] sensitiveNames = {
            "vehicleId", "preview", "field", "rawDtc", "failureReason", "getMessage()",
            "json", "vin", "campaignSyncId"
        };

        String[] srcPaths = {
            "src/main/java/com/cms/telemetry/FWTelemetryProcessor.java",
            "src/main/java/com/cms/telemetry/EventDrivenTelemetryProcessor.java",
        };

        // Pattern that identifies the start of a LOG.xxx( or CW.xxx( call.
        Pattern callStartPat = Pattern.compile("\\b(LOG|CW)\\.[a-z]+\\(");

        List<String> violations = new ArrayList<>();

        for (String srcPath : srcPaths) {
            List<String> lines = Files.readAllLines(
                    Paths.get(srcPath), StandardCharsets.UTF_8);

            for (int i = 0; i < lines.size(); i++) {
                String raw = lines.get(i);
                String trimmed = raw.trim();

                // Skip pure comment and javadoc lines.
                if (trimmed.startsWith("//") || trimmed.startsWith("*")
                        || trimmed.startsWith("/*")) continue;

                // Skip lines with no LOG/CW call start.
                if (!callStartPat.matcher(raw).find()) continue;

                // ── Collect the full call block (may span multiple lines) ──────
                // We track string-literal state so parens inside format strings do
                // not confuse the depth count.
                StringBuilder blockSb = new StringBuilder();
                int depth = 0;
                boolean inStr = false, esc = false;

                for (int j = i; j < lines.size(); j++) {
                    String line = lines.get(j);
                    blockSb.append(line).append(" ");
                    for (char c : line.toCharArray()) {
                        if (esc)      { esc = false; continue; }
                        if (c == '\\') { esc = true; continue; }
                        if (c == '"') { inStr = !inStr; continue; }
                        if (!inStr) {
                            if (c == '(') depth++;
                            else if (c == ')') depth--;
                        }
                    }
                    if (depth <= 0) break;
                }
                String block = blockSb.toString();

                // ── Check each sensitive name ─────────────────────────────────
                for (String name : sensitiveNames) {
                    if (!block.contains(name)) continue;

                    int idx = 0;
                    while ((idx = block.indexOf(name, idx)) >= 0) {

                        // 1. Skip occurrences inside string literals (e.g., "CMS field
                        //    mapping …" or "… json_field …").
                        if (isInStringLiteral(block, idx)) { idx += name.length(); continue; }

                        // 2. Skip when the char immediately before the name is an
                        //    identifier part (e.g. "fieldNames" contains "field").
                        char cBefore = idx > 0 ? block.charAt(idx - 1) : ' ';
                        if (Character.isJavaIdentifierPart(cBefore)) { idx += name.length(); continue; }

                        // 3. For plain-identifier names (not ending with "()"), skip
                        //    when the char after is also an identifier part — e.g.,
                        //    "vehicleIdMap" contains "vehicleId".
                        if (!name.endsWith("()")) {
                            char cAfter = idx + name.length() < block.length()
                                    ? block.charAt(idx + name.length()) : ' ';
                            if (Character.isJavaIdentifierPart(cAfter)) {
                                idx += name.length(); continue;
                            }
                        }

                        // 3b. json's length or null check carries no car text.
                        if (name.equals("json")) {
                            String rest = block.substring(idx + name.length());
                            if (rest.startsWith(".length()") || rest.matches("(?s)^\\s*[=!]=\\s*null.*")) {
                                idx += name.length(); continue;
                            }
                        }

                        // 4. The name is a standalone identifier (or method call).
                        //    Verify it is inside a sanitize(…) expression.
                        if (!isInsideSanitize(block, idx)) {
                            String snippet = block.length() > 160
                                    ? block.substring(0, 160) + "…" : block;
                            violations.add(srcPath + ":" + (i + 1)
                                    + " — '" + name + "' not wrapped in sanitize(): "
                                    + snippet.replace("\n", "↵").trim());
                            break; // one violation per (block, name) is sufficient
                        }
                        idx += name.length();
                    }
                }
            }
        }

        assertTrue(
            "LOG/CW call sites with unwrapped sensitive args"
                + " (remove a sanitize() wrap to verify this test catches it):\n  "
                + String.join("\n  ", violations),
            violations.isEmpty());
    }

    /**
     * Security review Warning (ED:377): chained cause messages are sanitised, not printed raw by a trailing throwable.
     * Mutant: describeFailure without sanitize → fails.
     */
    @Test
    public void describe_failure_sanitises_every_cause() {
        Throwable t = new RuntimeException("car_time_guard evalsha failed",
                new IllegalStateException("ERR value VIN\nFORGED-LINE\u001b[31m"));
        String d = EventDrivenTelemetryProcessor.describeFailure(t);
        assertTrue(d, d.startsWith("RuntimeException: car_time_guard evalsha failed <- IllegalStateException: "));
        assertFalse("raw control character in: " + d, hasRawControlChar(d));
    }

    /**
     * No LOG/CW call in the two processors passes a bare exception as its last argument: log4j2 would print its stack
     * trace, chained cause messages included, unsanitised. Mutant: ED:377 back to {@code ..., e);} → fails.
     */
    @Test
    public void source_scan_no_trailing_throwable_argument() throws Exception {
        Pattern trailing = Pattern.compile("\\b(LOG|CW)\\.[a-z]+\\((?:.|\\n)*?,\\s*(e|ex|t|th|throwable|err)\\s*\\)\\s*;");
        List<String> violations = new ArrayList<>();
        for (String srcPath : new String[] {
                "src/main/java/com/cms/telemetry/FWTelemetryProcessor.java",
                "src/main/java/com/cms/telemetry/EventDrivenTelemetryProcessor.java"}) {
            List<String> lines = Files.readAllLines(Paths.get(srcPath), StandardCharsets.UTF_8);
            for (int i = 0; i < lines.size(); i++) {
                String line = lines.get(i);
                if (!line.contains("LOG.") && !line.contains("CW.")) continue;
                StringBuilder block = new StringBuilder(line);
                for (int j = i + 1; j < lines.size() && !block.toString().trim().endsWith(";") && j < i + 8; j++) {
                    block.append("\n").append(lines.get(j));
                }
                if (trailing.matcher(block).find()) violations.add(srcPath + ":" + (i + 1));
            }
        }
        assertTrue("LOG/CW calls with a trailing throwable: " + violations, violations.isEmpty());
    }
}

