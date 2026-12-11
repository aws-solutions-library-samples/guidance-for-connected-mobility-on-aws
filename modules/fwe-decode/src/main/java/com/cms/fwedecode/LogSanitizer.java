package com.cms.fwedecode;

/**
 * Escapes control characters and bounds length to prevent log injection from
 * car-supplied strings (sync IDs, VINs, error messages).
 *
 * <p>Local copy of {@code CampaignSchemeValidator.sanitize} from
 * {@code modules/flink} (spec 2026-12-01-fwe-every-sample-stored F7.1a,
 * review W3 fix).  Kept in sync manually — the semantics must remain identical.
 */
final class LogSanitizer {

    private LogSanitizer() {}

    /**
     * Escapes ASCII control characters (code points 0x00-0x1F and 0x7F) as
     * backslash-u four-hex-digit sequences, and truncates to 300 characters,
     * to prevent log-line injection.
     */
    static String sanitize(String message) {
        if (message == null) return "(null)";
        StringBuilder sb = new StringBuilder(Math.min(message.length(), 300));
        for (int i = 0; i < message.length() && sb.length() < 300; i++) {
            char c = message.charAt(i);
            if (c < 0x20 || c == 0x7f) sb.append(String.format("\\u%04x", (int) c));
            else sb.append(c);
        }
        return sb.toString();
    }
}
