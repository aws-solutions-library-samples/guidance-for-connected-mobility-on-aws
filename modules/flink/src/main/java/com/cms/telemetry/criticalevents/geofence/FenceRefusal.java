// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import java.io.Serializable;

/** A fence (ruleType null) or one of its rules refused at load (spec D2/D3). */
public final class FenceRefusal implements Serializable {
    private static final long serialVersionUID = 1L;

    public final String geofenceId;
    /** null = the whole fence was refused. */
    public final String ruleType;
    public final String reason;

    public FenceRefusal(String geofenceId, String ruleType, String reason) {
        this.geofenceId = geofenceId;
        this.ruleType = ruleType;
        this.reason = reason;
    }

    /** Max chars of each field in {@link #toString}; the fields can echo row text. */
    static final int MAX_LOGGED_FIELD = 64;

    /** Log-safe: each field has control characters escaped and is capped, so row text can't forge a log line. */
    @Override
    public String toString() {
        return logSafe(geofenceId) + "/" + logSafe(ruleType) + ": " + logSafe(reason);
    }

    static String logSafe(String s) {
        if (s == null) return "null";
        StringBuilder b = new StringBuilder(Math.min(s.length(), MAX_LOGGED_FIELD) + 8);
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if (c == '\n') b.append("\\n");
            else if (c == '\r') b.append("\\r");
            else if (c == '\t') b.append("\\t");
            else if (Character.isISOControl(c) || Character.getType(c) == Character.FORMAT
                    || Character.getType(c) == Character.LINE_SEPARATOR
                    || Character.getType(c) == Character.PARAGRAPH_SEPARATOR) {
                b.append(String.format("\\u%04x", (int) c));
            } else b.append(c);
        }
        return b.length() <= MAX_LOGGED_FIELD ? b.toString() : b.substring(0, MAX_LOGGED_FIELD) + "...";
    }
}
