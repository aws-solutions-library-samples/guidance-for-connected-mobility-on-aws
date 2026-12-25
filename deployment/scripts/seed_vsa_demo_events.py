#!/usr/bin/env python3
"""
Seed VSA Demo Events — extends cms-{stage}-event-catalog with DTC-bearing
events across all four VSA triage severity bands (P0-P3), supporting the
"force a P0" demo capability.

What this adds:
  * 18 new events (maintenance category) covering brakes, powertrain,
    cooling, electrical, transmission, sensor faults.
  * Each event carries a real DTC code (`dtc_code`) so that the realtime
    telemetry simulator can write an active-DTC row to
    `cms-<stage>-storage-dtc-history` in addition to the usual telemetry
    manipulation.
  * Each event has a `severity_hint` field declaring which VSA triage
    level it should produce ("P0" | "P1" | "P2" | "P3"). This is
    metadata only — the VFO triage classifier derives its level from raw
    signal values + the dtc_severity.yaml lookup, not from this field.
    The hint exists so tools, docs, and the force-event API can pivot
    on P-level without replicating the classifier's logic.

Severity encoding (numeric):
  1 = informational / P3 (monitor)
  2 = warning / P2 (service soon)
  3 = urgent / P1 (service within days)
  4 = critical / P0 (stop driving)  ← new level, extends the existing 1-3

The four original safety events that used severity=3 ("aeb_activation",
"esc_activation-ish", "drowsy_driving") are NOT modified here — those
represent active ADAS interventions, not triage-level severity. If we
later want to also emit P-levels for those, they'd be bumped as a
separate decision.

Dry run by default; existing rows get SET on drifted seed-owned keys;
missing rows get a conditional create; fields the seed doesn't carry are
kept. Exit 0 = ok, 1 = --apply refused because a converted threshold in
the table is still in pre-VSS 6.1 units (run the D7 step 4 units switch
first), 2 = refused (bad flags), 3 = a read, write, or read-back failed.

Usage (from the repo root)::

    # Dry run (default — no writes):
    deployment/.venv/bin/python deployment/scripts/seed_vsa_demo_events.py --stage staging --region us-west-2

    # Apply writes:
    deployment/.venv/bin/python deployment/scripts/seed_vsa_demo_events.py --stage staging --region us-west-2 --apply

    # Optional AWS profile:
    deployment/.venv/bin/python deployment/scripts/seed_vsa_demo_events.py --stage staging --region us-west-2 --profile my-profile --apply

    # List what would be seeded, grouped by severity_hint (no AWS needed):
    deployment/.venv/bin/python deployment/scripts/seed_vsa_demo_events.py --list

    # Limit to specific event IDs:
    deployment/.venv/bin/python deployment/scripts/seed_vsa_demo_events.py --stage staging --region us-west-2 --apply --event-id maintenance.flat_tire

Companion work in the VFO repo:
  * lambdas/shared/dtc_severity.yaml — every DTC code here must exist
    there with matching severity + safe_to_drive so the classifier
    produces the intended P-level.
  * realtime_telemetry_simulator.py — firing one of these events must
    also PutItem into cms-<stage>-storage-dtc-history.
  * simulation_api.py — exposes the trigger endpoint.
"""
import argparse
import os
import sys
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Attr
from botocore.exceptions import BotoCoreError, ClientError

import align_event_catalog_signals
import readonly_guard


# ── Event definitions ────────────────────────────────────────────────────────
#
# Each row MUST include: event_id, category, description, severity,
# trigger_signal, condition_type, threshold_operator, threshold_value,
# detection, edge_candidate, dtc_code, severity_hint.
#
# json_fields drives which telemetry field(s) the simulator pushes past the
# threshold. If omitted the simulator falls back to trigger_signal.
#
# SEVERITY AND SEVERITY_HINT ARE NOT INTERCHANGEABLE.  See
# docs/SEVERITY_VOCABULARY.md for the canonical mapping.  Summary:
#
#   severity_hint (SAE DTC)   severity (legacy numeric)   canonical (UI)
#   ───────────────────────   ─────────────────────────   ──────────────
#   P0                        4                           CRITICAL
#   P1                        3                           HIGH
#   P2                        2                           MEDIUM
#   P3                        1                           LOW
#
# Writers:   always set BOTH fields so they stay consistent.
# Readers:   prefer `severity_hint` (SAE form).  `severity` is deprecated
#            and kept only for backwards compatibility with older consumers
#            that pre-date docs/SEVERITY_VOCABULARY.md.
#
# Operational meaning of each tier (informational — drives UI copy only):
#   P0 / CRITICAL: "stop driving immediately"
#   P1 / HIGH:     "service within 48 hours"
#   P2 / MEDIUM:   "service within a week"
#   P3 / LOW:      "monitor"
EVENTS = [
    # ── P0 (critical, stop-driving) ─────────────────────────────────────────
    {
        "event_id": "maintenance.brake_system_fault",
        "category": "maintenance",
        "description": "Brake system fault — stop driving, do not operate vehicle",
        "severity": Decimal("4"),
        "severity_hint": "P0",
        "trigger_signal": "BrakeSystemStatus",
        "condition_type": "simple",
        "threshold_operator": "=",
        "threshold_value": Decimal("1"),
        "json_fields": ["brake_system_fault", "brake_fault_active"],
        "detection": "cloud",
        "edge_candidate": False,
        "dtc_code": "C1234",  # already P0 in VFO yaml (critical + no)
    },
    {
        "event_id": "maintenance.coolant_critical_overheat",
        "category": "maintenance",
        "description": "Engine coolant critically overheated — stop driving, let engine cool",
        "severity": Decimal("4"),
        "severity_hint": "P0",
        "trigger_signal": "CoolantTemp",
        "condition_type": "simple",
        "threshold_operator": ">",
        # °C, the unit of coolant_temp (257) since VSS 6.1 D11 (was 257 °F): the VFO
        # classifier's P0 threshold. Must match seed_event_catalog.py (last seeder wins).
        "threshold_value": Decimal("125"),
        "json_fields": ["coolant_temp"],
        "detection": "cloud",
        "edge_candidate": False,
        "dtc_code": "P0217",  # VFO yaml will be updated: critical + no → P0
    },
    {
        "event_id": "maintenance.transmission_failure",
        "category": "maintenance",
        "description": "Transmission failure with limp mode — stop driving, tow required",
        "severity": Decimal("4"),
        "severity_hint": "P0",
        "trigger_signal": "TransmissionStatus",
        "condition_type": "simple",
        "threshold_operator": "=",
        "threshold_value": Decimal("1"),
        "json_fields": ["transmission_fault_active"],
        "detection": "cloud",
        "edge_candidate": False,
        "dtc_code": "P0700",  # VFO yaml will be updated: high + no → P0
    },
    {
        "event_id": "maintenance.ev_battery_thermal_event",
        "category": "maintenance",
        "description": "EV high-voltage battery thermal event — stop driving immediately, evacuate",
        "severity": Decimal("4"),
        "severity_hint": "P0",
        "trigger_signal": "BatteryTempMax",
        "condition_type": "simple",
        "threshold_operator": ">",
        "threshold_value": Decimal("60"),  # °C — battery thermal runaway threshold
        "json_fields": ["battery_temp_max"],
        "detection": "cloud",
        "edge_candidate": False,
        "dtc_code": "P0A80",  # new entry in VFO yaml: critical + no → P0
    },
    # Flat tire — any one wheel below the flat threshold. The rule is simple
    # per-field (<); EventCatalogEvaluator breaks on the first matching
    # json_field, so one alert even if several wheels are low. The evaluator is
    # stateless per message, so this sees a low reading, not how fast it fell:
    # the texts say "a flat or a major leak", never "rapid".
    #
    # json_fields, one set per ingestion path (the evaluator reads top-level keys and
    # skips any a message lacks, so listing every set is safe):
    #   tire_pressure_fl..rr  simulator/MQTT path and FWE cars (signal catalog ids
    #                         196/199/202/205): FWTelemetryProcessor names each decoded
    #                         signal by its ID's emit_json_field, and the D8 campaign
    #                         collects Vehicle.Chassis.Axle.Row{1,2}.Wheel.{Left,Right}.Tire.Pressure.
    #                         (FWE cars sent tiresFLPressure..RR until VSS 6.1 D10 retired it.)
    #   tire_fl..rr           OEM1 transform (oem1-transform.json cms_field) and the MQTT
    #                         telemetry_generator.py; raw producer names, kept per D-2
    # Before 2026-12-08 this row listed the OEM1 keys only, which no demo car sends.
    #
    # 103.42 kPa (15 PSI; kPa since VSS 6.1 D11) is under half the simulator's 32 PSI
    # (220.63 kPa) starting pressure, which is what
    # the AVX C2206 diagnosis says ("under half its normal pressure").
    # tests/test_flat_tire_rule_offline.py fails if that stops holding, or if a
    # path's wheel keys go missing.
    # (MaintenanceProcessor.analyzeMaintenance's hardcoded tire checks have no
    # caller; this catalog row is the only flat-tire rule that runs.)
    {
        "event_id": "maintenance.flat_tire",
        "category": "maintenance",
        "description": "Tire pressure critically low — pull over safely",
        "severity": Decimal("4"),
        "severity_hint": "P0",
        "trigger_signal": "TirePressure",
        "condition_type": "simple",
        "threshold_operator": "<",
        "threshold_value": Decimal("103.42"),  # kPa: 15 PSI
        "json_fields": [
            "tire_pressure_fl", "tire_pressure_fr", "tire_pressure_rl", "tire_pressure_rr",
            "tire_fl", "tire_fr", "tire_rl", "tire_rr",
        ],
        "detection": "cloud",
        "edge_candidate": False,
        "dtc_code": "C2206",  # TPMS — tire pressure critically low (chassis family)
    },

    # ── P1 (urgent, service within 48h) ─────────────────────────────────────
    {
        "event_id": "maintenance.low_brake_fluid",
        "category": "maintenance",
        "description": "Brake fluid low — limited driving until serviced",
        "severity": Decimal("3"),
        "severity_hint": "P1",
        "trigger_signal": "BrakeFluidLevel",
        "condition_type": "simple",
        "threshold_operator": "<",
        "threshold_value": Decimal("20"),  # percent
        "json_fields": ["brake_fluid_level"],
        "detection": "cloud",
        "edge_candidate": False,
        "dtc_code": "C1241",  # already P1 in VFO yaml (high + limited)
    },
    {
        "event_id": "maintenance.pcm_processor_fault",
        "category": "maintenance",
        "description": "Powertrain control module processor fault — may cause stalling",
        "severity": Decimal("3"),
        "severity_hint": "P1",
        "trigger_signal": "PCMStatus",
        "condition_type": "simple",
        "threshold_operator": "=",
        "threshold_value": Decimal("1"),
        "json_fields": ["pcm_fault_active"],
        "detection": "cloud",
        "edge_candidate": False,
        "dtc_code": "P0606",  # already P1 in VFO yaml (high + limited)
    },
    {
        "event_id": "maintenance.traction_control_fault",
        "category": "maintenance",
        "description": "Traction control / stability system disabled — reduced safety at speed",
        "severity": Decimal("3"),
        "severity_hint": "P1",
        "trigger_signal": "TractionControlStatus",
        "condition_type": "simple",
        "threshold_operator": "=",
        "threshold_value": Decimal("1"),
        "json_fields": ["traction_control_fault"],
        "detection": "cloud",
        "edge_candidate": False,
        "dtc_code": "C1201",  # already P1 in VFO yaml (high + limited)
    },
    {
        "event_id": "maintenance.lost_comm_pcm",
        "category": "maintenance",
        "description": "Lost communication with powertrain control module",
        "severity": Decimal("3"),
        "severity_hint": "P1",
        "trigger_signal": "PCMCommStatus",
        "condition_type": "simple",
        "threshold_operator": "=",
        "threshold_value": Decimal("0"),
        "json_fields": ["pcm_comm_status"],
        "detection": "cloud",
        "edge_candidate": False,
        "dtc_code": "U0100",  # already P1 in VFO yaml (high + limited)
    },
    {
        "event_id": "maintenance.engine_misfire_severe",
        "requires_engine": True,  # combustion-only: skipped for electric cars (Flink EventCatalogEvaluator)
        "category": "maintenance",
        "description": "Severe engine misfire — catalytic converter damage imminent",
        "severity": Decimal("3"),
        "severity_hint": "P1",
        "trigger_signal": "MisfireCount",
        "condition_type": "simple",
        "threshold_operator": ">",
        "threshold_value": Decimal("50"),  # misfires per 1000 revolutions
        "json_fields": ["misfire_count"],
        "detection": "cloud",
        "edge_candidate": False,
        "dtc_code": "P0300",  # currently yes in yaml; will bump to P1 via "yes" → P1 mapping (high)
    },
    {
        "event_id": "maintenance.camshaft_sensor_fault",
        "requires_engine": True,  # combustion-only: skipped for electric cars (Flink EventCatalogEvaluator)
        "category": "maintenance",
        "description": "Camshaft position sensor circuit fault — engine stall risk",
        "severity": Decimal("3"),
        "severity_hint": "P1",
        "trigger_signal": "CamshaftSensorStatus",
        "condition_type": "simple",
        "threshold_operator": "=",
        "threshold_value": Decimal("1"),
        "json_fields": ["camshaft_sensor_fault"],
        "detection": "cloud",
        "edge_candidate": False,
        "dtc_code": "P0340",  # new entry in VFO yaml: high + limited → P1
    },

    # ── P2 (service soon, within a week) ────────────────────────────────────
    {
        "event_id": "maintenance.catalyst_efficiency_low",
        "requires_engine": True,  # combustion-only: skipped for electric cars (Flink EventCatalogEvaluator)
        "category": "maintenance",
        "description": "Catalytic converter efficiency below threshold — emissions issue",
        "severity": Decimal("2"),
        "severity_hint": "P2",
        "trigger_signal": "CatalystEfficiency",
        "condition_type": "simple",
        "threshold_operator": "<",
        "threshold_value": Decimal("85"),  # percent
        "json_fields": ["catalyst_efficiency"],
        "detection": "cloud",
        "edge_candidate": False,
        "dtc_code": "P0420",  # already P2 in VFO yaml (moderate + yes)
    },
    {
        "event_id": "maintenance.wheel_speed_sensor_lf",
        "category": "maintenance",
        "description": "Left-front wheel speed sensor circuit issue — ABS degraded",
        "severity": Decimal("2"),
        "severity_hint": "P2",
        "trigger_signal": "WheelSpeedSensorLF",
        "condition_type": "simple",
        "threshold_operator": "=",
        "threshold_value": Decimal("1"),
        "json_fields": ["wheel_speed_sensor_lf_fault"],
        "detection": "cloud",
        "edge_candidate": False,
        "dtc_code": "C0035",  # already P2 in VFO yaml (moderate + yes)
    },
    {
        "event_id": "maintenance.wheel_speed_sensor_rf",
        "category": "maintenance",
        "description": "Right-front wheel speed sensor circuit issue — ABS degraded",
        "severity": Decimal("2"),
        "severity_hint": "P2",
        "trigger_signal": "WheelSpeedSensorRF",
        "condition_type": "simple",
        "threshold_operator": "=",
        "threshold_value": Decimal("1"),
        "json_fields": ["wheel_speed_sensor_rf_fault"],
        "detection": "cloud",
        "edge_candidate": False,
        "dtc_code": "C0040",  # already P2 in VFO yaml (moderate + yes)
    },
    {
        "event_id": "maintenance.lean_fuel_mixture",
        "requires_engine": True,  # combustion-only: skipped for electric cars (Flink EventCatalogEvaluator)
        "category": "maintenance",
        "description": "Air/fuel mixture too lean on bank 1 — reduced fuel economy",
        "severity": Decimal("2"),
        "severity_hint": "P2",
        "trigger_signal": "FuelMixtureBank1",
        "condition_type": "simple",
        "threshold_operator": "<",
        "threshold_value": Decimal("14"),  # AFR; stoich is ~14.7
        "json_fields": ["fuel_mixture_bank1"],
        "detection": "cloud",
        "edge_candidate": False,
        "dtc_code": "P0171",  # new entry in VFO yaml: moderate + yes → P2
    },
    {
        "event_id": "maintenance.invalid_data_from_ecm",
        "category": "maintenance",
        "description": "Invalid data received from ECM — intermittent comm issue",
        "severity": Decimal("2"),
        "severity_hint": "P2",
        "trigger_signal": "ECMDataValid",
        "condition_type": "simple",
        "threshold_operator": "=",
        "threshold_value": Decimal("0"),
        "json_fields": ["ecm_data_valid"],
        "detection": "cloud",
        "edge_candidate": False,
        "dtc_code": "U0401",  # already P2 in VFO yaml (moderate + yes)
    },

    # ── P3 (monitor only) ───────────────────────────────────────────────────
    {
        "event_id": "maintenance.small_evap_leak",
        "requires_engine": True,  # combustion-only: skipped for electric cars (Flink EventCatalogEvaluator)
        "category": "maintenance",
        "description": "Small evaporative emissions leak detected",
        "severity": Decimal("1"),
        "severity_hint": "P3",
        "trigger_signal": "EvapLeakDetected",
        "condition_type": "simple",
        "threshold_operator": "=",
        "threshold_value": Decimal("1"),
        "json_fields": ["evap_leak_detected"],
        "detection": "cloud",
        "edge_candidate": False,
        "dtc_code": "P0442",  # already P3 in VFO yaml (low + yes)
    },
    {
        "event_id": "maintenance.system_voltage_low_minor",
        "category": "maintenance",
        "description": "System voltage slightly low — alternator degrading",
        "severity": Decimal("1"),
        "severity_hint": "P3",
        "trigger_signal": "BatteryVoltage",
        "condition_type": "simple",
        "threshold_operator": "<",
        "threshold_value": Decimal("12.4"),
        "json_fields": ["batteryVoltage"],
        "detection": "cloud",
        "edge_candidate": False,
        "dtc_code": "P0562",  # new entry in VFO yaml: low + yes → P3
    },
    {
        "event_id": "maintenance.ecu_internal_flag",
        "category": "maintenance",
        "description": "ECU internal diagnostic flag set — monitor only",
        "severity": Decimal("1"),
        "severity_hint": "P3",
        "trigger_signal": "ECUInternalStatus",
        "condition_type": "simple",
        "threshold_operator": "=",
        "threshold_value": Decimal("1"),
        "json_fields": ["ecu_internal_flag"],
        "detection": "cloud",
        "edge_candidate": False,
        "dtc_code": "B1000",  # already P3 in VFO yaml (low + yes)
    },
]


def _group_by_p_level() -> dict[str, list[dict]]:
    by_level: dict[str, list[dict]] = {"P0": [], "P1": [], "P2": [], "P3": []}
    for event in EVENTS:
        by_level[event["severity_hint"]].append(event)
    return by_level


def print_listing() -> None:
    by_level = _group_by_p_level()
    print(f"📋 {len(EVENTS)} VSA demo events defined:\n")
    for level in ["P0", "P1", "P2", "P3"]:
        rows = by_level[level]
        print(f"  {level} ({len(rows)} events):")
        for event in rows:
            print(
                f"    {event['event_id']:48s} "
                f"{event['dtc_code']:6s} "
                f"{event['description'][:60]}"
            )
        print()


def _compute_drifted_keys(entry: dict, live: dict) -> list:
    """Seed-owned keys (entry keys except event_id) whose live value is absent or differs."""
    return [k for k in entry if k != "event_id" and live.get(k) != entry[k]]


class _ReadError(RuntimeError):
    """Wraps a get_item failure so the row-loop can label it 'read failed'."""


def _do_update(table, event_id: str, entry: dict, drifted_keys: list) -> None:
    """SET only the drifted keys; use ExpressionAttributeNames for all keys to avoid
    reserved-word collisions (description, category, severity, condition, etc.)."""
    names = {f"#k{i}": k for i, k in enumerate(drifted_keys)}
    values = {f":v{i}": entry[k] for i, k in enumerate(drifted_keys)}
    update_expr = "SET " + ", ".join(f"#k{i} = :v{i}" for i in range(len(drifted_keys)))
    table.update_item(
        Key={"event_id": event_id},
        UpdateExpression=update_expr,
        ConditionExpression="attribute_exists(event_id)",
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values,
    )


def _seed_row(table, entry: dict, dry_run: bool) -> tuple:
    """Process one catalog row.

    Returns (action, drifted_keys, live_only_keys, live_before) where action is one of
    "create", "update", "unchanged" and live_before is the row read before any write
    (None when the row was missing). A get_item failure raises _ReadError; a write
    failure raises ClientError or BotoCoreError.
    """
    event_id = entry["event_id"]
    try:
        resp = table.get_item(Key={"event_id": event_id}, ConsistentRead=True)
    except (ClientError, BotoCoreError) as exc:
        raise _ReadError(exc) from exc
    live = resp.get("Item")

    if live is None:
        if not dry_run:
            try:
                table.put_item(Item=entry, ConditionExpression=Attr("event_id").not_exists())
                return "create", [], [], None
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                    raise
                # Row appeared between our read and write; re-read and fall through.
                try:
                    resp2 = table.get_item(Key={"event_id": event_id}, ConsistentRead=True)
                except (ClientError, BotoCoreError) as exc2:
                    raise _ReadError(exc2) from exc2
                live = resp2.get("Item")
                if live is None:
                    raise RuntimeError(f"{event_id}: create refused (row exists) but re-read found none")
        else:
            return "create", [], [], None

    # live row exists
    drifted = _compute_drifted_keys(entry, live)
    live_only = [k for k in live if k != "event_id" and k not in entry]

    if not drifted:
        return "unchanged", [], live_only, live

    if not dry_run:
        _do_update(table, event_id, entry, drifted)

    return "update", drifted, live_only, live


def seed(stage: str, region: str, profile=None, event_ids=None,
         dry_run: bool = True, _table=None) -> int:
    """Seed VSA demo events into the event catalog.

    ``_table`` is for testing only — pass a pre-created DynamoDB Table object
    (e.g. from moto) to bypass session/resource creation.
    """
    table_name = f"cms-{stage}-event-catalog"
    events = EVENTS if not event_ids else [e for e in EVENTS if e["event_id"] in event_ids]

    if _table is None:
        session = boto3.Session(profile_name=profile, region_name=region)
        ddb = session.resource("dynamodb")
        table = ddb.Table(table_name)
    else:
        table = _table

    print(f"→ Table:   {table_name}")
    print(f"→ Region:  {region}")
    print(f"→ Profile: {profile or '(default)'}")
    print(f"→ Mode:    {'dry-run' if dry_run else 'apply'}")
    print(f"→ Events:  {len(events)}")
    print()

    # --apply puts VSS-unit thresholds (flat_tire 103.42 kPa): refuse while any converted rule is still in old units,
    # before any write (security review g3d4a cycle 2 W2). The aligner's --apply converts flat_tire at D7 step 4.
    if not dry_run:
        old = align_event_catalog_signals.old_unit_rules_on_table(table)
        if old:
            print(align_event_catalog_signals.refuse_old_units_message("seed_vsa_demo_events --apply", table_name,
                                                                       old), file=sys.stderr)
            return 1

    written_entries = []  # (entry, live_before or None)
    errors = []

    for entry in events:
        event_id = entry["event_id"]
        try:
            action, drifted, live_only, live_before = _seed_row(table, entry, dry_run)
        except _ReadError as exc:
            errors.append(f"{event_id}: read failed: {exc}")
            print(f"  FAILED {event_id}: read failed: {exc}", file=sys.stderr)
            continue
        except (ClientError, BotoCoreError, RuntimeError) as exc:
            errors.append(f"{event_id}: write failed: {exc}")
            print(f"  FAILED {event_id}: {exc}", file=sys.stderr)
            continue
        live_note = f"  (keeping live-only: {', '.join(sorted(live_only))})" if live_only else ""

        if action == "create":
            written_entries.append((entry, None))
            print(f"  create {event_id}")
        elif action == "update":
            written_entries.append((entry, live_before))
            print(f"  update {event_id}  keys={drifted}{live_note}")
            if dry_run:
                for k in drifted:
                    _old = repr((live_before or {}).get(k))[:80]
                    _new = repr(entry[k])[:80]
                    print(f"    {k}: {_old} -> {_new}")
        else:
            print(f"  unchanged {event_id}{live_note}")

    if dry_run:
        print(f"\nDRY RUN: {len(written_entries)} to write, "
              f"{len(events) - len(written_entries) - len(errors)} unchanged — no writes performed")
        return 3 if errors else 0

    # Read back every written row: seed-owned fields equal the entry, and every field the
    # entry doesn't carry (applicableModels, estimatedCost, ...) equals its value before the
    # write.
    for entry, live_before in written_entries:
        event_id = entry["event_id"]
        try:
            resp = table.get_item(Key={"event_id": event_id}, ConsistentRead=True)
        except (ClientError, BotoCoreError) as exc:
            errors.append(f"{event_id}: read-back failed: {exc}")
            continue
        after = resp.get("Item")
        if after is None:
            errors.append(f"{event_id}: row missing after write")
            continue
        for key, expected in entry.items():
            if after.get(key) != expected:
                errors.append(f"{event_id}.{key}: expected {expected!r} got {after.get(key)!r}")
        for key, before in (live_before or {}).items():
            if key not in entry and after.get(key) != before:
                errors.append(f"{event_id}.{key}: live-only field changed: {before!r} -> {after.get(key)!r}")

    if errors:
        for e in errors:
            print(f"FAILED: {e}", file=sys.stderr)
        return 3

    print(f"\n✅ Wrote {len(written_entries)}, unchanged {len(events) - len(written_entries)} in {table_name}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1].strip())
    parser.add_argument("--list", action="store_true",
                        help="Print event inventory grouped by P-level (no AWS needed)")
    parser.add_argument("--stage", help="Deployment stage, e.g. staging (required unless --list)")
    parser.add_argument("--region", help="AWS region, e.g. us-west-2 (required unless --list)")
    parser.add_argument("--profile", default=os.environ.get("AWS_PROFILE"),
                        help="AWS profile (default: AWS_PROFILE env var or none)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", dest="explicit_dry_run",
                      help="Print what would be done without writing (this is the default)")
    mode.add_argument("--apply", action="store_true",
                      help="Write to DynamoDB (default is dry run)")
    parser.add_argument("--event-id", dest="event_ids", action="append", metavar="ID",
                        help="Limit run to these event IDs (repeatable)")
    args = parser.parse_args(argv)

    if args.list:
        print_listing()
        return 0

    # Validate required flags BEFORE creating any boto3 session/resource/client.
    missing = []
    if not args.stage:
        missing.append("--stage")
    if not args.region:
        missing.append("--region")
    if missing:
        both = "--stage and --region are required"
        print(f"error: {both} (missing: {' '.join(missing)})", file=sys.stderr)
        return 2

    if args.event_ids:
        known = {e["event_id"] for e in EVENTS}
        unknown = [eid for eid in args.event_ids if eid not in known]
        if unknown:
            print(f"error: unknown --event-id value(s): {unknown!r}", file=sys.stderr)
            return 2

    # Dry run is the default; --apply enables writes.
    dry_run = not args.apply
    if not args.apply:
        readonly_guard.install_process_guard()

    return seed(
        stage=args.stage,
        region=args.region,
        profile=args.profile,
        event_ids=args.event_ids,
        dry_run=dry_run,
    )


if __name__ == "__main__":
    sys.exit(main())
