#!/usr/bin/env python3
"""Seed the event catalog table (cms-<stage>-event-catalog) from ``EVENTS`` and ``OEM1_EVENTS``.

Every row is create-only: a missing row is put with ``attribute_not_exists(event_id)``; an existing
row is never put or updated. Other tools refine these rows after the first seed
(``align_event_catalog_signals.py``, ``tag_engine_only_rules.py``, live threshold changes), so the
live value always wins and the dry run lists where this seed differs ("live kept"). Change an
existing row with ``align_event_catalog_signals.py``. See ``SIGNAL_CATALOG_SEED.md``.

``--stage`` and ``--region`` are required (environment variables never fill them). Dry run is the
default and installs the process read-only guard before any AWS client exists; ``--apply`` writes.
Exit 0 = ok, 1 = refused (``--apply`` while a converted live threshold is still in pre-VSS 6.1 units),
2 = refused (bad flags), 3 = a read or write failed.

Usage (from the repo root)::

    deployment/.venv/bin/python deployment/scripts/seed_event_catalog.py --stage staging --region us-west-2
    deployment/.venv/bin/python deployment/scripts/seed_event_catalog.py --stage staging --region us-west-2 --apply

``make seed-event-catalog`` runs it with ``--apply``.
"""
import argparse
import os
import re
import sys
from decimal import Decimal

import boto3
from botocore.exceptions import BotoCoreError, ClientError

import align_event_catalog_signals
from _lib.event_gate_holds import GATE_HELD_CLOSED

_STAGE_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,31}$')
_REGION_RE = re.compile(r'^[a-z]{2}(-[a-z]+)+-\d$')


def table_name(stage):
    return f'cms-{stage}-event-catalog'


# ── Event Catalog Definitions ──────────────────────────────────────────────
EVENTS = [
    # ── SAFETY events ──────────────────────────────────────
    # condition_type: threshold
    {
        'event_id': 'safety.aeb_activation',
        'category': 'safety',
        'description': 'Automatic Emergency Braking activated',
        'severity': Decimal('3'),
        'severity_hint': 'P1',
        'trigger_signal': 'AEBActivation',
        'signal_id': Decimal('44'),
        'condition_type': 'simple',
        'threshold_operator': '=',
        'threshold_value': Decimal('1'),
        'json_fields': ['aeb_act'],
        'detection': 'cloud',
        'edge_candidate': True,
        'scheme_name': 'cms-safety-aeb-activation',
    },
    {
        'event_id': 'safety.esc_activation',
        'category': 'safety',
        'description': 'Electronic Stability Control activated',
        'severity': Decimal('2'),
        'severity_hint': 'P2',
        'trigger_signal': 'ESCActivation',
        'signal_id': Decimal('46'),
        'condition_type': 'threshold',
        'threshold_operator': '>',
        'threshold_value': Decimal('0'),
        'detection': 'cloud',
        'edge_candidate': True,
        'scheme_name': 'cms-safety-esc-activation',
    },
    {
        'event_id': 'safety.harsh_acceleration',
        'category': 'safety',
        'description': 'Sudden hard acceleration event',
        'severity': Decimal('1'),
        'severity_hint': 'P3',
        'trigger_signal': 'HarshAcceleration',
        'signal_id': Decimal('41'),
        'condition_type': 'simple',
        'threshold_operator': '>',
        'threshold_value': Decimal('3.5'),
        'json_fields': ['acceleration'],
        'detection': 'cloud',
        'edge_candidate': True,
        'scheme_name': 'cms-safety-harsh-accel',
    },
    {
        'event_id': 'safety.harsh_braking',
        'category': 'safety',
        'description': 'Sudden hard braking event',
        'severity': Decimal('1'),
        'severity_hint': 'P3',
        'trigger_signal': 'HarshBraking',
        'signal_id': Decimal('40'),
        'condition_type': 'simple',
        'threshold_operator': '<',
        'threshold_value': Decimal('-3.9'),
        'json_fields': ['deceleration'],
        'detection': 'cloud',
        'edge_candidate': True,
        'scheme_name': 'cms-safety-harsh-braking',
    },
    {
        'event_id': 'safety.harsh_cornering',
        'category': 'safety',
        'description': 'Aggressive cornering / harsh turn',
        'severity': Decimal('1'),
        'severity_hint': 'P3',
        'trigger_signal': 'HarshTurn',
        'signal_id': Decimal('42'),
        'condition_type': 'simple',
        'threshold_operator': '>',
        # deg/s: harsh_turn is signal 120 HarshTurn, a yaw rate. 45 deg/s is lateral acceleration above the
        # 4.4 m/s^2 harsh line at any speed over 12.5 mph (a = v * omega), and well above an ordinary junction turn
        # (~25 deg/s) or a lane change (2-5 deg/s). Issue 2026-12-15-harsh-cornering-threshold-unit; guard
        # tests/test_harsh_cornering_threshold_unit.py.
        'threshold_value': Decimal('45'),
        'json_fields': ['harsh_turn'],
        'detection': 'cloud',
        'edge_candidate': True,
        'scheme_name': 'cms-safety-harsh-cornering',
    },
    {
        'event_id': 'safety.lane_departure',
        'category': 'safety',
        'description': 'Unintended lane departure (lane-departure warning)',
        'severity': Decimal('2'),
        'severity_hint': 'P2',
        'trigger_signal': 'LaneDepartureWarning',
        'signal_id': Decimal('114'),
        'condition_type': 'simple',
        'threshold_operator': '=',
        'threshold_value': Decimal('1'),
        'json_fields': ['lane_departure_warn', 'laneDepartureWarning'],
        'detection': 'cloud',
        'edge_candidate': True,
        'scheme_name': 'cms-safety-lane-departure',
    },
    {
        'event_id': 'safety.speeding',
        'category': 'safety',
        'description': 'Vehicle exceeding speed threshold',
        'severity': Decimal('2'),
        'severity_hint': 'P2',
        'trigger_signal': 'VehicleSpeed',
        'signal_id': Decimal('1'),
        'condition_type': 'simple',
        'threshold_operator': '>',
        # km/h (66, VSS 6.1 D11): 65 mph. Guard: tests/test_vss_thresholds_units.py.
        'threshold_value': Decimal('104.61'),
        'json_fields': ['speed'],
        'detection': 'cloud',
        'edge_candidate': True,
        'scheme_name': 'cms-safety-speeding',
    },
    # condition_type: simple
    {
        'event_id': 'safety.collision_detected',
        'category': 'safety',
        'description': 'Collision detected — driver may be injured, stay in vehicle and call emergency services',
        'severity': Decimal('4'),
        'severity_hint': 'P0',
        'trigger_signal': 'ForwardCollisionWarning',
        'condition_type': 'simple',
        'threshold_operator': '=',
        'threshold_value': Decimal('1'),
        'duration_ms': Decimal('0'),
        # NO json_fields: held closed in _lib/event_gate_holds.GATE_HELD_CLOSED (no crash signal yet; its fields were
        # forward_collision_warning / ForwardCollisionWarning, a warning, which no tier sends). SafetyProcessor loads
        # no simple rule without json_fields, so this row cannot fire.
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'U3000_CRASH',
    },
    # condition_type: composite
    {
        'event_id': 'safety.drowsy_driving',
        'category': 'safety',
        'description': 'Erratic steering pattern indicating driver fatigue',
        'severity': Decimal('3'),
        'severity_hint': 'P1',
        'trigger_signal': 'LateralG',
        'signal_id': Decimal('76'),
        'condition_type': 'composite',
        'threshold_operator': '>',
        # m/s^2 (signal 127). Was > 1 on the unproduced lateral_g: kept at 1 as m/s^2, not 1 g (9.81 m/s^2,
        # the tyre-grip limit), since weaving at 60 mph is ~0.1 g (spec 2026-12-07-vss-6-1-signal-alignment T3.11).
        'threshold_value': Decimal('1'),
        'duration_ms': Decimal('30000'),
        # NO top-level json_fields: held closed in _lib/event_gate_holds.GATE_HELD_CLOSED (the threshold sits inside
        # normal cornering, and 3D.4 U4b found no restatement: see the reason there). SafetyProcessor.evaluateRule returns false unless one top-level
        # json_fields entry is in the record, before it reads composite_condition, so the other composite rows list
        # every condition's fields at the top level (review g3d3a W1) and the held rows list none (security g3d3a W).
        'detection': 'cloud',
        'edge_candidate': False,
        'composite_condition': {
            'conditions': [
                {
                    'json_fields': ['lateralG'],
                    'signal': 'lateralG',
                    'value': Decimal('1'),  # m/s^2, see threshold_value
                    'operator': '>',
                },
                {
                    'json_fields': ['speed'],
                    'signal': 'speed',
                    'value': Decimal('96.57'),  # km/h (66): 60 mph
                    'operator': '>',
                },
            ],
            'logic': 'AND',
        },
    },
    {
        'event_id': 'safety.phone_usage',
        'category': 'safety',
        'description': 'Phone usage while driving',
        'severity': Decimal('2'),
        'severity_hint': 'P2',
        'trigger_signal': 'PhoneUsage',
        'signal_id': Decimal('50'),
        'condition_type': 'composite',
        'threshold_operator': '=',
        'threshold_value': Decimal('1'),
        'duration_ms': Decimal('10000'),
        'json_fields': ['phone_use', 'speed'],  # every condition's fields; see drowsy_driving (review g3d3a W1)
        'detection': 'cloud',
        'edge_candidate': False,
        'composite_condition': {
            'conditions': [
                {
                    'json_fields': ['phone_use'],
                    'signal': 'phone_use',
                    'value': Decimal('1'),
                    'operator': '=',
                },
                {
                    'json_fields': ['speed'],
                    'signal': 'speed',
                    'value': Decimal('8.05'),  # km/h (66): 5 mph
                    'operator': '>',
                },
            ],
            'logic': 'AND',
        },
    },
    {
        'event_id': 'safety.seatbelt_unfastened',
        'category': 'safety',
        'description': 'Seatbelt unfastened while vehicle in motion',
        'severity': Decimal('1'),
        'severity_hint': 'P3',
        'trigger_signal': 'SeatbeltViolation',
        'signal_id': Decimal('51'),
        'condition_type': 'composite',
        'threshold_operator': '=',
        'threshold_value': Decimal('1'),
        # Violation polarity only (1 = unbelted), never `seatbelt` (1 = fastened on MQTT, 1 = unbelted on FWE 287):
        # issues/2026-12-11-seatbelt-violation-polarity.
        'json_fields': ['seatbelt_violation', 'SeatbeltViolation', 'speed'],
        'detection': 'cloud',
        'edge_candidate': False,
        'composite_condition': {
            'conditions': [
                {
                    'json_fields': ['seatbelt_violation', 'SeatbeltViolation'],
                    'signal': 'seatbelt_violation',
                    'value': Decimal('1'),
                    'operator': '=',
                },
                {
                    'json_fields': ['speed'],
                    'signal': 'speed',
                    'value': Decimal('8.05'),  # km/h (66): 5 mph
                    'operator': '>',
                },
            ],
            'logic': 'AND',
        },
    },
    {
        'event_id': 'safety.tailgating',
        'category': 'safety',
        'description': 'Following distance too close at speed',
        'severity': Decimal('2'),
        'severity_hint': 'P2',
        'trigger_signal': 'FollowingDistance',
        'signal_id': Decimal('77'),
        'condition_type': 'composite',
        'threshold_operator': '<',
        'threshold_value': Decimal('2000'),  # ms (1406, VSS 6.1 D11): the two-second rule
        'json_fields': ['following_distance', 'speed'],  # see drowsy_driving (review g3d3a W1)
        'detection': 'cloud',
        'edge_candidate': False,
        'composite_condition': {
            'conditions': [
                {
                    # 1406's field: the time gap in ms (the two-second rule; seconds until VSS 6.1 3D.4). Not
                    # followingDistance, which is metres (112) since VSS 6.1 T3.11.
                    'json_fields': ['following_distance'],
                    'signal': 'following_distance',
                    'value': Decimal('2000'),
                    'operator': '<',
                },
                {
                    'json_fields': ['speed'],
                    'signal': 'speed',
                    'value': Decimal('48.29'),  # km/h (66): 30 mph
                    'operator': '>',
                },
            ],
            'logic': 'AND',
        },
    },
    {
        'event_id': 'safety.unsafe_lane_change',
        'category': 'safety',
        'description': 'Lane change without turn signal at speed',
        'severity': Decimal('2'),
        'severity_hint': 'P2',
        'trigger_signal': 'LateralG',
        'signal_id': Decimal('76'),
        'condition_type': 'composite',
        'threshold_operator': '>',
        # m/s^2 (signal 127). Was > 3 on the unproduced lateral_g: kept at 3 as m/s^2 (~0.3 g, a sharp lane
        # change), not 3 g (29.4 m/s^2), which no road car reaches (spec 2026-12-07-vss-6-1-signal-alignment T3.11).
        # lateralG is signed (left +, right -), so the lateral condition is `abs>` 3, |lateralG| > 3 (3D.4 U4c).
        # SafetyProcessor.evalOp reads `abs>`; a JAR without it evaluates it as false, so the rule is inert until the
        # processor deploys. threshold_operator stays `>`: evaluateRule reads only the conditions' operators for a
        # composite row, and the campaign wizard copies threshold_operator into a FleetWise expression.
        'threshold_value': Decimal('3'),
        'json_fields': ['lateralG', 'turn_signal', 'TurnSignalActive', 'speed'],  # see drowsy_driving (g3d3a W1)
        'detection': 'cloud',
        'edge_candidate': False,
        'composite_condition': {
            'conditions': [
                {
                    'json_fields': ['lateralG'],
                    'signal': 'lateralG',
                    'value': Decimal('3'),  # m/s^2, see threshold_value
                    'operator': 'abs>',  # |lateralG| > 3: both directions (3D.4 U4c)
                },
                {
                    'json_fields': ['turn_signal', 'TurnSignalActive'],
                    'signal': 'turn_signal',
                    'value': Decimal('0'),
                    'operator': '=',
                },
                {
                    'json_fields': ['speed'],
                    'signal': 'speed',
                    'value': Decimal('64.38'),  # km/h (66): 40 mph
                    'operator': '>',
                },
            ],
            'logic': 'AND',
        },
    },

    # ── MAINTENANCE events ──────────────────────────────────────
    # condition_type: simple
    {
        'event_id': 'maintenance.brake_system_fault',
        'category': 'maintenance',
        'description': 'Brake system fault — stop driving, do not operate vehicle',
        'severity': Decimal('4'),
        'severity_hint': 'P0',
        'trigger_signal': 'BrakeSystemStatus',
        'condition_type': 'simple',
        'threshold_operator': '=',
        'threshold_value': Decimal('1'),
        'json_fields': ['brake_system_fault', 'brake_fault_active'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'C1234',
    },
    {
        'event_id': 'maintenance.brake_wear',
        'category': 'maintenance',
        'description': 'Brake pad wear exceeding threshold',
        'severity': Decimal('2'),
        'severity_hint': 'P2',
        'trigger_signal': 'BrakeWear',
        'condition_type': 'simple',
        'threshold_operator': '>',
        'threshold_value': Decimal('80'),
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'C1213',
        'dtc_code_promoted_at': '2026-05-04T15:21:15.381777Z',
        'dtc_code_source': 'promoted-2026-05-04',
    },
    {
        'event_id': 'maintenance.camshaft_sensor_fault',
        'requires_engine': True,  # combustion-only: skipped for electric cars (Flink EventCatalogEvaluator)
        'category': 'maintenance',
        'description': 'Camshaft position sensor circuit fault — engine stall risk',
        'severity': Decimal('3'),
        'severity_hint': 'P1',
        'trigger_signal': 'CamshaftSensorStatus',
        'condition_type': 'simple',
        'threshold_operator': '=',
        'threshold_value': Decimal('1'),
        'json_fields': ['camshaft_sensor_fault'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'P0340',
    },
    {
        'event_id': 'maintenance.catalyst_efficiency_low',
        'requires_engine': True,  # combustion-only: skipped for electric cars (Flink EventCatalogEvaluator)
        'category': 'maintenance',
        'description': 'Catalytic converter efficiency below threshold — emissions issue',
        'severity': Decimal('2'),
        'severity_hint': 'P2',
        'trigger_signal': 'CatalystEfficiency',
        'condition_type': 'simple',
        'threshold_operator': '<',
        'threshold_value': Decimal('85'),
        'json_fields': ['catalyst_efficiency'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'P0420',
    },
    {
        'event_id': 'maintenance.coolant_critical_overheat',
        'category': 'maintenance',
        'description': 'Engine coolant critically overheated — stop driving, let engine cool',
        'severity': Decimal('4'),
        'severity_hint': 'P0',
        'trigger_signal': 'CoolantTemp',
        'condition_type': 'simple',
        'threshold_operator': '>',
        # °C, the unit of coolant_temp (257) since VSS 6.1 D11 (was 257 °F). 125 °C is
        # the VFO classifier's P0 value. Guard: tests/test_coolant_threshold_units_offline.py,
        # tests/test_vss_thresholds_units.py.
        'threshold_value': Decimal('125'),
        'json_fields': ['coolant_temp'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'P0217',
    },
    {
        'event_id': 'maintenance.ecu_internal_flag',
        'category': 'maintenance',
        'description': 'ECU internal diagnostic flag set — monitor only',
        'severity': Decimal('1'),
        'severity_hint': 'P3',
        'trigger_signal': 'ECUInternalStatus',
        'condition_type': 'simple',
        'threshold_operator': '=',
        'threshold_value': Decimal('1'),
        'json_fields': ['ecu_internal_flag'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'B1000',
    },
    {
        'event_id': 'maintenance.engine_misfire_severe',
        'requires_engine': True,  # combustion-only: skipped for electric cars (Flink EventCatalogEvaluator)
        'category': 'maintenance',
        'description': 'Severe engine misfire — catalytic converter damage imminent',
        'severity': Decimal('3'),
        'severity_hint': 'P1',
        'trigger_signal': 'MisfireCount',
        'condition_type': 'simple',
        'threshold_operator': '>',
        'threshold_value': Decimal('50'),
        'json_fields': ['misfire_count'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'P0300',
    },
    {
        'event_id': 'maintenance.engine_overspeed',
        'requires_engine': True,  # combustion-only: skipped for electric cars (Flink EventCatalogEvaluator)
        'category': 'maintenance',
        'description': 'Engine RPM exceeding safe limit',
        'severity': Decimal('3'),
        'severity_hint': 'P1',
        'trigger_signal': 'EngineRPM',
        'condition_type': 'simple',
        'threshold_operator': '>',
        'threshold_value': Decimal('6500'),
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'P0219',
        'dtc_code_promoted_at': '2026-05-04T15:21:15.381777Z',
        'dtc_code_source': 'promoted-2026-05-04',
    },
    {
        'event_id': 'maintenance.ev_battery_thermal_event',
        'category': 'maintenance',
        'description': 'EV high-voltage battery thermal event — stop driving immediately, evacuate',
        'severity': Decimal('4'),
        'severity_hint': 'P0',
        'trigger_signal': 'BatteryTempMax',
        'condition_type': 'simple',
        'threshold_operator': '>',
        'threshold_value': Decimal('60'),
        'json_fields': ['battery_temp_max'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'P0A80',
    },
    {
        'event_id': 'maintenance.filter_replacement',
        'category': 'maintenance',
        'description': 'Air filter life remaining below threshold',
        'severity': Decimal('1'),
        'severity_hint': 'P3',
        'trigger_signal': 'FilterLife',
        'condition_type': 'simple',
        'threshold_operator': '<',
        'threshold_value': Decimal('10'),
        'detection': 'cloud',
        'edge_candidate': False,
    },
    {
        'event_id': 'maintenance.high_engine_temp',
        'requires_engine': True,  # combustion-only: skipped for electric cars (Flink EventCatalogEvaluator)
        # Engine temperature only: don't give this rule a coolant field EVs also send
        # (coolant_temp); EV coolant overheat is coolant_critical_overheat / thermal_runaway.
        'category': 'maintenance',
        'description': 'Engine temperature critically high',
        'severity': Decimal('3'),
        'severity_hint': 'P1',
        'trigger_signal': 'EngineTemp',
        'condition_type': 'simple',
        # Same fields and order as align_event_catalog_signals.DESIRED. Both carry °F: engineTemp
        # (signal 57, DBC EngineTemp "degF"), eng_temp (simulator only, same base). Not
        # powertrainEngineCoolantTemp: it is the FWE coolant_temp, which EVs send (see above).
        'json_fields': ['engineTemp', 'eng_temp'],
        'threshold_operator': '>',
        # °F, the unit of engineTemp/eng_temp (ID 57, not converted by VSS 6.1 D11; the simulator sends
        # 190-210 running, 235-245 forced). Was 110 from the first seed (2026-03-06): 110 °C = 230 °F, the value
        # seed_signal_catalog.py and the simulator's alert use; 110 read as °F fired on every running engine.
        'threshold_value': Decimal('230'),
        'detection': 'cloud',
        'edge_candidate': False,
        # No dtc_code ON PURPOSE. P0118 is "Engine Coolant Temperature Sensor 1
        # Circuit High" — a sensor-circuit fault, owned by diagnostics.dtc.P0118.
        # This row is the physical overheat condition (EngineTemp > 230 °F) and owns
        # no DTC code. Consistent with seed_signal_catalog.py, which sets
        # dtc_code None here for the same reason, and with dedup_dtc_catalog.py,
        # which re-homed this row away from owning a code.
        # A 'promoted-2026-05-04' dtc_code was removed here 2026-09-09 after it
        # recreated a live collision on re-seed. Enforced offline by
        # tests/test_seed_catalog_dtc_uniqueness_offline.py — do not re-promote a
        # code onto this row without making that guard fail first.
    },
    {
        'event_id': 'maintenance.invalid_data_from_ecm',
        'category': 'maintenance',
        'description': 'Invalid data received from ECM — intermittent comm issue',
        'severity': Decimal('2'),
        'severity_hint': 'P2',
        'trigger_signal': 'ECMDataValid',
        'condition_type': 'simple',
        'threshold_operator': '=',
        'threshold_value': Decimal('0'),
        'json_fields': ['ecm_data_valid'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'U0401',
    },
    {
        'event_id': 'maintenance.lean_fuel_mixture',
        'requires_engine': True,  # combustion-only: skipped for electric cars (Flink EventCatalogEvaluator)
        'category': 'maintenance',
        'description': 'Air/fuel mixture too lean on bank 1 — reduced fuel economy',
        'severity': Decimal('2'),
        'severity_hint': 'P2',
        'trigger_signal': 'FuelMixtureBank1',
        'condition_type': 'simple',
        'threshold_operator': '<',
        'threshold_value': Decimal('14'),
        'json_fields': ['fuel_mixture_bank1'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'P0171',
    },
    {
        'event_id': 'maintenance.lost_comm_pcm',
        'category': 'maintenance',
        'description': 'Lost communication with powertrain control module',
        'severity': Decimal('3'),
        'severity_hint': 'P1',
        'trigger_signal': 'PCMCommStatus',
        'condition_type': 'simple',
        'threshold_operator': '=',
        'threshold_value': Decimal('0'),
        'json_fields': ['pcm_comm_status'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'U0100',
    },
    {
        'event_id': 'maintenance.low_battery',
        'category': 'maintenance',
        'description': 'Battery voltage below safe threshold',
        'severity': Decimal('2'),
        'severity_hint': 'P2',
        'trigger_signal': 'BatteryVoltage',
        'condition_type': 'simple',
        'threshold_operator': '<',
        'threshold_value': Decimal('12'),
        'detection': 'cloud',
        'edge_candidate': False,
    },
    {
        'event_id': 'maintenance.low_brake_fluid',
        'category': 'maintenance',
        'description': 'Brake fluid low — limited driving until serviced',
        'severity': Decimal('3'),
        'severity_hint': 'P1',
        'trigger_signal': 'BrakeFluidLevel',
        'condition_type': 'simple',
        'threshold_operator': '<',
        'threshold_value': Decimal('20'),
        'json_fields': ['brake_fluid_level'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'C1241',
    },
    {
        'event_id': 'maintenance.low_fuel',
        'requires_engine': True,  # combustion-only: skipped for electric cars (Flink EventCatalogEvaluator)
        'category': 'maintenance',
        'description': 'Fuel level critically low',
        'severity': Decimal('1'),
        'severity_hint': 'P3',
        'trigger_signal': 'FuelLevel',
        'condition_type': 'simple',
        'threshold_operator': '<',
        'threshold_value': Decimal('5'),
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'P0461',
    },
    {
        'event_id': 'maintenance.low_oil_pressure',
        'requires_engine': True,  # combustion-only: skipped for electric cars (Flink EventCatalogEvaluator)
        'category': 'maintenance',
        'description': 'Engine oil pressure below safe threshold',
        'severity': Decimal('2'),
        'severity_hint': 'P2',
        'trigger_signal': 'OilPressure',
        'condition_type': 'simple',
        'threshold_operator': '<',
        'threshold_value': Decimal('137.89'),  # kPa (55, VSS 6.1 D11): 20 PSI
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'P0520',
        'dtc_code_promoted_at': '2026-05-04T15:21:15.381777Z',
        'dtc_code_source': 'promoted-2026-05-04',
    },
    {
        'event_id': 'maintenance.oil_life_low',
        'requires_engine': True,  # combustion-only: skipped for electric cars (Flink EventCatalogEvaluator)
        'category': 'maintenance',
        'description': 'Oil life remaining below threshold',
        'severity': Decimal('1'),
        'severity_hint': 'P3',
        'trigger_signal': 'OilLife',
        'condition_type': 'simple',
        'threshold_operator': '<',
        'threshold_value': Decimal('10'),
        'detection': 'cloud',
        'edge_candidate': False,
    },
    {
        'event_id': 'maintenance.pcm_processor_fault',
        'category': 'maintenance',
        'description': 'Powertrain control module processor fault — may cause stalling',
        'severity': Decimal('3'),
        'severity_hint': 'P1',
        'trigger_signal': 'PCMStatus',
        'condition_type': 'simple',
        'threshold_operator': '=',
        'threshold_value': Decimal('1'),
        'json_fields': ['pcm_fault_active'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'P0606',
    },
    {
        'event_id': 'maintenance.small_evap_leak',
        'requires_engine': True,  # combustion-only: skipped for electric cars (Flink EventCatalogEvaluator)
        'category': 'maintenance',
        'description': 'Small evaporative emissions leak detected',
        'severity': Decimal('1'),
        'severity_hint': 'P3',
        'trigger_signal': 'EvapLeakDetected',
        'condition_type': 'simple',
        'threshold_operator': '=',
        'threshold_value': Decimal('1'),
        'json_fields': ['evap_leak_detected'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'P0442',
    },
    {
        'event_id': 'maintenance.system_voltage_low_minor',
        'category': 'maintenance',
        'description': 'System voltage slightly low — alternator degrading',
        'severity': Decimal('1'),
        'severity_hint': 'P3',
        'trigger_signal': 'BatteryVoltage',
        'condition_type': 'simple',
        'threshold_operator': '<',
        'threshold_value': Decimal('12.4'),
        'json_fields': ['batteryVoltage'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'P0562',
    },
    {
        'event_id': 'maintenance.thermal_runaway',
        'category': 'maintenance',
        'description': 'Thermal runaway detected — engine compartment fire risk, exit vehicle immediately',
        'severity': Decimal('4'),
        'severity_hint': 'P0',
        'trigger_signal': 'CoolantTemp',
        'condition_type': 'simple',
        'threshold_operator': '>',
        # °C since VSS 6.1 D11: 280 °F. The original 200 °C (392 °F) was above the
        # DBC's 369.5 °F ceiling, so it could never fire. 137.78 °C stays above the
        # 125 °C stop-driving rule, and its forced-event target (x1.3 = 179.1 °C)
        # stays under the catalog's 187.78 °C ceiling.
        # Guard: tests/test_coolant_threshold_units_offline.py, tests/test_vss_thresholds_units.py.
        'threshold_value': Decimal('137.78'),
        'duration_ms': Decimal('0'),
        'json_fields': ['coolant_temp', 'CoolantTemp'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'B0001_FIRE',
    },
    {
        'event_id': 'maintenance.tire_pressure',
        'category': 'maintenance',
        'description': 'Tire pressure below safe threshold',
        'severity': Decimal('2'),
        'severity_hint': 'P2',
        'trigger_signal': 'TirePressureFL',
        # Every wheel on every ingestion path; kept equal to align_event_catalog_signals.py
        # DESIRED (tests/test_tire_pressure_p2_rule_offline.py).
        'json_fields': [
            'tire_pressure_fl', 'tire_pressure_fr', 'tire_pressure_rl', 'tire_pressure_rr',
            'tire_fl', 'tire_fr', 'tire_rl', 'tire_rr',
        ],
        'condition_type': 'simple',
        'threshold_operator': '<',
        'threshold_value': Decimal('172.36'),  # kPa (196-205, VSS 6.1 D11): 25 PSI (user decision 2026-12-10)
        'detection': 'cloud',
        'edge_candidate': False,
    },
    {
        'event_id': 'maintenance.tire_tread_low',
        'category': 'maintenance',
        'description': 'Tire tread depth below safe minimum',
        'severity': Decimal('2'),
        'severity_hint': 'P2',
        'trigger_signal': 'TireTreadFL',
        'condition_type': 'simple',
        'threshold_operator': '<',
        'threshold_value': Decimal('3'),
        'detection': 'cloud',
        'edge_candidate': False,
    },
    {
        'event_id': 'maintenance.traction_control_fault',
        'category': 'maintenance',
        'description': 'Traction control / stability system disabled — reduced safety at speed',
        'severity': Decimal('3'),
        'severity_hint': 'P1',
        'trigger_signal': 'TractionControlStatus',
        'condition_type': 'simple',
        'threshold_operator': '=',
        'threshold_value': Decimal('1'),
        'json_fields': ['traction_control_fault'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'C1201',
    },
    {
        'event_id': 'maintenance.transmission_failure',
        'category': 'maintenance',
        'description': 'Transmission failure with limp mode — stop driving, tow required',
        'severity': Decimal('4'),
        'severity_hint': 'P0',
        'trigger_signal': 'TransmissionStatus',
        'condition_type': 'simple',
        'threshold_operator': '=',
        'threshold_value': Decimal('1'),
        'json_fields': ['transmission_fault_active'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'P0700',
    },
    {
        'event_id': 'maintenance.turbo_underboost',
        'requires_engine': True,  # combustion-only: skipped for electric cars (Flink EventCatalogEvaluator)
        'category': 'maintenance',
        'description': 'Turbo/supercharger underboost — reduced power, continue with caution',
        'severity': Decimal('3'),
        'severity_hint': 'P1',
        'trigger_signal': 'TurboBoost',
        'condition_type': 'simple',
        'threshold_operator': '<',
        'threshold_value': Decimal('5'),
        'duration_ms': Decimal('0'),
        'json_fields': ['turbo_boost', 'TurboBoost'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'P0299',
    },
    {
        'event_id': 'maintenance.wheel_speed_sensor_lf',
        'category': 'maintenance',
        'description': 'Left-front wheel speed sensor circuit issue — ABS degraded',
        'severity': Decimal('2'),
        'severity_hint': 'P2',
        'trigger_signal': 'WheelSpeedSensorLF',
        'condition_type': 'simple',
        'threshold_operator': '=',
        'threshold_value': Decimal('1'),
        'json_fields': ['wheel_speed_sensor_lf_fault'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'C0035',
    },
    {
        'event_id': 'maintenance.wheel_speed_sensor_rf',
        'category': 'maintenance',
        'description': 'Right-front wheel speed sensor circuit issue — ABS degraded',
        'severity': Decimal('2'),
        'severity_hint': 'P2',
        'trigger_signal': 'WheelSpeedSensorRF',
        'condition_type': 'simple',
        'threshold_operator': '=',
        'threshold_value': Decimal('1'),
        'json_fields': ['wheel_speed_sensor_rf_fault'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'C0040',
    },
]



# ── OEM1 catalog additions (A2.2 of spec 2026-06-01-cms-oem1-transform-manifest-staging-e2e) ──
# 13 new events + 2 new categories added to CMS BASE catalog (not OEM1-only).
# Uses conditional put (attribute_not_exists) for idempotency.
OEM1_EVENTS = [
    # ── maintenance ──────────────────────────────────────────────────────
    {
        'event_id': 'maintenance.washer_fluid_low',
        'category': 'maintenance',
        'description': 'Windshield washer fluid level critically low',
        'severity': Decimal('1'),
        'severity_hint': 'P3',
        'trigger_signal': 'WasherFluidLevel',
        'condition_type': 'simple',
        'threshold_operator': '<',
        'threshold_value': Decimal('10'),
        'detection': 'cloud',
        'edge_candidate': False,
    },
    {
        'event_id': 'maintenance.trailer_brake_disconnected',
        'category': 'maintenance',
        'description': 'Trailer brake connection lost or disconnected',
        'severity': Decimal('3'),
        'severity_hint': 'P1',
        'trigger_signal': 'TrailerBrakeStatus',
        'condition_type': 'simple',
        'threshold_operator': '=',
        'threshold_value': Decimal('0'),
        # issue 2026-12-05-fwe-unreachable-fault-rules: frame-457 signal 322 json_field
        'json_fields': ['trailer_brake_fault'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'C0091',
    },
    {
        'event_id': 'maintenance.check_engine_light',
        'category': 'maintenance',
        'description': 'Check engine / malfunction indicator lamp illuminated',
        'severity': Decimal('2'),
        'severity_hint': 'P2',
        'trigger_signal': 'MILStatus',
        'condition_type': 'simple',
        'threshold_operator': '=',
        'threshold_value': Decimal('1'),
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'P0001',
    },
    {
        'event_id': 'maintenance.def_level_low',
        'requires_engine': True,  # combustion-only: skipped for electric cars (Flink EventCatalogEvaluator)
        'category': 'maintenance',
        'description': 'Diesel exhaust fluid (DEF/AdBlue) level critically low',
        'severity': Decimal('2'),
        'severity_hint': 'P2',
        'trigger_signal': 'DEFLevel',
        'condition_type': 'simple',
        'threshold_operator': '<',
        'threshold_value': Decimal('10'),
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'P205B',
    },
    {
        'event_id': 'maintenance.powertrain_malfunction',
        'category': 'maintenance',
        'description': 'Powertrain malfunction indicator — reduced performance mode active',
        'severity': Decimal('3'),
        'severity_hint': 'P1',
        'trigger_signal': 'PowertrainMalfunctionStatus',
        'condition_type': 'simple',
        'threshold_operator': '=',
        'threshold_value': Decimal('1'),
        # The dedicated fault field only (issue 2026-10-16-event-catalog-ordinary-field-faults).
        'json_fields': ['powertrain_malfunction'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'P0607',
    },
    {
        'event_id': 'maintenance.charge_system_fault',
        'category': 'maintenance',
        'description': 'Charging system fault — alternator or belt issue detected',
        'severity': Decimal('2'),
        'severity_hint': 'P2',
        'trigger_signal': 'ChargeSystemStatus',
        'condition_type': 'simple',
        'threshold_operator': '=',
        'threshold_value': Decimal('1'),
        # The dedicated fault field only (issue 2026-10-16-event-catalog-ordinary-field-faults).
        'json_fields': ['charge_system_fault'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'P0620',
    },
    {
        'event_id': 'maintenance.water_in_fuel',
        'requires_engine': True,  # combustion-only: skipped for electric cars (Flink EventCatalogEvaluator)
        'category': 'maintenance',
        'description': 'Water detected in fuel system — drain before operation',
        'severity': Decimal('3'),
        'severity_hint': 'P1',
        'trigger_signal': 'WaterInFuelStatus',
        'condition_type': 'simple',
        'threshold_operator': '=',
        'threshold_value': Decimal('1'),
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'P0093',
    },
    # ── safety ────────────────────────────────────────────────────────────
    {
        'event_id': 'safety.airbag_warning',
        'category': 'safety',
        'description': 'Airbag / supplemental restraint system fault — do not disable airbags',
        'severity': Decimal('3'),
        'severity_hint': 'P1',
        'trigger_signal': 'AirbagSystemStatus',
        'condition_type': 'simple',
        'threshold_operator': '=',
        'threshold_value': Decimal('1'),
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'B0001',
    },
    {
        'event_id': 'safety.antilock_brake_fault',
        'category': 'safety',
        'description': 'Anti-lock braking system fault — braking distances may increase',
        'severity': Decimal('3'),
        'severity_hint': 'P1',
        'trigger_signal': 'ABSFaultStatus',
        'condition_type': 'simple',
        'threshold_operator': '=',
        'threshold_value': Decimal('1'),
        # The dedicated fault field only (issue 2026-10-16-event-catalog-ordinary-field-faults).
        'json_fields': ['abs_fault'],
        'detection': 'cloud',
        'edge_candidate': False,
        # No dtc_code ON PURPOSE. C0035 is "Left Front Wheel Speed Sensor Circuit"
        # per SAE J2012, and is owned by maintenance.wheel_speed_sensor_lf in
        # EVENTS. dedup_dtc_catalog.py re-homed this row away from C0035 on
        # 2026-09-02; the code was still present here, so any OEM1 seed recreated
        # the collision with a conflicting severity_hint (P1 here vs P2 there).
        # Removed 2026-09-09. Enforced offline by
        # tests/test_seed_catalog_dtc_uniqueness_offline.py — an ABS-specific code
        # may be added here, but not one already owned by another row.
    },
    {
        'event_id': 'safety.service_steering',
        'category': 'safety',
        'description': 'Electric power steering fault — increased steering effort required',
        'severity': Decimal('3'),
        'severity_hint': 'P1',
        'trigger_signal': 'SteeringSystemStatus',
        'condition_type': 'simple',
        'threshold_operator': '=',
        'threshold_value': Decimal('1'),
        # The dedicated fault field only (issue 2026-10-16-event-catalog-ordinary-field-faults).
        'json_fields': ['steering_fault'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'C0460',
    },
    {
        'event_id': 'safety.lighting_system_failure',
        'category': 'safety',
        'description': 'Exterior lighting system failure — headlight, brake light, or turn signal out',
        'severity': Decimal('2'),
        'severity_hint': 'P2',
        'trigger_signal': 'LightingSystemStatus',
        'condition_type': 'simple',
        'threshold_operator': '=',
        'threshold_value': Decimal('1'),
        # The dedicated fault field only (issue 2026-10-16-event-catalog-ordinary-field-faults).
        'json_fields': ['lighting_system_fault'],
        'detection': 'cloud',
        'edge_candidate': False,
        'dtc_code': 'B1004',
    },
    # ── commercial (NEW CATEGORY) ─────────────────────────────────────────
    {
        'event_id': 'commercial.power_take_off_engaged',
        'category': 'commercial',
        'description': 'Power take-off (PTO) engaged — equipment operating from vehicle drive system',
        'severity': Decimal('1'),
        'severity_hint': 'P3',
        'trigger_signal': 'PowerTakeOffStatus',
        'condition_type': 'simple',
        'threshold_operator': '=',
        'threshold_value': Decimal('1'),
        'detection': 'cloud',
        'edge_candidate': True,
    },
    {
        'event_id': 'commercial.excessive_idle',
        'category': 'commercial',
        'description': 'Excessive engine idle detected — exceeds fleet policy idle threshold',
        'severity': Decimal('1'),
        'severity_hint': 'P3',
        'trigger_signal': 'TotalEngineTimeIdle',
        'condition_type': 'threshold',
        'threshold_operator': '>',
        'threshold_value': Decimal('1800'),
        'detection': 'cloud',
        'edge_candidate': True,
    },
]


def _assert_holds(events):
    """Refuse to write a GATE_HELD_CLOSED row that carries top-level json_fields: put_item would arm the gate the
    aligner holds closed (security review g3d3a cycle 1 W). Raises before any write."""
    armed = sorted(e['event_id'] for e in events if e['event_id'] in GATE_HELD_CLOSED and e.get('json_fields'))
    if armed:
        raise ValueError(f"held-closed rows carry top-level json_fields (see _lib/event_gate_holds.py): {armed}")


def _old_units_refusal(table, name):
    """The refusal message when a converted threshold in the live table is still OLD (pre-VSS 6.1 units), else None.
    --apply creates missing rows with VSS-unit thresholds, and between D7 steps 3 and 4 the readers deliver old units,
    so a created P0 coolant row would fire on every car (security review g3d4a cycle 2 W1). An empty table, missing
    rows, VSS or OTHER values proceed. Scan only."""
    old = align_event_catalog_signals.old_unit_rules_on_table(table)
    if old:
        return align_event_catalog_signals.refuse_old_units_message("seed_event_catalog --apply", name, old)
    return None


def seed_rows():
    """Every seed row, ``EVENTS`` then ``OEM1_EVENTS``."""
    return list(EVENTS) + list(OEM1_EVENTS)


def _is_conditional_failure(exc):
    return isinstance(exc, ClientError) and exc.response.get('Error', {}).get('Code') == 'ConditionalCheckFailedException'


def _create(table, item):
    """Put a missing row; refused (ConditionalCheckFailedException) if the row exists."""
    table.put_item(Item=item, ConditionExpression='attribute_not_exists(event_id)')


def seed_table(table, name, rows, dry_run):
    """Create the missing rows of ``rows`` in ``table``. Returns the exit code (0 or 3)."""
    print(f"→ {name} ({'dry-run' if dry_run else 'apply'}): {len(rows)} seed rows")
    created, existing, failed = 0, 0, 0
    for item in rows:
        eid = item['event_id']
        try:
            live = table.get_item(Key={'event_id': eid}, ConsistentRead=True).get('Item')
        except (ClientError, BotoCoreError) as exc:
            failed += 1
            print(f"FAILED {eid}: read failed: {exc}", file=sys.stderr)
            continue
        if live is not None:
            existing += 1
            print(f"  exists {eid}")
            for k in item:
                if k != 'event_id' and live.get(k) != item[k]:
                    print(f"    differs {k} (live kept)")
            continue
        if dry_run:
            created += 1
            print(f"  would create {eid}")
            continue
        try:
            _create(table, item)
        except ClientError as exc:
            if _is_conditional_failure(exc):
                existing += 1
                print(f"  exists {eid} (created since read; skipped)")
                continue
            failed += 1
            print(f"FAILED {eid}: write failed: {exc}", file=sys.stderr)
            continue
        except BotoCoreError as exc:
            failed += 1
            print(f"FAILED {eid}: write failed: {exc}", file=sys.stderr)
            continue
        created += 1
        print(f"  created {eid}")
    verb = 'would create' if dry_run else 'created'
    print(f"  {name}: {created} {verb}, {existing} exist (skipped), {failed} failed"
          + ('; DRY RUN, no writes performed' if dry_run else ''))
    return 3 if failed else 0


def seed(stage, region, profile=None, dry_run=True, _resource=None):
    """Seed the event catalog. ``_resource`` is for tests (a DynamoDB resource-like object)."""
    if _resource is None:
        _resource = boto3.Session(profile_name=profile, region_name=region).resource('dynamodb')
    rows = seed_rows()
    _assert_holds(rows)
    name = table_name(stage)
    print(f"→ Stage {stage}, region {region}, profile {profile or '(default)'}, {'dry run' if dry_run else 'apply'}")
    table = _resource.Table(name)
    # --apply only, before any write; the dry run writes nothing (as seed_vsa_demo_events.seed).
    if not dry_run:
        try:
            refusal = _old_units_refusal(table, name)
        except (ClientError, BotoCoreError) as exc:
            # A failed units scan is a read failure (rc 3), not a refusal (rc 1); nothing is written either way.
            print(f"error: old-units scan of {name} failed: {exc}", file=sys.stderr)
            return 3
        if refusal:
            print(refusal, file=sys.stderr)
            return 1
    return seed_table(table, name, rows, dry_run)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Seed the CMS event catalog (create-only; dry run by default).')
    parser.add_argument('--stage', help='Deployment stage, e.g. staging (required)')
    parser.add_argument('--region', help='AWS region, e.g. us-west-2 (required)')
    parser.add_argument('--profile', default=os.environ.get('AWS_PROFILE'),
                        help='AWS profile (default: AWS_PROFILE env var or none)')
    parser.add_argument('--apply', action='store_true', help='Write missing rows (default: dry run)')
    args = parser.parse_args(argv)

    # Checked before any boto3 session, client or resource exists.
    missing = [flag for flag, value in (('--stage', args.stage), ('--region', args.region)) if not value]
    if missing:
        print(f"error: --stage and --region are required (missing: {' '.join(missing)})", file=sys.stderr)
        return 2
    if not _STAGE_RE.match(args.stage):
        print(f"error: --stage {args.stage!r} is not a stage name (lowercase letters, digits, '-')", file=sys.stderr)
        return 2
    if not _REGION_RE.match(args.region):
        print(f"error: --region {args.region!r} is not an AWS region name", file=sys.stderr)
        return 2

    dry_run = not args.apply
    if dry_run:
        # Imported here so the read-only guard is installed only for the dry run.
        import readonly_guard  # noqa: PLC0415
        readonly_guard.install_process_guard()
    return seed(args.stage, args.region, profile=args.profile, dry_run=dry_run)


if __name__ == '__main__':
    sys.exit(main())
