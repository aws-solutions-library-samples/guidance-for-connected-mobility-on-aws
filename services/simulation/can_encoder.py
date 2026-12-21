"""
CAN Encoder — converts telemetry dict → CAN frames using DBC.
Pure encoding logic, no bus dependency. Testable anywhere.
"""

import cantools
import can
import os
from typing import Dict, List, Any

DBC_PATH = os.environ.get('DBC_PATH',
    os.path.join(os.path.dirname(__file__), 'can', 'cms-fleet.dbc'))

# Healthy defaults for DIAG_FAULT_STATUS frame 457 signals that have
# a non-zero safe value when the field is absent from the telemetry dict.
# Applied instead of 0 when encoding frame 457 and a signal is not supplied.
# Absent-means-healthy principle: 20 of the 24 fields are absent on a healthy
# car. Writing 0 for every absent field would fire maintenance.trailer_brake_disconnected
# on every healthy FWE car (TrailerBrakeDisconnected = 0 means fault/disconnected).
_DIAG_SIGNAL_DEFAULTS: Dict[str, float] = {
    'TrailerBrakeDisconnected': 1,  # 1 = connected OK; 0 = fault/disconnected
    'ECMDataValid': 1,              # 1 = valid; 0 = invalid/fault
    'PCMCommStatus': 1,             # 1 = comm OK; 0 = lost comm (fires maintenance.lost_comm_pcm)
    'CatalystEfficiency': 95.0,     # % (healthy — above typical threshold)
    'BrakeFluidLevel': 100.0,       # % (healthy — full)
    'FuelMixtureBank1': 14.7,       # AFR (stoichiometric ≈ 14.7; < 14 fires maintenance.lean_fuel_mixture)
}


class CANEncoder:
    def __init__(self, dbc_path: str = None):
        self.db = cantools.database.load_file(dbc_path or DBC_PATH)
        # Build reverse lookup: json telemetry key → (message, signal)
        self._build_signal_map()

    def _build_signal_map(self):
        """Map telemetry JSON keys to DBC signals.
        Uses a convention: telemetry keys are camelCase versions of signal names,
        or explicit overrides for known mappings."""
        self.key_to_signal = {}  # telemetry_key → (message, signal_name)
        self.key_to_extra_signals = {}  # telemetry_key → [(message, signal_name), ...]
        self.msg_signals = {}    # message_id → {signal_name: value}

        # Explicit mapping: telemetry JSON key → DBC signal name
        TELEMETRY_MAP = {
            'speed': 'VehicleSpeed', 'engineRPM': 'EngineRPM',
            'engineTemp': 'EngineTemp', 'ignitionOn': 'IgnitionOn',
            'oilPressure': 'OilPressure', 'engineLoad': 'EngineLoad',
            'throttlePosition': 'ThrottlePosition', 'coolantTemp': 'CoolantTemp',
            'intakeAirTemp': 'IntakeAirTemp', 'engineHours': 'EngineHoursTotal',
            'acceleration': 'Acceleration', 'deceleration': 'Deceleration',
            'odometer': 'Odometer', 'fuelRate': 'FuelRate',
            'transmissionTemp': 'TransmissionTemp', 'gear': 'GearPosition',
            'cruiseControl': 'CruiseControl', 'parkingBrake': 'ParkingBrake',
            'seatbelt': 'SeatbeltStatus', 'phoneConnected': 'PhoneConnected',
            'windowsUp': 'WindowsUp', 'trunkLocked': 'TrunkLocked',
            'alarmArmed': 'AlarmArmed', 'keylessEntry': 'KeylessEntry',
            'headlights': 'Headlights', 'hazardLights': 'HazardLights',
            'turnSignal': 'TurnSignalActive', 'wifiConnected': 'WifiConnected',
            'bluetoothDevices': 'BluetoothDevices', 'navigationActive': 'NavigationActive',
            'tire_fl': 'TirePressureFL', 'tire_fr': 'TirePressureFR',
            'tire_rl': 'TirePressureRL', 'tire_rr': 'TirePressureRR',
            # Actual telemetry keys: the sidecar emits tire_pressure_fl/fr/rl/rr
            # (snake_case), not tire_fl/fr/rl/rr.  Both aliases map to the same CAN
            # signal so whichever key arrives in the telemetry dict gets encoded.
            'tire_pressure_fl': 'TirePressureFL', 'tire_pressure_fr': 'TirePressureFR',
            'tire_pressure_rl': 'TirePressureRL', 'tire_pressure_rr': 'TirePressureRR',
            'tireTempMax': 'TireTempMax',
            'tireTreadFL': 'TireTreadFL', 'tireTreadFR': 'TireTreadFR',
            'tireTreadRL': 'TireTreadRL', 'tireTreadRR': 'TireTreadRR',
            # Actual per-corner tread keys: the sidecar emits tire_tread_fl/fr/rl/rr
            # (snake_case, from VehicleState.tread_fl/fr/rl/rr), not tireTreadFL/FR/RL/RR.
            'tire_tread_fl': 'TireTreadFL', 'tire_tread_fr': 'TireTreadFR',
            'tire_tread_rl': 'TireTreadRL', 'tire_tread_rr': 'TireTreadRR',
            'harsh_brk': 'HarshBraking', 'harsh_acc': 'HarshAcceleration',
            'harsh_turn': 'HarshTurn', 'speed_viol': 'SpeedViolation',
            'aeb_act': 'AEBActivation', 'abs_act': 'ABSActivation',
            'esc_act': 'ESCActivation', 'airbagWarning': 'AirbagWarning', 'airbag_warn': 'AirbagWarning',
            'tractionControl': 'TractionControl', 'stabilityControl': 'StabilityControl',
            # traction_control (snake_case base-telemetry key) and dtc_codes_active also map
            # to the existing primary signals; secondarily they map to the frame-457 fault signals.
            'traction_control': 'TractionControl',
            'dtc_codes_active': 'DTCCodesActive',
            'phone_use': 'PhoneUsage', 'seatbeltViolation': 'SeatbeltViolation',
            'lateralG': 'LateralG', 'followingDistance': 'FollowingDistance',
            'batteryVoltage': 'BatteryVoltage', 'alternatorVoltage': 'AlternatorOutput',
            'fuelLevel': 'FuelLevel',
            'isEV': 'IsEV', 'soc': 'StateOfCharge',
            'hvBatteryVoltage': 'HVBatteryVoltage', 'regenPower': 'RegenPower',
            'heading': 'Heading', 'dtcActive': 'DTCCodesActive',
            'hvacOn': 'HVACOn', 'targetTemp': 'TargetTemp',
            'cabinTemp': 'CabinTemp', 'seatHeatDriver': 'SeatHeatDriver',
            'oilLife': 'OilLife', 'brakeWear': 'BrakeWear',
            'filterLife': 'FilterLife', 'idleHours': 'IdleHoursTotal',
            'airPressure': 'AirPressure', 'hydraulicPressure': 'HydraulicPressure',
            'headlightMode': 'HeadlightMode', 'hazardActive': 'HazardActive',
            'turnSignalActive': 'TurnSignal',
            'lat': 'Latitude', 'lng': 'Longitude',
            # === Expanded VSS-aligned signals (IDs 101-287) ===
            # ADAS
            'accIsActive': 'ACCIsActive', 'accTargetDistance': 'ACCTargetDistance',
            'aebIsActive': 'AEBIsActive', 'aebIsEngaged': 'AEBIsEngaged',
            'bsdLeftWarning': 'LeftIsWarning', 'bsdRightWarning': 'RightIsWarning',
            'ccIsActive': 'CruiseControlIsActive', 'ccSpeedSet': 'CruiseControlSpeedSet',
            'driverAttention': 'DriverMonitoringAttentionLevel', 'driverDrowsy': 'DriverMonitoringIsDrowsy',
            'fcwWarning': 'FCWIsWarning',
            'laneDepartActive': 'LaneDepartureDetectionIsActive', 'laneDepartWarning': 'LaneDepartureDetectionIsWarning',
            'frontDistance': 'FrontDistance', 'parkAssistActive': 'ParkingAssistIsActive',
            'rearDistance': 'RearDistance', 'tsrSign': 'TSRRecognizedSign', 'tsrSpeedLimit': 'TSRSpeedLimit',
            'adasFollowDist': 'ADASFollowingDistance', 'adasSpeedLimit': 'ADASSpeedLimit',
            # Cabin/Climate
            'hvacAmbientTemp': 'HVACAmbientAirTemperature', 'frontDefroster': 'HVACIsFrontDefrosterActive',
            'rearDefroster': 'HVACIsRearDefrosterActive', 'hvacRecirc': 'HVACIsRecirculationActive',
            'hvacMode': 'HVACMode', 'hvacRemotePrecond': 'HVACRemotePreconditioning',
            'leftFanSpeed': 'LeftFanSpeed', 'leftTemp': 'LeftTemperature', 'rightTemp': 'RightTemperature',
            'leftHeating': 'LeftHeating', 'leftVent': 'LeftVentilation',
            'rightHeating': 'RightHeating', 'steeringWheelHeat': 'SteeringWheelHeating',
            # Connectivity
            'infoNavActive': 'InfotainmentNavigationActive', 'btPairedDevices': 'BluetoothPairedDevices',
            'cellNetType': 'CellularNetworkType', 'cellSignal': 'CellularSignalStrength',
            'otaAvailable': 'OTAIsUpdateAvailable', 'otaProgress': 'OTAUpdateProgress',
            'softwareVersion': 'ConnectivitySoftwareVersion', 'wifiConn': 'WiFiConnected',
            # Core telemetry duplicates
            'acceleration2': 'Acceleration2', 'parkBrakeActive': 'ParkingBrakeActive',
            'deceleration2': 'Deceleration2', 'diagDTCActive': 'DiagnosticsDTCActive',
            'engHoursTotal': 'PowertrainEngineHoursTotal',
            'engIntakeTemp': 'EngineIntakeAirTemperature', 'fuelSysRate': 'FuelSystemFuelRate',
            'transGearPos': 'TransmissionGearPosition',
            # Doors
            'chargeDoorOpen': 'ChargeDoorIsOpen', 'fuelDoorOpen': 'FuelDoorIsOpen',
            'hoodOpen': 'HoodIsOpen', 'rearLocked': 'RearIsLocked', 'rearOpen': 'RearIsOpen',
            'allDoorsLocked': 'DoorAllLocked',
            'doorLFChildLock': 'LeftIsChildLockActive', 'doorLFLocked': 'LeftIsLocked', 'doorLFOpen': 'LeftIsOpen',
            'doorRFChildLock': 'RightIsChildLockActive', 'doorRFLocked': 'RightIsLocked', 'doorRFOpen': 'RightIsOpen',
            'doorLRChildLock': 'Row2LeftIsChildLockActive', 'doorLRLocked': 'Row2LeftIsLocked', 'doorLROpen': 'Row2LeftIsOpen',
            'doorRRChildLock': 'Row2RightIsChildLockActive', 'doorRRLocked': 'Row2RightIsLocked', 'doorRROpen': 'Row2RightIsOpen',
            # Environment
            'extAirTemp': 'ExteriorAirTemperature', 'extBarometric': 'ExteriorBarometricPressure',
            'extHumidity': 'ExteriorHumidity', 'extLight': 'ExteriorLightIntensity', 'extRain': 'ExteriorRainIntensity',
            # EV/Charging
            'regenLevel': 'RegenerativeBrakingLevel', 'emotorSpeed': 'ElectricMotorSpeed',
            'emotorTemp': 'ElectricMotorTemperature', 'emotorTorque': 'ElectricMotorTorque',
            'chargeLimit': 'ChargingChargeLimit', 'chargeRate': 'ChargingChargeRate',
            'chargeType': 'ChargingChargeType', 'isCharging': 'ChargingIsCharging',
            'chargeScheduled': 'ChargingScheduledTime', 'chargeStartStop': 'ChargingStartStop',
            'chargeTimeLeft': 'ChargingTimeToComplete', 'tractBattCurrent': 'TractionBatteryCurrent',
            'tractBattEnergy': 'TractionBatteryEnergyConsumed', 'tractBattRange': 'TractionBatteryRange',
            'socCurrent': 'StateOfChargeCurrent', 'battHealth': 'TractionBatteryStateOfHealth',
            'battTempAvg': 'TemperatureAverage', 'battTempMax': 'TemperatureMax',
            'tractBattVoltage': 'TractionBatteryVoltage',
            'altVoltage': 'AlternatorVoltage', 'battHVVoltage': 'BatteryHVVoltage',
            'battRegenPower': 'BatteryRegenPower', 'battSOC': 'BatteryStateOfCharge', 'typeIsEV': 'TypeIsEV',
            # Geofence/Fleet
            'curfewEnd': 'CurfewEndTime', 'curfewActive': 'CurfewIsActive', 'curfewViolated': 'CurfewIsViolated',
            'curfewStart': 'CurfewStartTime', 'geoLat': 'CenterLatitude', 'geoLng': 'CenterLongitude',
            'geofenceActive': 'GeofenceIsActive', 'geofenceViolated': 'GeofenceIsViolated',
            'geofenceRadius': 'GeofenceRadius', 'immobilizerActive': 'ImmobilizerIsActive',
            'fleetSpeedLimit': 'FleetSpeedLimit', 'speedLimitViolated': 'SpeedLimitIsViolated',
            'valetActive': 'ValetModeIsActive', 'valetSpeedLimit': 'ValetModeSpeedLimit',
            # Lighting
            'highBeamOn': 'HighIsOn', 'frontLightsOn': 'FrontIsOn', 'rearLightsOn': 'RearIsOn',
            'hazardSignaling': 'HazardIsSignaling', 'ambientColor': 'AmbientLightColor', 'gloveBoxLight': 'LightsIsGloveBoxOn',
            # Crash 1407 (frame 459 CrashStatus; critical events stage 2 D10)
            'crashDetected': 'CrashDetected',
            # Wheel vibration 1401 (frame 460 WheelVibration, g; critical events stage 2 tire_blowout /
            # wheel_vibration_severe). The catalog json_field is wheel_vibration.
            'wheel_vibration': 'WheelVibration',
            # Maintenance
            'tireTreadDepth': 'TireTreadDepth', 'rtTireTread': 'RightTireTreadDepth',
            'ltTireTread': 'LeftTireTreadDepth', 'rtTireTread2': 'RightTireTreadDepth2',
            'brakeAirPress': 'BrakeAirPressure', 'brakeHydPress': 'BrakeHydraulicPressure',
            'tireTempMaxExp': 'TireTemperatureMax', 'engIdleHours': 'EngineIdleHoursTotal',
            # Mirrors
            'mirrorsAllFolded': 'MirrorsAllFolded', 'mirrorLFolded': 'LeftIsFolded',
            'mirrorLHeating': 'LeftIsHeatingOn', 'mirrorRFolded': 'RightIsFolded', 'mirrorRHeating': 'RightIsHeatingOn',
            # Powertrain
            'catalystTemp': 'CombustionEngineCatalystTemperature', 'exhaustTemp': 'CombustionEngineExhaustGasTemperature',
            'combIntakeTemp': 'CombustionEngineIntakeAirTemperature', 'combThrottle': 'CombustionEngineThrottlePosition',
            'turboBoost': 'CombustionEngineTurboBoostPressure', 'fuelType': 'FuelSystemFuelType',
            'fuelPressure': 'FuelSystemPressure', 'remoteStartActive': 'RemoteStartIsActive',
            'transCurrentGear': 'TransmissionCurrentGear', 'transDriveMode': 'TransmissionDriveMode',
            # Safety expanded
            'safetyHarshAcc': 'SafetyHarshAcceleration', 'safetyHarshBrk': 'SafetyHarshBraking',
            'safetyHarshTurn': 'SafetyHarshTurn', 'safetySpeedViol': 'SafetySpeedViolation',
            'stabControlActive': 'StabilityControlActive', 'lateralAccel': 'AccelerationLateral',
            'safetyAirbag': 'SafetyAirbagWarning', 'driverPhone': 'DriverPhoneUsage', 'driverSeatbelt': 'DriverSeatbeltViolation',
            # Security
            'alarmTriggered': 'AlarmIsTriggered', 'panicMode': 'AlarmPanicMode', 'findMyVehicle': 'FleetFindMyVehicle',
            # TPMS expanded
            'tpmsFlPress': 'TirePressure', 'tpmsFlTemp': 'TireTemperature',
            'tpmsFrPress': 'RightTirePressure', 'tpmsFrTemp': 'RightTireTemperature',
            'tpmsRlPress': 'LeftTirePressure', 'tpmsRlTemp': 'LeftTireTemperature',
            'tpmsRrPress': 'RightTirePressure2', 'tpmsRrTemp': 'RightTireTemperature2',
            # Vehicle control
            'hornActive': 'HornActive', 'keylessProximity': 'KeylessEntryProximity',
            'lightsHazard': 'LightsHazardActive', 'headlightsMode': 'HeadlightsMode',
            'lightsTurnSignal': 'LightsTurnSignalActive', 'bodyTrunkLocked': 'BodyTrunkLocked',
            'hvacActive': 'HVACActive', 'hvacCabinTemp': 'HVACCabinTemperature',
            'hvacTargetTemp': 'HVACTargetTemperature', 'infoPhoneConn': 'InfotainmentPhoneConnected',
            'driverHeatLevel': 'DriverHeatingLevel', 'driverFastened': 'DriverFastened',
            'windowsAllClosed': 'WindowsAllClosed', 'pwrRemoteStart': 'PowertrainRemoteStart',
            # Windows
            'sunroofPos': 'SunroofPosition', 'shadePos': 'ShadePosition',
            'windowPos': 'WindowPosition', 'rtWindowPos': 'RightWindowPosition',
            'ltWindowPos': 'LeftWindowPosition', 'rtWindowPos2': 'RightWindowPosition2',
            # Wipers
            'washerFluid': 'WasherFluidLevel', 'wipingActive': 'WipingIsWiping',
            'wipingMode': 'WipingMode', 'rearWiping': 'RearWipingIsWiping',
            # === FWE-decoded field-name aliases not in the map above ===
            # FWE decodes FCWIsWarning → fcw_warning; MQTT → fcwWarning (already mapped).
            'fcw_warning': 'FCWIsWarning',
            # FWE decodes WasherFluidLevel → washer_fluid_level; MQTT → washerFluid (above).
            'washer_fluid_level': 'WasherFluidLevel',
            # FWE decodes CombustionEngineTurboBoostPressure → turbo_boost; MQTT → turboBoost (above).
            'turbo_boost': 'CombustionEngineTurboBoostPressure',
            # FWE decodes TemperatureMax → ev_battery_temp_max; MQTT → battTempMax (above).
            'ev_battery_temp_max': 'TemperatureMax',
            # following_distance: the time gap in seconds (1406, VSS ...Front.Center.TimeGap; T3.11). It has its own
            # signal on frame 321; FollowingDistance (key followingDistance) carries metres only.
            'following_distance': 'FollowingTimeGap',
            # === D6 upload-on-request signal — frame 458 CMS_UPLOAD_REQUEST ===
            # uint8 flag: 0 = no request (default), 1 = upload requested.
            # Sidecar sets it to 1 for the hold duration, then returns to 0.
            'storedDataUploadRequest': 'StoredDataUploadRequest',
            # === D10 fault/status signals (IDs 300-323) — frame 457 DIAG_FAULT_STATUS ===
            # 20 unique json_fields (not shared with any existing DBC signal):
            'lighting_system_fault': 'LightingSystemFault',   # ID 302
            'steering_fault': 'SteeringSystemFault',           # ID 303
            'pcm_fault_active': 'PCMFaultStatus',             # ID 307
            'transmission_fault_active': 'TransmissionFaultStatus',  # ID 308
            'brake_system_fault': 'BrakeSystemFault',         # ID 309
            'evap_leak_detected': 'EvapLeakDetected',         # ID 311
            'pcm_comm_status': 'PCMCommStatus',               # ID 313
            'ecm_data_valid': 'ECMDataValid',                 # ID 314
            'ecu_internal_flag': 'ECUInternalFault',          # ID 315
            'powertrain_malfunction': 'PowertrainMalfunctionStatus',  # ID 316
            'charge_system_fault': 'ChargeSystemFault',       # ID 317
            'wheel_speed_sensor_lf_fault': 'WheelSpeedSensorLFFault',  # ID 318
            'wheel_speed_sensor_rf_fault': 'WheelSpeedSensorRFFault',  # ID 319
            'water_in_fuel': 'WaterInFuelStatus',             # ID 320
            'camshaft_sensor_fault': 'CamshaftSensorFault',   # ID 321
            'trailer_brake_fault': 'TrailerBrakeDisconnected',  # ID 322
            'misfire_count': 'MisfireCount',                  # ID 305 (integer)
            'fuel_mixture_bank1': 'FuelMixtureBank1',         # ID 306 (float)
            'catalyst_efficiency': 'CatalystEfficiency',      # ID 312 (float)
            'brake_fluid_level': 'BrakeFluidLevel',           # ID 323 (float)
            'abs_fault': 'ABSFaultStatus',                    # ID 301 (fault status; abs_act → frame 320 ABSActivation)
            'traction_control_fault': 'TractionControlFaultStatus',  # ID 310 (fault status; traction_control → frame 320)
        }

        # Shared json_fields: one MQTT key maps to two DBC signals (addendum).
        # The primary signal is in TELEMETRY_MAP above; the secondary is here.
        # No simulator change needed — the shared key encodes into both frames.
        SECONDARY_MAP = {
            'airbag_warn': 'AirbagSystemFault',           # ID 300 (also AirbagWarning frame 320)
            'dtc_codes_active': 'MILFaultStatus',          # ID 304 (also DTCCodesActive frame 352)
        }

        # Build reverse: signal_name → message
        sig_to_msg = {}
        for message in self.db.messages:
            for signal in message.signals:
                sig_to_msg[signal.name] = message

        for telem_key, sig_name in TELEMETRY_MAP.items():
            if sig_name in sig_to_msg:
                self.key_to_signal[telem_key] = (sig_to_msg[sig_name], sig_name)

        for telem_key, sig_name in SECONDARY_MAP.items():
            if sig_name in sig_to_msg:
                extra = (sig_to_msg[sig_name], sig_name)
                self.key_to_extra_signals.setdefault(telem_key, []).append(extra)

    def encode_signal_dicts(self, telemetry: Dict[str, Any]) -> Dict[int, Dict[str, float]]:
        """Phase 1 of encoding: map telemetry keys to per-frame signal dicts.

        Returns {frame_id: {signal_name: value}} containing only the frames
        that have at least one signal contributed by *telemetry*.  String
        values are skipped; booleans are converted to int; values are clamped
        to the signal's encodable range.  _DIAG_SIGNAL_DEFAULTS are NOT applied
        here — they are applied in encode_message so that callers who build their
        own signal dict get correct defaults too.
        """
        msg_data: Dict[int, Dict[str, float]] = {}

        for telem_key, value in telemetry.items():
            # Primary + secondary (message, signal_name) pairs for this key.
            candidates = []
            if telem_key in self.key_to_signal:
                candidates.append(self.key_to_signal[telem_key])
            if telem_key in self.key_to_extra_signals:
                candidates.extend(self.key_to_extra_signals[telem_key])

            for message, sig_name in candidates:
                if message.frame_id not in msg_data:
                    msg_data[message.frame_id] = {}

                # Convert booleans to int, skip strings
                v = value
                if isinstance(v, bool):
                    v = int(v)
                elif isinstance(v, str):
                    continue

                try:
                    v = float(v)
                except (TypeError, ValueError):
                    continue

                # Clamp to signal's encodable range (bit-width based)
                signal = next(s for s in message.signals if s.name == sig_name)
                if signal.is_signed:
                    raw_max = (2 ** (signal.length - 1)) - 1
                    raw_min = -(2 ** (signal.length - 1))
                else:
                    raw_max = (2 ** signal.length) - 1
                    raw_min = 0
                phys_min = raw_min * signal.scale + signal.offset
                phys_max = raw_max * signal.scale + signal.offset
                v = max(phys_min, min(phys_max, v))

                msg_data[message.frame_id][sig_name] = v

        return msg_data

    def encode_message(self, frame_id: int, signals: Dict[str, float]) -> can.Message:
        """Phase 2 of encoding: encode one frame given its signal dict.

        *signals* is the dict produced by encode_signal_dicts for this frame_id.
        Missing signals are filled with _DIAG_SIGNAL_DEFAULTS (for frame 457)
        or 0.  The result is a can.Message ready to send.  On cantools failure
        the exception is printed and re-raised (caller decides to skip or abort).

        Event frames (``can_cycle_times.EVENT_MESSAGES``): while a stage 2b hold is open,
        publish_can encodes those frames here and sends them from the trip thread, while the
        hold's CyclicCanBus thread sends every other frame through the same CANBusWriter.bus.
        EVENT_MESSAGES is empty today, so the trip thread sends nothing. A non-empty list makes
        two threads share one python-can Bus.send during a 2b hold; give the hold its own bus
        (open_bus(channel), as ScenarioSession does) or a send lock first (review g8w cycle 2 S2).
        """
        message = self.db.get_message_by_frame_id(frame_id)
        all_signals: Dict[str, float] = {}
        for sig in message.signals:
            all_signals[sig.name] = signals.get(
                sig.name,
                _DIAG_SIGNAL_DEFAULTS.get(sig.name, 0)
            )
        data = message.encode(all_signals, strict=False)
        return can.Message(
            arbitration_id=frame_id,
            data=data,
            is_extended_id=False,
        )

    def encode(self, telemetry: Dict[str, Any]) -> List[can.Message]:
        """Encode telemetry dict into CAN frames.
        Returns list of can.Message objects ready to send.

        Composed from encode_signal_dicts + encode_message; output is
        byte-identical to the previous monolithic implementation.
        """
        frames = []
        for frame_id, signals in self.encode_signal_dicts(telemetry).items():
            try:
                frames.append(self.encode_message(frame_id, signals))
            except Exception as e:
                message = self.db.get_message_by_frame_id(frame_id)
                print(f"⚠️ Failed to encode {message.name} (0x{frame_id:X}): {e}")

        return frames

    def decode(self, frame: can.Message) -> Dict[str, Any]:
        """Decode a CAN frame back to signal values (for testing)."""
        try:
            message = self.db.get_message_by_frame_id(frame.arbitration_id)
            return message.decode(frame.data)
        except Exception:
            return {}

    @property
    def message_count(self):
        return len(self.db.messages)

    @property
    def signal_count(self):
        return sum(len(m.signals) for m in self.db.messages)
