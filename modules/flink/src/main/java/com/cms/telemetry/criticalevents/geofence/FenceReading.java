// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import java.io.Serializable;

/** One location reading for fence evaluation. Speed fields are read by T3.3. */
public final class FenceReading implements Serializable {
    private static final long serialVersionUID = 1L;

    final String vehicleId;
    final long carTimeMs;
    final Double lat;
    final Double lng;
    final Double speed;
    final String speedUnit;

    public FenceReading(String vehicleId, long carTimeMs, Double lat, Double lng) {
        this(vehicleId, carTimeMs, lat, lng, null, null);
    }

    public FenceReading(String vehicleId, long carTimeMs, Double lat, Double lng, Double speed, String speedUnit) {
        this.vehicleId = vehicleId;
        this.carTimeMs = carTimeMs;
        this.lat = lat;
        this.lng = lng;
        this.speed = speed;
        this.speedUnit = speedUnit;
    }

    static final double KPH_PER_MPH = 1.609344;

    /** True when there is a speed in a unit that can't be converted (anything but "mph" / "km/h"). */
    boolean speedUnitUnsupported() {
        return speed != null && !"mph".equals(speedUnit) && !"km/h".equals(speedUnit);
    }

    /** Speed in km/h, or null when there is no speed or its unit is unsupported. */
    Double speedKph() {
        if (speed == null || !Double.isFinite(speed)) return null;
        if ("km/h".equals(speedUnit)) return speed;
        if ("mph".equals(speedUnit)) return speed * KPH_PER_MPH;
        return null;
    }
}
