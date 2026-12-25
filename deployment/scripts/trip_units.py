# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Trip storage units for seed scripts.

Trips store distance in km and speed in km/h, the units the Flink
TripProcessor writes. The UI converts to miles/mph for display
(modules/cms_ui/source/frontend/src/utils/units.ts). Seed scripts that think
in miles convert at the row boundary with these helpers and stamp
DISTANCE_UNIT_ATTR so a migration can tell converted rows apart.

issues/2026-10-01-cms-ig-capture-defects/
"""
KM_PER_MILE = 1.609344

# Attribute stamped on seeded trip rows whose distance/speed are km and km/h.
DISTANCE_UNIT_ATTR = "distanceUnit"
DISTANCE_UNIT_KM = "km"


def mi_to_km(miles: float) -> float:
    return float(miles) * KM_PER_MILE


def mph_to_kmh(mph: float) -> float:
    return float(mph) * KM_PER_MILE
