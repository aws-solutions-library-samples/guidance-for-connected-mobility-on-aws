# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""D8 live-vehicle campaign signal set — side-effect-free module.

This module is the single source of truth for the set of VSS fully-qualified
names (FQNs) that every live FleetWise car must collect (spec § D8).

It has **no** module-level side effects: no boto3 session, no STS call, no
``import cantools``, no subprocess.  Both ``seed_decoder_and_campaign.py``
and ``live_vehicle_campaign.py`` import from here so tests can load the list
without running AWS setup.

Each FQN must:
  1. Appear as a value in ``seed_decoder_and_campaign._SIGNAL_FQN`` (the
     decoder manifest maps some CAN signal to that path).
  2. Have a matching row in ``cms-{stage}-signal-catalog`` with ``signal_id``
     and ``json_field`` (resolved at write time by ``live_vehicle_campaign``).

Spec ref:  ``.kiro/specs/2026-10-22-vehicle-data-consistency/`` § D8
"""
from __future__ import annotations

# Shared collection period for the live-vehicle campaign.
# Used by both live_vehicle_campaign.py (RUNNING rows) and
# seed_decoder_and_campaign.seed_live_campaign_template() (the template row)
# so that no literal 30 s or 15 s value can drift between the two writers.
# F25.7: reduced from 30 000 ms to 15 000 ms.
LIVE_CAMPAIGN_PERIOD_MS: int = 15_000

# Shared collection-scheme dict — single source of truth for *both* the type
# and the period so that neither field can drift independently.
# Both writers (seed_decoder_and_campaign.seed_live_campaign_template and
# live_vehicle_campaign._write_campaign_row) import and use this dict.
# Tests pin the whole dict so a type-swap (e.g. CONDITION_BASED, M16) is caught.
LIVE_CAMPAIGN_SCHEME: dict = {
    "type": "TIME_BASED",
    "periodMs": LIVE_CAMPAIGN_PERIOD_MS,
}

# D8 signal set — one FQN per signal, in catalog FQN form.
# The two signals that were incorrectly renamed in commit 6760e023b are
# restored to their catalog FQNs here (S-C5 fix):
#   ChargingIsCharging → Vehicle.Powertrain.TractionBattery.Charging.IsCharging
#   TemperatureAverage → Vehicle.Powertrain.TractionBattery.Temperature.Average
D8_LIVE_CAMPAIGN_SIGNALS: tuple[str, ...] = (
    # Position
    "Vehicle.CurrentLocation.Latitude",
    "Vehicle.CurrentLocation.Longitude",
    # Speed
    "Vehicle.Speed",
    # Odometer
    "Vehicle.Powertrain.Odometer",
    # State of charge
    "Vehicle.Powertrain.EV.StateOfCharge",
    # Charging state (CAN ChargingIsCharging — catalog FQN)
    "Vehicle.Powertrain.TractionBattery.Charging.IsCharging",
    # Charging rate (CAN ChargingChargeRate)
    "Vehicle.Powertrain.TractionBattery.Charging.ChargeRate",
    # Tire pressures — four corners
    "Vehicle.Tires.FL.Pressure",
    "Vehicle.Tires.FR.Pressure",
    "Vehicle.Tires.RL.Pressure",
    "Vehicle.Tires.RR.Pressure",
    # Tire tread depths — four corners (CAN TireTreadFL/FR/RL/RR)
    "Vehicle.Tires.FL.TreadDepth",
    "Vehicle.Tires.FR.TreadDepth",
    "Vehicle.Tires.RL.TreadDepth",
    "Vehicle.Tires.RR.TreadDepth",
    # Doors — row 1 left/right, row 2 left/right, each open + locked
    "Vehicle.Cabin.Door.Row1.Left.IsOpen",
    "Vehicle.Cabin.Door.Row1.Left.IsLocked",
    "Vehicle.Cabin.Door.Row1.Right.IsOpen",
    "Vehicle.Cabin.Door.Row1.Right.IsLocked",
    "Vehicle.Cabin.Door.Row2.Left.IsOpen",
    "Vehicle.Cabin.Door.Row2.Left.IsLocked",
    "Vehicle.Cabin.Door.Row2.Right.IsOpen",
    "Vehicle.Cabin.Door.Row2.Right.IsLocked",
    # Trunk, charge door
    "Vehicle.Body.TrunkLocked",
    "Vehicle.Body.ChargeDoor.IsOpen",
    # Ignition, remote start
    "Vehicle.Powertrain.IgnitionOn",
    "Vehicle.Powertrain.RemoteStart.IsActive",
    # Engine coolant temperature (CAN CoolantTemp)
    "Vehicle.Powertrain.Engine.CoolantTemp",
    # Battery temperature (CAN TemperatureAverage — catalog FQN)
    "Vehicle.Powertrain.TractionBattery.Temperature.Average",
    # Tire temperature max — CAN TireTemperatureMax → FQN Vehicle.Chassis.Tire.TemperatureMax
    # (seed_decoder_and_campaign.py _SIGNAL_FQN line 212, json_field='tire_temp_max').
    # The drive path sets tireTempMaxExp → CAN 0x1B9 TireTemperatureMax on every tick.
    # FleetWise decodes it as signal 211 and writes it under json_field 'tire_temp_max',
    # so no alias in vehicle_values.py is required.
    # Added F25.7: tire temperature is now actively collected every 15 s.
    "Vehicle.Chassis.Tire.TemperatureMax",
    # Per-wheel tire temperatures — signals 197/200/203/206 (spec 2026-12-08-critical-events-engine D10)
    "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Temperature",   # ID 197 TireTempFrontLeft
    "Vehicle.Chassis.Axle.Row1.Wheel.Right.Tire.Temperature",  # ID 200 TireTempFrontRight
    "Vehicle.Chassis.Axle.Row2.Wheel.Left.Tire.Temperature",   # ID 203 TireTempRearLeft
    "Vehicle.Chassis.Axle.Row2.Wheel.Right.Tire.Temperature",  # ID 206 TireTempRearRight
)
