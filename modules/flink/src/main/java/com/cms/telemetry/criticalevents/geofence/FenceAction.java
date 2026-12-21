// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import java.io.Serializable;

/** An episode action produced by {@link FenceEvaluator}. CLOSE carries a status; OPEN of a gated rule carries the window label. */
public final class FenceAction implements Serializable {
    private static final long serialVersionUID = 1L;

    public enum Kind { OPEN, CLOSE, NOT_APPLICABLE }

    public final Kind kind;
    public final String eventId;
    public final String geofenceId;
    public final String fenceName;
    public final long carTimeMs;
    public final String closeStatus;
    public final String activeHours;
    public final String reason;
    public final Double peakSpeedKph;

    FenceAction(Kind kind, String eventId, String geofenceId, String fenceName, long carTimeMs, String closeStatus,
                String activeHours, String reason, Double peakSpeedKph) {
        this.kind = kind;
        this.eventId = eventId;
        this.geofenceId = geofenceId;
        this.fenceName = fenceName;
        this.carTimeMs = carTimeMs;
        this.closeStatus = closeStatus;
        this.activeHours = activeHours;
        this.reason = reason;
        this.peakSpeedKph = peakSpeedKph;
    }

    static FenceAction open(String eventId, FenceRow fence, long carTimeMs, String activeHours) {
        return new FenceAction(Kind.OPEN, eventId, fence.geofenceId, fence.name, carTimeMs, null, activeHours, null,
                null);
    }

    static FenceAction openSpeed(String eventId, FenceRow fence, long carTimeMs, String activeHours, double peakKph) {
        return new FenceAction(Kind.OPEN, eventId, fence.geofenceId, fence.name, carTimeMs, null, activeHours, null,
                peakKph);
    }

    static FenceAction notApplicable(String eventId, FenceRow fence, long carTimeMs, String reason) {
        return new FenceAction(Kind.NOT_APPLICABLE, eventId, fence.geofenceId, fence.name, carTimeMs, null, null,
                reason, null);
    }

    static FenceAction close(String eventId, String geofenceId, String fenceName, long carTimeMs, String status) {
        return new FenceAction(Kind.CLOSE, eventId, geofenceId, fenceName, carTimeMs, status, null, null, null);
    }

    /** D4 episode subject: {@code eventId@geofenceId}. */
    public String subject() { return FenceKeys.subject(eventId, geofenceId); }

    @Override
    public String toString() {
        return kind + " " + subject() + " @" + carTimeMs + (closeStatus == null ? "" : " " + closeStatus);
    }
}
