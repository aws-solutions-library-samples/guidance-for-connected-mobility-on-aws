// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import java.io.Serializable;
import java.util.Map;

/**
 * An action produced by {@link VehicleMovedEvaluator}. {@code closeStatus}: CLOSE "CLEARED" | "EXPIRED", OPEN null.
 * {@code evidence} is never null and never carries coordinates (S13).
 */
public final class MovedAction implements Serializable {
    private static final long serialVersionUID = 1L;

    public enum Kind { OPEN, CLOSE }

    public final Kind kind;
    public final String eventId;
    public final String form;
    public final long carTimeMs;
    public final String closeStatus;
    public final Map<String, Object> evidence;

    MovedAction(Kind kind, String eventId, String form, long carTimeMs, String closeStatus,
                Map<String, Object> evidence) {
        this.kind = kind;
        this.eventId = eventId;
        this.form = form;
        this.carTimeMs = carTimeMs;
        this.closeStatus = closeStatus;
        this.evidence = evidence;
    }
}
