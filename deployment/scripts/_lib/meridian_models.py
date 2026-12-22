# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Which Meridian model a seeded demo car names (spec ``.kiro/specs/2026-12-07-retire-cms-fleet-model`` D2, T2.2).

Seeds that write vehicle rows directly used to name ``CMS-FLEET-MODEL`` (or the non-existent ``CMS-Fleet-Default``).
Every car now names the Meridian model whose powertrain matches its ``fuelType``; for an EV the body style picks the
line. The car's own display ``make``/``model`` strings are the seeds' business and don't change.

    model_for(fuel_type, vehicle_type) -> str
"""
from __future__ import annotations

import os
import sys

_SCRIPTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

#: Non-EV powertrains: one Meridian line each.
BY_POWERTRAIN = {
    "ICE_GASOLINE": "MERIDIAN-MISTRAL",
    "ICE_DIESEL": "MERIDIAN-SIROCCO",
    "HYBRID": "MERIDIAN-AZIMUTH",
}
#: EV lines by body style (lower-cased ``vehicleType``); any other body style gets the default EV line.
EV_BY_BODY = {"sedan": "MERIDIAN-CRESTWIND", "van": "MERIDIAN-ZEPHYR", "suv": "MERIDIAN-WINDROSE"}
EV_DEFAULT = "MERIDIAN-WINDROSE"


def model_for(fuel_type: str, vehicle_type: str = "") -> str:
    """The Meridian model name for a car. ``ValueError`` for a ``fuelType`` outside the four profile values."""
    from powertrain_profiles import get_profile_for_fuel_type  # noqa: PLC0415

    profile = get_profile_for_fuel_type(fuel_type)   # ValueError on anything but electric/hybrid/gasoline/diesel
    if profile == "EV":
        return EV_BY_BODY.get(str(vehicle_type or "").strip().lower(), EV_DEFAULT)
    return BY_POWERTRAIN[profile]
