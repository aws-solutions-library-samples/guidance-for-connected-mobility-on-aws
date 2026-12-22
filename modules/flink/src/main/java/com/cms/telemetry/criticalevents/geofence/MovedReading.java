// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import java.io.Serializable;

/**
 * One reading for {@link VehicleMovedEvaluator}. {@code ignitionOn}: signal 60, null = unknown (the reading does not
 * count). {@code speed} + {@code speedUnit} ("mph" | "km/h"): signal 66, null = unknown. {@code lat}/{@code lng} nullable.
 */
public final class MovedReading implements Serializable {
    private static final long serialVersionUID = 1L;

    final String vehicleId;
    final long carTimeMs;
    final Boolean ignitionOn;
    final Double speed;
    final String speedUnit;
    final Double lat;
    final Double lng;

    public MovedReading(String vehicleId, long carTimeMs, Boolean ignitionOn, Double speed, String speedUnit,
                        Double lat, Double lng) {
        this.vehicleId = vehicleId;
        this.carTimeMs = carTimeMs;
        this.ignitionOn = ignitionOn;
        this.speed = speed;
        this.speedUnit = speedUnit;
        this.lat = lat;
        this.lng = lng;
    }
}
