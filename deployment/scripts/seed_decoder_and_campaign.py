#!/usr/bin/env python3
"""
Seed decoder manifest and default campaign for FWE checkin sync.
Run after deploying the storage stack.

Usage:
    python3 seed_decoder_and_campaign.py
    AWS_PROFILE=myprofile DEPLOYMENT_STAGE=prod python3 seed_decoder_and_campaign.py
    python3 seed_decoder_and_campaign.py --obd-templates-only   # OBD default templates only (after the edge seeder)
"""
import boto3
import json
import os
import base64
import time

try:
    import zstandard
except ImportError:
    print("Installing zstandard...")
    import subprocess, sys
    subprocess.check_call([sys.executable, "-m", "pip", "install", "zstandard", "-q"])
    import zstandard

PROFILE = os.environ.get('AWS_PROFILE', 'default')
STAGE = os.environ.get('DEPLOYMENT_STAGE', 'dev')
REGION = os.environ.get('AWS_REGION', 'us-east-1')

session = boto3.Session(profile_name=PROFILE, region_name=REGION)
dynamodb = session.resource('dynamodb')
s3 = session.client('s3')

DECODER_TABLE = f'cms-{STAGE}-decoder-manifest'
DECODER_NAME = 'cms-fleet-v3'
DECODER_VERSION = '1'
CAMPAIGN_NAME = 'cms-fleet-telemetry-30s'
ACCOUNT = session.client('sts').get_caller_identity()['Account']
CAMPAIGN_BUCKET = f'cms-{STAGE}-transform-manifests-{REGION}-{ACCOUNT}'

# ── CAN Signal Definitions — loaded from DBC (single source of truth) ─────
DBC_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                        'services', 'simulation', 'can', 'cms-fleet.dbc')

try:
    import cantools
except ImportError:
    import subprocess, sys
    subprocess.check_call([sys.executable, "-m", "pip", "install", "cantools", "-q"])
    import cantools

# Map DBC signal names → VSS-style fully qualified names
_SIGNAL_FQN = {
    'VehicleSpeed': 'Vehicle.Speed', 'EngineRPM': 'Vehicle.Powertrain.CombustionEngine.Speed',
    'EngineTemp': 'Vehicle.CMS.Powertrain.Engine.Temperature', 'IgnitionOn': 'Vehicle.CMS.Powertrain.IgnitionOn',
    'OilPressure': 'Vehicle.Powertrain.CombustionEngine.EOP', 'EngineLoad': 'Vehicle.CMS.Powertrain.Engine.Load',
    'CoolantTemp': 'Vehicle.Powertrain.CombustionEngine.EngineCoolant.Temperature',
    'Odometer': 'Vehicle.TraveledDistance',
    'TransmissionTemp': 'Vehicle.Powertrain.Transmission.Temperature',
    'AlarmArmed': 'Vehicle.CMS.Body.Alarm.Armed',
    'AEBActivation': 'Vehicle.CMS.ADAS.AEB.Active', 'ABSActivation': 'Vehicle.ADAS.ABS.IsEngaged',
    'ESCActivation': 'Vehicle.ADAS.ESC.IsEngaged',
    'TractionControl': 'Vehicle.ADAS.TCS.IsEnabled',
    'BatteryVoltage': 'Vehicle.LowVoltageBattery.CurrentVoltage',
    'FuelLevel': 'Vehicle.Powertrain.FuelSystem.RelativeLevel',
    'Heading': 'Vehicle.CMS.Navigation.Heading',
    'OilLife': 'Vehicle.CMS.Maintenance.OilLife', 'BrakeWear': 'Vehicle.CMS.Maintenance.BrakeWear',
    'FilterLife': 'Vehicle.CMS.Maintenance.FilterLife',
    'ACCIsActive': 'Vehicle.CMS.ADAS.ACC.IsActive',
    'ACCTargetDistance': 'Vehicle.ADAS.CruiseControl.AdaptiveDistanceSet',
    'AEBIsEngaged': 'Vehicle.CMS.ADAS.AEB.IsEngaged',
    'LeftIsWarning': 'Vehicle.CMS.ADAS.BSD.Left.IsWarning',
    'RightIsWarning': 'Vehicle.CMS.ADAS.BSD.Right.IsWarning',
    'CruiseControlIsActive': 'Vehicle.ADAS.CruiseControl.IsActive',
    'CruiseControlSpeedSet': 'Vehicle.ADAS.CruiseControl.SpeedSet',
    'DriverMonitoringAttentionLevel': 'Vehicle.Driver.AttentiveProbability',
    'DriverMonitoringIsDrowsy': 'Vehicle.CMS.ADAS.DriverMonitoring.IsDrowsy',
    'FCWIsWarning': 'Vehicle.CMS.ADAS.FCW.IsWarning',
    'ADASFollowingDistance': 'Vehicle.CMS.ADAS.FollowingDistance',
    # Frame 321's time gap behind the car ahead, seconds (1406; T3.11 split it from FollowingDistance's metres).
    'FollowingTimeGap': 'Vehicle.ADAS.ObstacleDetection.Front.Center.TimeGap',
    'LaneDepartureDetectionIsActive': 'Vehicle.ADAS.LaneDepartureDetection.IsEnabled',
    'LaneDepartureDetectionIsWarning': 'Vehicle.ADAS.LaneDepartureDetection.IsWarning',
    'FrontDistance': 'Vehicle.ADAS.ObstacleDetection.Front.Center.Distance',
    'ParkingAssistIsActive': 'Vehicle.CMS.ADAS.ParkingAssist.IsActive',
    'RearDistance': 'Vehicle.ADAS.ObstacleDetection.Rear.Center.Distance',
    'SafetyHarshAcceleration': 'Vehicle.CMS.ADAS.Safety.HarshAcceleration',
    'SafetyHarshBraking': 'Vehicle.CMS.ADAS.Safety.HarshBraking',
    'SafetyHarshTurn': 'Vehicle.CMS.ADAS.Safety.HarshTurn',
    'SafetySpeedViolation': 'Vehicle.CMS.ADAS.Safety.SpeedViolation',
    'ADASSpeedLimit': 'Vehicle.CMS.ADAS.SpeedLimit',
    'StabilityControlActive': 'Vehicle.ADAS.ESC.IsEnabled',
    'TSRRecognizedSign': 'Vehicle.CMS.ADAS.TSR.RecognizedSign',
    'TSRSpeedLimit': 'Vehicle.CMS.ADAS.TSR.SpeedLimit',
    'Acceleration2': 'Vehicle.Acceleration.Longitudinal',
    'AccelerationLateral': 'Vehicle.Acceleration.Lateral',
    'AlarmIsTriggered': 'Vehicle.CMS.Body.Alarm.IsTriggered',
    'AlarmPanicMode': 'Vehicle.CMS.Body.Alarm.PanicMode',
    'ChargeDoorIsOpen': 'Vehicle.Powertrain.TractionBattery.Charging.ChargingPort.AnyPosition.IsFlapOpen',
    'FuelDoorIsOpen': 'Vehicle.Powertrain.FuelSystem.IsFuelPortFlapOpen',
    'HoodIsOpen': 'Vehicle.Body.Hood.IsOpen',
    'HornActive': 'Vehicle.Body.Horn.IsActive',
    'KeylessEntryProximity': 'Vehicle.CMS.Body.KeylessEntry.Proximity',
    'HighIsOn': 'Vehicle.Body.Lights.Beam.High.IsOn',
    'FrontIsOn': 'Vehicle.Body.Lights.Fog.Front.IsOn',
    'RearIsOn': 'Vehicle.Body.Lights.Fog.Rear.IsOn',
    'HazardIsSignaling': 'Vehicle.Body.Lights.Hazard.IsSignaling',
    'HeadlightsMode': 'Vehicle.Body.Lights.LightSwitch',
    'LightsTurnSignalActive': 'Vehicle.CMS.Body.Lights.TurnSignal.Active',
    'MirrorsAllFolded': 'Vehicle.CMS.Body.Mirrors.AllFolded',
    'LeftIsFolded': 'Vehicle.Body.Mirrors.DriverSide.IsFolded',
    'LeftIsHeatingOn': 'Vehicle.Body.Mirrors.DriverSide.IsHeatingOn',
    'RightIsFolded': 'Vehicle.Body.Mirrors.PassengerSide.IsFolded',
    'RightIsHeatingOn': 'Vehicle.Body.Mirrors.PassengerSide.IsHeatingOn',
    'SunroofPosition': 'Vehicle.Cabin.Sunroof.Position',
    'ShadePosition': 'Vehicle.Cabin.Sunroof.Shade.Position',
    'RearIsLocked': 'Vehicle.Body.Trunk.Rear.IsLocked',
    'RearIsOpen': 'Vehicle.Body.Trunk.Rear.IsOpen',
    'WasherFluidLevel': 'Vehicle.Body.Windshield.Front.WasherFluid.Level',
    'WipingIsWiping': 'Vehicle.Body.Windshield.Front.Wiping.System.IsWiping',
    'WipingMode': 'Vehicle.CMS.Body.Windshield.Front.Wiping.Mode',
    'RearWipingIsWiping': 'Vehicle.Body.Windshield.Rear.Wiping.System.IsWiping',
    'DoorAllLocked': 'Vehicle.CMS.Cabin.Door.AllLocked',
    'LeftIsChildLockActive': 'Vehicle.Cabin.Door.Row1.DriverSide.IsChildLockActive',
    'LeftIsLocked': 'Vehicle.Cabin.Door.Row1.DriverSide.IsLocked',
    'LeftIsOpen': 'Vehicle.Cabin.Door.Row1.DriverSide.IsOpen',
    'WindowPosition': 'Vehicle.Cabin.Door.Row1.DriverSide.Window.Position',
    'RightIsChildLockActive': 'Vehicle.Cabin.Door.Row1.PassengerSide.IsChildLockActive',
    'RightIsLocked': 'Vehicle.Cabin.Door.Row1.PassengerSide.IsLocked',
    'RightIsOpen': 'Vehicle.Cabin.Door.Row1.PassengerSide.IsOpen',
    'RightWindowPosition': 'Vehicle.Cabin.Door.Row1.PassengerSide.Window.Position',
    'Row2LeftIsChildLockActive': 'Vehicle.Cabin.Door.Row2.DriverSide.IsChildLockActive',
    'Row2LeftIsLocked': 'Vehicle.Cabin.Door.Row2.DriverSide.IsLocked',
    'Row2LeftIsOpen': 'Vehicle.Cabin.Door.Row2.DriverSide.IsOpen',
    'LeftWindowPosition': 'Vehicle.Cabin.Door.Row2.DriverSide.Window.Position',
    'Row2RightIsChildLockActive': 'Vehicle.Cabin.Door.Row2.PassengerSide.IsChildLockActive',
    'Row2RightIsLocked': 'Vehicle.Cabin.Door.Row2.PassengerSide.IsLocked',
    'Row2RightIsOpen': 'Vehicle.Cabin.Door.Row2.PassengerSide.IsOpen',
    'RightWindowPosition2': 'Vehicle.Cabin.Door.Row2.PassengerSide.Window.Position',
    'HVACActive': 'Vehicle.CMS.Cabin.HVAC.Active',
    'HVACCabinTemperature': 'Vehicle.Cabin.HVAC.AmbientAirTemperature',
    'HVACIsFrontDefrosterActive': 'Vehicle.Cabin.HVAC.IsFrontDefrosterActive',
    'HVACIsRearDefrosterActive': 'Vehicle.Cabin.HVAC.IsRearDefrosterActive',
    'HVACIsRecirculationActive': 'Vehicle.Cabin.HVAC.IsRecirculationActive',
    'HVACMode': 'Vehicle.CMS.Cabin.HVAC.Mode',
    'HVACRemotePreconditioning': 'Vehicle.CMS.Cabin.HVAC.RemotePreconditioning',
    'LeftFanSpeed': 'Vehicle.Cabin.HVAC.Station.Row1.Driver.FanSpeed',
    'LeftTemperature': 'Vehicle.Cabin.HVAC.Station.Row1.Driver.Temperature',
    'RightTemperature': 'Vehicle.Cabin.HVAC.Station.Row1.Passenger.Temperature',
    'HVACTargetTemperature': 'Vehicle.CMS.Cabin.HVAC.TargetTemperature',
    'InfotainmentNavigationActive': 'Vehicle.CMS.Cabin.Infotainment.Navigation.Active',
    'InfotainmentPhoneConnected': 'Vehicle.CMS.Cabin.Infotainment.PhoneConnected',
    'AmbientLightColor': 'Vehicle.CMS.Cabin.Lights.AmbientLight.Color',
    'LightsIsGloveBoxOn': 'Vehicle.CMS.Cabin.Lights.IsGloveBoxOn',
    'DriverHeatingLevel': 'Vehicle.Cabin.Seat.Row1.DriverSide.HeatingCooling',
    'LeftVentilation': 'Vehicle.CMS.Cabin.Seat.Row1.Left.Ventilation',
    'RightHeating': 'Vehicle.Cabin.Seat.Row1.PassengerSide.HeatingCooling',
    'DriverFastened': 'Vehicle.Cabin.Seat.Row1.DriverSide.IsBelted',
    'SteeringWheelHeating': 'Vehicle.Chassis.SteeringWheel.HeatingCooling',
    'WindowsAllClosed': 'Vehicle.CMS.Cabin.Windows.AllClosed',
    'TirePressure': 'Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure',
    'TireTemperature': 'Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.AirTemperature',
    'TireTreadDepth': 'Vehicle.CMS.Chassis.Axle.Row1.Wheel.Left.Tire.TreadDepth',
    'RightTirePressure': 'Vehicle.Chassis.Axle.Row1.Wheel.Right.Tire.Pressure',
    'RightTireTemperature': 'Vehicle.Chassis.Axle.Row1.Wheel.Right.Tire.AirTemperature',
    'RightTireTreadDepth': 'Vehicle.CMS.Chassis.Axle.Row1.Wheel.Right.Tire.TreadDepth',
    'LeftTirePressure': 'Vehicle.Chassis.Axle.Row2.Wheel.Left.Tire.Pressure',
    'LeftTireTemperature': 'Vehicle.Chassis.Axle.Row2.Wheel.Left.Tire.AirTemperature',
    'LeftTireTreadDepth': 'Vehicle.CMS.Chassis.Axle.Row2.Wheel.Left.Tire.TreadDepth',
    'RightTirePressure2': 'Vehicle.Chassis.Axle.Row2.Wheel.Right.Tire.Pressure',
    'RightTireTemperature2': 'Vehicle.Chassis.Axle.Row2.Wheel.Right.Tire.AirTemperature',
    'RightTireTreadDepth2': 'Vehicle.CMS.Chassis.Axle.Row2.Wheel.Right.Tire.TreadDepth',
    'BrakeAirPressure': 'Vehicle.CMS.Chassis.Brake.AirPressure',
    'BrakeHydraulicPressure': 'Vehicle.CMS.Chassis.Brake.HydraulicPressure',
    'ParkingBrakeActive': 'Vehicle.Chassis.ParkingBrake.IsEngaged',
    'TireTemperatureMax': 'Vehicle.CMS.Chassis.Tire.TemperatureMax',
    'BluetoothPairedDevices': 'Vehicle.CMS.Connectivity.Bluetooth.PairedDevices',
    'CellularNetworkType': 'Vehicle.CMS.Connectivity.Cellular.NetworkType',
    'CellularSignalStrength': 'Vehicle.CMS.Connectivity.Cellular.SignalStrength',
    'OTAIsUpdateAvailable': 'Vehicle.CMS.Connectivity.OTA.IsUpdateAvailable',
    'OTAUpdateProgress': 'Vehicle.CMS.Connectivity.OTA.UpdateProgress',
    'ConnectivitySoftwareVersion': 'Vehicle.CMS.Connectivity.SoftwareVersion',
    'WiFiConnected': 'Vehicle.CMS.Connectivity.WiFi.Connected',
    'Deceleration2': 'Vehicle.CMS.Deceleration',
    'DiagnosticsDTCActive': 'Vehicle.CMS.Diagnostics.DTCActive',
    'ExteriorAirTemperature': 'Vehicle.Exterior.AirTemperature',
    'ExteriorBarometricPressure': 'Vehicle.Exterior.AirPressure',
    'ExteriorHumidity': 'Vehicle.Exterior.Humidity',
    'ExteriorLightIntensity': 'Vehicle.CMS.Exterior.LightIntensity',
    'ExteriorRainIntensity': 'Vehicle.Exterior.PrecipitationIntensity',
    'CurfewEndTime': 'Vehicle.CMS.Fleet.Curfew.EndTime',
    'CurfewIsActive': 'Vehicle.CMS.Fleet.Curfew.IsActive',
    'CurfewIsViolated': 'Vehicle.CMS.Fleet.Curfew.IsViolated',
    'CurfewStartTime': 'Vehicle.CMS.Fleet.Curfew.StartTime',
    'FleetFindMyVehicle': 'Vehicle.CMS.Fleet.FindMyVehicle',
    'CenterLatitude': 'Vehicle.CMS.Fleet.Geofence.Center.Latitude',
    'CenterLongitude': 'Vehicle.CMS.Fleet.Geofence.Center.Longitude',
    'Latitude': 'Vehicle.CurrentLocation.Latitude',
    'Longitude': 'Vehicle.CurrentLocation.Longitude',
    'GeofenceIsActive': 'Vehicle.CMS.Fleet.Geofence.IsActive',
    'GeofenceIsViolated': 'Vehicle.CMS.Fleet.Geofence.IsViolated',
    'GeofenceRadius': 'Vehicle.CMS.Fleet.Geofence.Radius',
    'ImmobilizerIsActive': 'Vehicle.CMS.Fleet.Immobilizer.IsActive',
    'FleetSpeedLimit': 'Vehicle.CMS.Fleet.SpeedLimit',
    'SpeedLimitIsViolated': 'Vehicle.CMS.Fleet.SpeedLimit.IsViolated',
    'ValetModeIsActive': 'Vehicle.CMS.Fleet.ValetMode.IsActive',
    'ValetModeSpeedLimit': 'Vehicle.CMS.Fleet.ValetMode.SpeedLimit',
    'AlternatorVoltage': 'Vehicle.CMS.Powertrain.Alternator.Voltage',
    'BatteryRegenPower': 'Vehicle.CMS.Powertrain.Battery.RegenPower',
    'CombustionEngineCatalystTemperature': 'Vehicle.CMS.Powertrain.CombustionEngine.CatalystTemperature',
    'CombustionEngineExhaustGasTemperature': 'Vehicle.CMS.Powertrain.CombustionEngine.ExhaustGasTemperature',
    'CombustionEngineIntakeAirTemperature': 'Vehicle.CMS.Powertrain.CombustionEngine.IntakeAirTemperature',
    'CombustionEngineThrottlePosition': 'Vehicle.Powertrain.CombustionEngine.TPS',
    'CombustionEngineTurboBoostPressure': 'Vehicle.CMS.Powertrain.CombustionEngine.TurboBoostPressure',
    'RegenerativeBrakingLevel': 'Vehicle.CMS.Powertrain.ElectricMotor.RegenerativeBraking.Level',
    'ElectricMotorSpeed': 'Vehicle.Powertrain.ElectricMotor.Rear.Speed',
    'ElectricMotorTemperature': 'Vehicle.Powertrain.ElectricMotor.Rear.Temperature',
    'ElectricMotorTorque': 'Vehicle.Powertrain.ElectricMotor.Rear.Torque',
    'PowertrainEngineHoursTotal': 'Vehicle.Powertrain.CombustionEngine.EngineHours',
    'EngineIdleHoursTotal': 'Vehicle.Powertrain.CombustionEngine.IdleHours',
    'FuelSystemFuelRate': 'Vehicle.CMS.Powertrain.FuelSystem.FuelRate',
    'FuelSystemFuelType': 'Vehicle.CMS.Powertrain.FuelSystem.FuelType',
    'FuelSystemPressure': 'Vehicle.CMS.Powertrain.FuelSystem.Pressure',
    'RemoteStartIsActive': 'Vehicle.CMS.Powertrain.RemoteStart.IsActive',
    'ChargingChargeLimit': 'Vehicle.Powertrain.TractionBattery.Charging.ChargeLimit',
    'ChargingChargeRate': 'Vehicle.Powertrain.TractionBattery.CurrentPower',
    'ChargingChargeType': 'Vehicle.CMS.Powertrain.TractionBattery.Charging.ChargeType',
    'ChargingIsCharging': 'Vehicle.Powertrain.TractionBattery.Charging.IsCharging',
    'ChargingScheduledTime': 'Vehicle.CMS.Powertrain.TractionBattery.Charging.ScheduledTime',
    'ChargingStartStop': 'Vehicle.Powertrain.TractionBattery.Charging.StartStopCharging',
    'ChargingTimeToComplete': 'Vehicle.Powertrain.TractionBattery.Charging.TimeToComplete',
    'TractionBatteryCurrent': 'Vehicle.Powertrain.TractionBattery.CurrentCurrent',
    'TractionBatteryEnergyConsumed': 'Vehicle.CMS.Powertrain.TractionBattery.EnergyConsumed',
    'TractionBatteryRange': 'Vehicle.Powertrain.TractionBattery.Range',
    'StateOfChargeCurrent': 'Vehicle.Powertrain.TractionBattery.StateOfCharge.Current',
    'TractionBatteryStateOfHealth': 'Vehicle.Powertrain.TractionBattery.StateOfHealth',
    'TemperatureAverage': 'Vehicle.Powertrain.TractionBattery.Temperature.Average',
    'TemperatureMax': 'Vehicle.Powertrain.TractionBattery.Temperature.Max',
    'TractionBatteryVoltage': 'Vehicle.Powertrain.TractionBattery.CurrentVoltage',
    'TransmissionCurrentGear': 'Vehicle.Powertrain.Transmission.CurrentGear',
    'TransmissionDriveMode': 'Vehicle.CMS.Powertrain.Transmission.DriveMode',
    'TransmissionGearPosition': 'Vehicle.CMS.Powertrain.Transmission.GearPosition',
    'TypeIsEV': 'Vehicle.CMS.Powertrain.Type.IsEV',
    'SafetyAirbagWarning': 'Vehicle.CMS.Safety.Airbag.Warning',
    'DriverPhoneUsage': 'Vehicle.CMS.Safety.Driver.PhoneUsage',
    'DriverSeatbeltViolation': 'Vehicle.CMS.Safety.Driver.SeatbeltViolation',

    # Frame 457 — DIAG_FAULT_STATUS (IDs 300-323, T6.2/T6.3)
    'ABSFaultStatus':               'Vehicle.ADAS.ABS.IsError',
    'LightingSystemFault':          'Vehicle.CMS.Body.Lights.SystemFault',
    'SteeringSystemFault':          'Vehicle.CMS.Chassis.Steering.FaultStatus',
    'PCMFaultStatus':               'Vehicle.CMS.Diagnostics.PCM.FaultStatus',
    'TransmissionFaultStatus':      'Vehicle.CMS.Powertrain.Transmission.FaultStatus',
    'BrakeSystemFault':             'Vehicle.CMS.Chassis.Brake.SystemFault',
    'TractionControlFaultStatus':   'Vehicle.ADAS.TCS.IsError',
    'EvapLeakDetected':             'Vehicle.CMS.Powertrain.Emissions.EVAP.LeakDetected',
    'PCMCommStatus':                'Vehicle.CMS.Diagnostics.PCM.CommStatus',
    'ECMDataValid':                 'Vehicle.CMS.Diagnostics.ECM.DataValid',
    'ECUInternalFault':             'Vehicle.CMS.Diagnostics.ECU.InternalFault',
    'PowertrainMalfunctionStatus':  'Vehicle.CMS.Powertrain.MalfunctionStatus',
    'ChargeSystemFault':            'Vehicle.CMS.Powertrain.TractionBattery.Charging.FaultStatus',
    'WheelSpeedSensorLFFault':      'Vehicle.CMS.Chassis.Axle.Row1.Wheel.Left.WheelSpeedSensor.Fault',
    'WheelSpeedSensorRFFault':      'Vehicle.CMS.Chassis.Axle.Row1.Wheel.Right.WheelSpeedSensor.Fault',
    'WaterInFuelStatus':            'Vehicle.CMS.Powertrain.FuelSystem.WaterInFuel',
    'CamshaftSensorFault':          'Vehicle.CMS.Powertrain.Engine.CamshaftSensor.Fault',
    'TrailerBrakeDisconnected':     'Vehicle.CMS.Chassis.Trailer.Brake.FaultStatus',
    'MisfireCount':                 'Vehicle.CMS.Powertrain.Engine.MisfireCount',
    'FuelMixtureBank1':             'Vehicle.CMS.Powertrain.Engine.FuelMixtureBank1',
    'CatalystEfficiency':           'Vehicle.CMS.Powertrain.Emissions.CatalystEfficiency',
    'BrakeFluidLevel':              'Vehicle.CMS.Chassis.Brake.FluidLevel',

    # Frame 458 — CMS_UPLOAD_REQUEST (ID 1350, T3.2b)
    'StoredDataUploadRequest':      'Vehicle.CMS.StoredDataUploadRequest',

    # Frame 459 — CrashStatus (ID 1407, spec 2026-12-10-critical-events-stage-2 D10)
    'CrashDetected':                'Vehicle.CMS.Safety.CrashDetected',

    # Frame 460 — WheelVibration (ID 1401, spec 2026-12-10-critical-events-stage-2: tire_blowout, wheel_vibration_severe)
    'WheelVibration':               'Vehicle.CMS.Chassis.WheelVibration',
}

# DBC signals that get no decoder row and no FQN (spec 2026-12-07-vss-6-1-signal-alignment D10, T3.9): each one's
# catalog ID was merged into a canonical ID that another DBC signal already decodes ("a model that decodes both CAN
# signals keeps the canonical's decoder and drops the other"). cleanup-6.1.json `decoder_from` makes 243 decode
# `Odometer` (frame 258) and 257 decode `CoolantTemp` (frame 257); their own `Odometer2` and `EngineCoolantTemperature`
# (frames 424/425) left the DBC at T3.11, so they are in neither table. The signals below stay
# in the DBC and on the simulator's bus; a DBC signal in neither this set nor _SIGNAL_FQN is still refused.
_NOT_DECODED = frozenset({
    'AEBIsActive', 'Acceleration', 'AirPressure', 'AirbagSystemFault', 'AirbagWarning', 'AlternatorOutput',
    'BatteryHVVoltage', 'BatteryStateOfCharge', 'BluetoothDevices', 'BodyTrunkLocked', 'CabinTemp', 'CruiseControl',
    'DTCCodesActive', 'Deceleration', 'EngineHoursTotal', 'EngineIntakeAirTemperature',
    'FollowingDistance', 'FuelRate', 'GearPosition', 'HVACAmbientAirTemperature', 'HVACOn', 'HVBatteryVoltage',
    'HarshAcceleration', 'HarshBraking', 'HarshTurn', 'HazardActive', 'HazardLights', 'HeadlightMode', 'Headlights',
    'HydraulicPressure', 'IdleHoursTotal', 'IntakeAirTemp', 'IsEV', 'KeylessEntry', 'LateralG', 'LeftHeating',
    'LightsHazardActive', 'MILFaultStatus', 'NavigationActive', 'ParkingBrake', 'PhoneConnected',
    'PhoneUsage', 'PowertrainRemoteStart', 'RegenPower', 'SeatHeatDriver', 'SeatbeltStatus', 'SeatbeltViolation',
    'SpeedViolation', 'StabilityControl', 'StateOfCharge', 'TargetTemp', 'ThrottlePosition', 'TirePressureFL',
    'TirePressureFR', 'TirePressureRL', 'TirePressureRR', 'TireTempMax', 'TireTreadFL', 'TireTreadFR',
    'TireTreadRL', 'TireTreadRR', 'TrunkLocked', 'TurnSignal', 'TurnSignalActive', 'WifiConnected', 'WindowsUp',
})

# ── D8 live-vehicle campaign signal set ────────────────────────────────────
# Imported from the side-effect-free _lib/d8_signals.py module (S-W3 fix).
# That module is the single source of truth for the FQN set; tests and
# live_vehicle_campaign.py both import from there so loading the list never
# triggers a boto3 session or STS call.
import os as _os
import sys as _sys
_LIB = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), '_lib')
if _LIB not in _sys.path:
    _sys.path.insert(0, _LIB)
from d8_signals import D8_LIVE_CAMPAIGN_SIGNALS, LIVE_CAMPAIGN_PERIOD_MS, LIVE_CAMPAIGN_SCHEME  # noqa: E402


def load_can_signals():
    """Load CAN signals directly from the DBC file — single source of truth."""
    db = cantools.database.load_file(DBC_PATH)
    signals = []
    for msg in db.messages:
        for sig in msg.signals:
            if sig.name in _NOT_DECODED:
                continue
            fqn = _SIGNAL_FQN.get(sig.name, f'Vehicle.Unknown.{sig.name}')
            signals.append((fqn, msg.frame_id, sig.start, sig.length, sig.scale, sig.offset, sig.is_signed, False))
    return sorted(signals, key=lambda s: s[0])

CAN_SIGNALS = load_can_signals()


def can_signal_ids(sorted_signals, catalog_ids: dict) -> list:
    """The catalog signal_id for each CAN signal, in order.

    Raises RuntimeError naming every FQN the catalog lacks. The old fallback gave such a signal its
    1-based position, which could equal another signal's catalog ID
    (issues/2026-12-07-signal-catalog-positional-id-collision).
    """
    missing = [s[0] for s in sorted_signals if s[0] not in catalog_ids]
    if missing:
        raise RuntimeError(
            f"{len(missing)} CAN signal FQN(s) have no signal_id in the signal catalog "
            f"(seed the catalog first): {', '.join(missing)}"
        )
    return [catalog_ids[s[0]] for s in sorted_signals]


def _catalog_ids() -> dict:
    """{vss_path: signal_id} over every page of the signal catalog."""
    catalog_table = dynamodb.Table(f'cms-{STAGE}-signal-catalog')
    kwargs = {'ProjectionExpression': 'vss_path, signal_id'}
    ids = {}
    while True:
        resp = catalog_table.scan(**kwargs)
        for item in resp.get('Items', []):
            if 'signal_id' in item and 'vss_path' in item:
                ids[item['vss_path']] = int(item['signal_id'])
        if 'LastEvaluatedKey' not in resp:
            return ids
        kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']


def seed_decoder_manifest():
    """Retired: the cms-fleet-v3 decoder manifest partition is no longer written.

    Spec D4 / T2.4: seed_meridian_decoder_manifests.py now owns SIGNAL_DECODER#
    rows via per-model partitions; this function is a no-op.  Callers (Makefile,
    __main__) continue to invoke it; it now produces no DynamoDB writes.
    """
    print("ℹ️  seed_decoder_manifest: cms-fleet-v3 partition retired (spec D4/T2.4) — no writes")


def seed_campaign():
    """Seed default campaign collection scheme to S3."""
    # Ensure bucket exists
    try:
        s3.head_bucket(Bucket=CAMPAIGN_BUCKET)
    except Exception:
        print(f"⚠️  Bucket {CAMPAIGN_BUCKET} not found — will be created by data-processing stack")
        return

    scheme = {
        'campaignName': CAMPAIGN_NAME,
        'decoderManifestName': DECODER_NAME,
        'collectionScheme': {
            'timeBasedCollectionScheme': {
                'periodMs': 30000
            }
        },
        'signalsToCollect': [
            {'name': fqn, 'maxSampleCount': 1, 'minimumSamplingIntervalMs': 0}
            for fqn, *_ in sorted(CAN_SIGNALS)
        ],
        'compression': 'SNAPPY',
        'spoolingMode': 'TO_DISK',
    }

    key = f'campaigns/{CAMPAIGN_NAME}/v1/collection-scheme.json'
    s3.put_object(
        Bucket=CAMPAIGN_BUCKET,
        Key=key,
        Body=json.dumps(scheme, indent=2),
        ContentType='application/json'
    )
    print(f"✅ Campaign seeded: {CAMPAIGN_NAME} ({len(CAN_SIGNALS)} signals, 30s period) → s3://{CAMPAIGN_BUCKET}/{key}")


def seed_campaigns_table():
    """Seed the campaigns table with the default broadcast campaign."""
    table = dynamodb.Table(f'cms-{STAGE}-campaigns')
    try:
        item = {
            'campaignId': CAMPAIGN_NAME,
            'targetArn': 'all',
            'status': 'SUSPENDED',
            'campaignName': CAMPAIGN_NAME,
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': 30000},
            'signalCount': len(CAN_SIGNALS),
            'description': f'Default fleet telemetry campaign ({len(CAN_SIGNALS)} CAN signals, 30s)',
            'owner': 'oem',
            'createdAt': time.strftime('%Y-%m-%dT%H:%M:%S+00:00'),
        }
        table.put_item(Item=item)
        print(f"✅ Campaigns table seeded: {CAMPAIGN_NAME} (SUSPENDED — activated per-vehicle on simulation start)")
    except Exception as e:
        print(f"⚠️  Campaigns table seed skipped: {e}")


# Additional templates mirrored from original us-east-2 deployment.
# These are copied per-vehicle via POST /api/v1/fleet-campaigns/assign.
# Safety templates trigger on condition (e.g. speeding, harsh braking)
# so periodMs is a fallback/heartbeat value - Flink CampaignSyncProcessor
# interprets collectionScheme appropriately for the campaign type.
#
# Schema: list of dicts with:
#   - name (required): campaignId / campaignName
#   - scheme_type (required): 'TIME_BASED' or 'CONDITION_BASED'
#   - period_ms (required): collection period / heartbeat in milliseconds
#   - desc (required): human-readable description
#   - category (optional): free-form tag (e.g. 'safety', 'telemetry',
#     'diagnostics'). Omit for unscoped templates.
#   - signals_to_collect (optional): list of signal_ids. Defaults to the
#     full CAN_SIGNALS set — override when a template should only emit a
#     specific subset (e.g. UDS DTC_INFO signals only).
#   - signals_to_fetch (optional): list of FetchInformation dicts. Only
#     set for templates that drive UDS-DTC polling or similar FWE-side
#     actions. CampaignSyncProcessor reads this and emits FetchInformation
#     protobuf fields to FWE.
#   - source (optional): provenance tag, carried through to assignments
#     via data_processing_api.assign_campaign.
#
# Keep UDS-DTC-specific constants in this file close to the template
# definition so the three agreements (signal_ids 901-909, ECU target
# addresses 1-9, DTC_QUERY params [ecu, 2, -1]) are visible here too.
# Canonical source of truth for the IDs is
# deployment/scripts/generate_decoder_manifest.py.
_UDS_ECU_SIGNAL_IDS = [900 + n for n in range(1, 10)]  # 901..909
_UDS_ECU_TARGET_ADDRESSES = list(range(1, 10))  # 1..9
# 10 s was chosen over 5 s for demo fidelity: 8 of the 9 ECUs time out on
# every poll cycle (only the faulted ECU has a responder thread), so a 6×
# faster cadence would multiply ISO-TP timeout churn on the vcan bus.
# Real-world UDS diagnostics poll far less frequently (minutes, not seconds);
# 10 s is already an aggressive demo-fidelity choice.
_UDS_POLL_FREQUENCY_MS = 30_000
# UDS 0x19 subfunction 0x02 = reportDTCByStatusMask. statusMask = -1 →
# match any DTC status (FWE treats -1 as "don't filter").
_UDS_SIGNALS_TO_FETCH = [
    {
        "signalId": signal_id,
        "functionName": "DTC_QUERY",
        "params": [ecu_num, 2, -1],
        "executionFrequencyMs": _UDS_POLL_FREQUENCY_MS,
        "maxExecutionCount": 0,
    }
    for ecu_num, signal_id in zip(_UDS_ECU_TARGET_ADDRESSES, _UDS_ECU_SIGNAL_IDS)
]

EXTRA_TEMPLATES = [
    {'name': 'cms-fleet-gps-10s', 'scheme_type': 'TIME_BASED', 'period_ms': 30000,
     'desc': 'High-frequency GPS tracking for route analytics (10s interval)',
     'category': 'telemetry'},
    {'name': 'cms-fleet-telemetry-60s', 'scheme_type': 'TIME_BASED', 'period_ms': 60000,
     'desc': 'Low-frequency telemetry for long-term vehicle monitoring (60s interval)',
     'category': 'telemetry'},
    # The seven cms-safety-* templates (harsh braking/accel/cornering, speeding, lane departure, ESC, AEB) were
    # retired by critical events 2b (spec 2026-12-10-critical-events-stage-2 T8.3, decision 202): TIME_BASED
    # placeholders that ran on no car, replaced by the cms-critical-* car campaigns (make critical-campaigns).
    # They are not seeded; tests/test_seed_no_safety_templates.py pins it.
    # Authentic UDS-DTC polling. Assigning this to a vehicle makes FWE
    # fire UDS 0x19 readDTCByStatusMask on all 9 ECUs every 30s and emit
    # responses as STRING signals. Lands rows in cms-<stage>-storage-
    # dtc-history with source=fwe-uds-dtc.  Prerequisites: vehicle must
    # have a running FWE agent with exampleUDSInterface config + a UDS
    # responder reachable on its vcan bus.  See docs/FWE_UDS_DTC.md.
    {'name': 'uds-dtc-polling', 'scheme_type': 'TIME_BASED', 'period_ms': 30000,
     'desc': ('Authentic UDS-DTC polling. Fires UDS 0x19 readDTCByStatusMask '
              'on 9 ECUs every 30s; responses land in cms-<stage>-storage-'
              'dtc-history with source=fwe-uds-dtc.'),
     'category': 'diagnostics',
     'source': 'uds-dtc-template',
     'signals_to_collect': _UDS_ECU_SIGNAL_IDS,
     'signals_to_fetch': _UDS_SIGNALS_TO_FETCH},
]


def _in_default_telemetry_campaign(signal_id: int) -> bool:
    """False for the UDS DTC polling IDs (901-909) and the OBD ranges, which have their own templates."""
    from obd_block import is_obd_signal_id
    return signal_id not in _UDS_ECU_SIGNAL_IDS and not is_obd_signal_id(signal_id)


def seed_extra_templates():
    """Seed the additional template campaigns (fleet GPS and telemetry,
    UDS-DTC polling).

    These are ACTIVE templates the user can click-to-assign to any vehicle
    via the Vehicle Management > Campaigns tab. The UI calls
    POST /api/v1/fleet-campaigns/assign which copies the template into a
    targetArn=fleet:<id> or vehicle:<id> row with status=RUNNING."""
    table = dynamodb.Table(f'cms-{STAGE}-campaigns')

    # 2026-05-04: before this fix, the `if 'signals_to_collect' in tpl`
    # gate below only wrote signalsToCollect for templates that
    # explicitly specified their own list. Telemetry-wide templates like
    # cms-fleet-gps-10s don't specify it (they're supposed to collect
    # "all signals"), so they got written with signalCount=262 but an
    # empty signalsToCollect field. The UI's fleet-campaigns/assign
    # then copied that empty list into every vehicle-level campaign it
    # fanned out, producing FWE campaigns that collected nothing.
    #
    # Fix: compute a default signal list ONCE by reading the signal
    # catalog: every active signal except the UDS DTC polling IDs
    # (901-909, their own template) and the OBD ranges (collected by the
    # OBD default templates). An earlier `< 900` cutoff also dropped
    # 1300-1350 and 1400-1406 (1406 feeds the tailgating rule).
    default_signals_to_collect: list = []
    try:
        catalog = dynamodb.Table(f'cms-{STAGE}-signal-catalog')
        catalog_items = []
        _r = catalog.scan(
            FilterExpression='#s = :a',
            ExpressionAttributeNames={'#s': 'status'},
            ExpressionAttributeValues={':a': 'active'},
            ProjectionExpression='signal_id',
        )
        catalog_items.extend(_r.get('Items', []))
        while 'LastEvaluatedKey' in _r:
            _r = catalog.scan(
                FilterExpression='#s = :a',
                ExpressionAttributeNames={'#s': 'status'},
                ExpressionAttributeValues={':a': 'active'},
                ProjectionExpression='signal_id',
                ExclusiveStartKey=_r['LastEvaluatedKey'],
            )
            catalog_items.extend(_r.get('Items', []))
        # Leave out the UDS DTC polling IDs and the OBD ranges; each has
        # its own template. One entry per ID: an alias row carries its
        # canonical's ID (spec 2026-12-07-vss-6-1-signal-alignment D10).
        default_signals_to_collect = sorted({
            int(it['signal_id']) for it in catalog_items
            if _in_default_telemetry_campaign(int(it['signal_id']))
        })
        if not default_signals_to_collect:
            raise RuntimeError(
                "Signal catalog scan returned 0 active signals. "
                "Run `make seed-signal-catalog` first, then retry."
            )
        print(f"  default signalsToCollect: {len(default_signals_to_collect)} active signals from catalog (excluding UDS DTC and OBD IDs)")
    except RuntimeError:
        raise
    except Exception as e:
        raise RuntimeError(f"Could not load signal catalog: {e}. Run seed-signal-catalog first.") from e

    written = 0
    for tpl in EXTRA_TEMPLATES:
        try:
            item = {
                'campaignId': tpl['name'],
                'campaignName': tpl['name'],
                'targetArn': 'template',
                'status': 'ACTIVE',
                'collectionScheme': {'type': tpl['scheme_type'], 'periodMs': tpl['period_ms']},
                'description': tpl['desc'],
                'owner': 'oem',
                'createdAt': time.strftime('%Y-%m-%dT%H:%M:%S+00:00'),
                # signalCount is informational only — UI table renders it
                # in the Campaigns listing. Overridden below for templates
                # that specify a custom signals_to_collect.
                'signalCount': len(tpl.get('signals_to_collect', default_signals_to_collect)),
            }
            if 'category' in tpl:
                item['category'] = tpl['category']
            if 'source' in tpl:
                item['source'] = tpl['source']
            # Signals: use the template's explicit list if provided,
            # otherwise fall back to the catalog-derived default. This
            # guarantees signalsToCollect is ALWAYS populated so any
            # downstream code that copies the template (fleet assign,
            # vehicle assign, etc.) never silently propagates an empty
            # list. Previously only the first branch was emitted and
            # the field was missing entirely from catch-all templates.
            if 'signals_to_collect' in tpl:
                item['signalsToCollect'] = tpl['signals_to_collect']
            else:
                item['signalsToCollect'] = default_signals_to_collect
            if 'signals_to_fetch' in tpl:
                item['signalsToFetch'] = tpl['signals_to_fetch']
            table.put_item(Item=item)
            written += 1
        except Exception as e:
            print(f"  ⚠️  {tpl['name']}: {e}")
    print(f"✅ Extra template campaigns seeded: {written} of {len(EXTRA_TEMPLATES)}")


def seed_live_campaign_template():
    """Seed the live-vehicle campaign template.

    This is the blueprint used by deployment/scripts/live_vehicle_campaign.py
    when assigning the campaign to each live roster car.  It lives in the
    campaigns table with targetArn='template' and status='ACTIVE' so it is
    discoverable by the assignment script without being picked up by the
    covers_vin check (which only matches RUNNING items).

    signalsToCollect stores catalog signal_ids as Numbers (int), not FQN strings.
    CampaignSyncProcessor.buildScheme calls Integer.parseInt(sigVal.n()) for each
    entry; a String attribute returns null from .n(), causing buildScheme to throw
    and silently skip the campaign.  Resolved the same way seed_extra_templates
    does — fail closed if any D8 FQN is absent from the catalog (C-2 fix).
    """
    # Resolve D8 FQNs to catalog signal_ids (fail closed on any miss).
    catalog_tbl = dynamodb.Table(f'cms-{STAGE}-signal-catalog')
    catalog_items: list[dict] = []
    _r = catalog_tbl.scan(ProjectionExpression='vss_path, signal_id')
    catalog_items.extend(_r.get('Items', []))
    while 'LastEvaluatedKey' in _r:
        _r = catalog_tbl.scan(
            ProjectionExpression='vss_path, signal_id',
            ExclusiveStartKey=_r['LastEvaluatedKey'],
        )
        catalog_items.extend(_r.get('Items', []))
    catalog_map = {
        it['vss_path']: int(it['signal_id'])
        for it in catalog_items
        if 'vss_path' in it and 'signal_id' in it
    }
    missing = [fqn for fqn in D8_LIVE_CAMPAIGN_SIGNALS if fqn not in catalog_map]
    if missing:
        raise RuntimeError(
            f"D8 FQN(s) not found in signal catalog — cannot seed live template: "
            f"{missing}. Run 'make seed-signal-catalog' first."
        )
    signal_ids = [catalog_map[fqn] for fqn in D8_LIVE_CAMPAIGN_SIGNALS]

    table = dynamodb.Table(f'cms-{STAGE}-campaigns')
    item = {
        'campaignId':       'cms-live-vehicle-signals',
        'campaignName':     'cms-live-vehicle-signals',
        'targetArn':        'template',
        'status':           'ACTIVE',
        # Shallow-copy the shared scheme so an in-place edit of the template
        # row does not leak into every live row written later (S3 c3 fix).
        'collectionScheme': dict(LIVE_CAMPAIGN_SCHEME),
        'signalsToCollect': signal_ids,
        'signalCount':      len(signal_ids),
        'description':      (
            'Live-vehicle campaign: collects every signal a screen reads for '
            'a FleetWise roster car (spec § D8).  Assigned per-VIN by '
            'deployment/scripts/live_vehicle_campaign.py --apply.'
        ),
        'category':         'telemetry',
        'owner':            'oem',
        'createdAt':        time.strftime('%Y-%m-%dT%H:%M:%S+00:00'),
    }
    try:
        table.put_item(Item=item)
        print(
            f"✅ Live-vehicle campaign template seeded: cms-live-vehicle-signals "
            f"({len(D8_LIVE_CAMPAIGN_SIGNALS)} D8 signals)"
        )
    except Exception as e:  # noqa: BLE001
        print(f"⚠️  Live-vehicle campaign template seed skipped: {e}")


def obd_default_campaign_items(block: dict, catalog_ids: set) -> list:
    """The default OBD campaign template rows (spec 2026-12-07-vss-6-1-signal-alignment § D9).

    One row per powertrain group from ``obd_block.default_campaigns`` (review g3d1 W3):
    ``cms-fleet-telemetry-obd-heartbeat`` for ICE_GASOLINE, ICE_DIESEL and HYBRID, and
    ``cms-fleet-telemetry-obd-heartbeat-ev`` for EV. Each row's ``powertrains`` lists the
    powertrains it is for. Raises RuntimeError naming every block ID the catalog lacks, so
    nothing is written for a template FWE would reject.
    """
    from obd_block import default_campaigns  # _lib, on sys.path above

    camp = block['defaultCampaign']
    groups = default_campaigns(block)
    missing = sorted({int(i) for _n, ids, _p in groups for i in ids} - set(catalog_ids))
    if missing:
        raise RuntimeError(
            f"OBD default campaign signal ID(s) not in the signal catalog — cannot seed "
            f"{[n for n, _i, _p in groups]}: {missing}. Run the edge seeder "
            f"(seed_edge_interface_signals.py --apply) first."
        )
    period_ms = int(camp['collectionScheme']['timeBasedCollectionScheme']['periodMs'])
    now = time.strftime('%Y-%m-%dT%H:%M:%S+00:00')
    items = []
    for name, ids, powertrains in groups:
        signals = [int(i) for i in ids]
        items.append({
            'campaignId':       name,
            'campaignName':     name,
            'targetArn':        'template',
            'status':           'ACTIVE',
            'collectionScheme': {'type': 'TIME_BASED', 'periodMs': period_ms},
            'signalsToCollect': signals,
            'signalCount':      len(signals),
            'powertrains':      list(powertrains),
            'description':      (
                'Default OBD heartbeat (spec 2026-12-07-vss-6-1-signal-alignment § D9): mode 01 PIDs '
                f'every {"/".join(powertrains)} model can poll.'
            ),
            'category':         'telemetry',
            'owner':            'oem',
            'createdAt':        now,
        })
    return items


def seed_obd_default_campaign_templates():
    """Seed the default OBD campaigns as template rows in cms-<stage>-campaigns (D9 "Default campaign").

    Runs under ``--obd-templates-only``, after the edge seeder has written the block's IDs to the
    catalog (review g3d1 W2). Fails closed: if any block signal ID is missing from the catalog,
    raises before any write.
    """
    from obd_block import load_block  # _lib, on sys.path above

    block = load_block()
    catalog_ids = set(_catalog_ids().values())
    items = obd_default_campaign_items(block, catalog_ids)
    table = dynamodb.Table(f'cms-{STAGE}-campaigns')
    for item in items:
        table.put_item(Item=item)
        print(f"✅ OBD default campaign template seeded: {item['campaignId']} "
              f"({item['signalCount']} signals; {', '.join(item['powertrains'])})")


if __name__ == '__main__':
    import sys as _sys
    if '--obd-templates-only' in _sys.argv[1:]:
        print(f"Seeding OBD default campaign templates for stage={STAGE}")
        seed_obd_default_campaign_templates()
        print("✅ Done")
        _sys.exit(0)
    print(f"Seeding decoder manifest and campaign for stage={STAGE}")
    seed_decoder_manifest()
    seed_campaign()
    seed_campaigns_table()
    seed_extra_templates()
    seed_live_campaign_template()
    # The OBD default templates are seeded by --obd-templates-only, after the edge seeder.
    print("✅ Done")
