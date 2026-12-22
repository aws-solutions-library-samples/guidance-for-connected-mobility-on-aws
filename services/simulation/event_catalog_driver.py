"""
Event Catalog Driver — reads event definitions from DynamoDB and manipulates
telemetry signals to trigger specific events during simulation.

The event catalog is the source of truth. The simulator doesn't need hardcoded
flags for each event type — it reads the catalog and knows how to produce
the conditions that trigger each event.
"""

import boto3
import re
import random
from typing import Dict, List, Optional


def _crossing_target(op: str, threshold: float) -> Optional[float]:
    """A value on the firing side of ``<value> <op> <threshold>``, or None for an
    operator the driver cannot satisfy. See compute_degradation_targets."""
    if op in ("<", "<="):
        return threshold - 0.3 * abs(threshold)
    if op in (">", ">="):
        return threshold + 0.15 * abs(threshold)
    if op in ("=", "=="):
        return threshold
    return None


# Wheel-position patterns.  Used by _fl_only_fields to decide whether a
# multi-wheel simple/threshold rule should target all four corners or only FL.
_WHEEL_SUFFIX = re.compile(r"_(fl|fr|rl|rr)$", re.IGNORECASE)
_WHEEL_INFIX  = re.compile(r"(FL|FR|RL|RR)(?=[A-Z])")


def _wheel_pos(field: str) -> Optional[str]:
    """Return 'fl'|'fr'|'rl'|'rr' if ``field`` names a specific wheel, else None.

    Recognised forms
    ----------------
    * suffix ``_fl`` / ``_fr`` / ``_rl`` / ``_rr``  (case-insensitive):
      ``tire_pressure_fl``, ``tire_fl``
    * infix ``FL`` / ``FR`` / ``RL`` / ``RR`` immediately before an uppercase
      letter (camelCase keys such as ``<prefix>FLPressure``; no rule watches one since
      VSS 6.1 D10 retired FWE's camelCase tire keys)
    """
    m = _WHEEL_SUFFIX.search(field)
    if m:
        return m.group(1).lower()
    m = _WHEEL_INFIX.search(field)
    if m:
        return m.group(1).lower()
    return None


def _fl_only_fields(fields: List[str]) -> List[str]:
    """Filter a field list for multi-wheel simple/threshold rules.

    If the list collectively names more than one distinct wheel position,
    return only the front-left fields (position ``'fl'``) plus any fields
    with no wheel position.  Rules naming a single wheel or no wheel at all
    are returned unchanged.
    """
    positions = {_wheel_pos(f) for f in fields}
    detected = positions - {None}
    if len(detected) <= 1:
        return fields
    return [f for f in fields if _wheel_pos(f) in ("fl", None)]


class EventCatalogDriver:
    """Loads event catalog from DynamoDB and drives telemetry signals to trigger events."""

    def __init__(self, region: str, stage: str = "prod", profile: str = None):
        if profile:
            session = boto3.Session(profile_name=profile, region_name=region)
        else:
            session = boto3.Session(region_name=region)
        self.ddb = session.resource("dynamodb", region_name=region)
        self.table_name = f"cms-{stage}-event-catalog"
        self.events: Dict[str, dict] = {}
        self.active_events: List[str] = []
        self._load_catalog()

    def _load_catalog(self):
        """Load all events from the catalog table."""
        try:
            table = self.ddb.Table(self.table_name)
            resp = table.scan()
            items = resp.get("Items", [])
            while "LastEvaluatedKey" in resp:
                resp = table.scan(ExclusiveStartKey=resp["LastEvaluatedKey"])
                items.extend(resp.get("Items", []))
            for item in items:
                eid = item.get("event_id", "")
                self.events[eid] = {
                    "event_id": eid,
                    "category": item.get("category", ""),
                    "description": item.get("description", ""),
                    "trigger_signal": item.get("trigger_signal", ""),
                    "json_fields": [f if isinstance(f, str) else f for f in item.get("json_fields", [])],
                    "threshold_operator": item.get("threshold_operator", "<"),
                    "threshold_value": float(item.get("threshold_value", 0)),
                    "condition_type": item.get("condition_type", "simple"),
                    "composite_condition": item.get("composite_condition"),
                    "severity": int(item.get("severity", 1)),
                    "duration_ms": int(item.get("duration_ms", 0)),
                }
            print(f"📋 Loaded {len(self.events)} events from {self.table_name}")
        except Exception as e:
            print(f"⚠️  Failed to load event catalog: {e}")

    def set_active_events(self, event_ids: List[str]):
        """Set which events should be actively triggered during simulation."""
        valid = [eid for eid in event_ids if eid in self.events]
        unknown = [eid for eid in event_ids if eid not in self.events]
        if unknown:
            print(f"⚠️  Unknown event IDs (not in catalog): {unknown}")
        self.active_events = valid
        for eid in valid:
            evt = self.events[eid]
            print(f"  🎯 {eid}: {evt['description']} "
                  f"(signal={evt['json_fields']}, {evt['threshold_operator']}{evt['threshold_value']})")

    def list_events(self, category: Optional[str] = None) -> List[dict]:
        """List available events, optionally filtered by category."""
        events = list(self.events.values())
        if category:
            events = [e for e in events if e["category"] == category]
        return sorted(events, key=lambda e: e["event_id"])

    def apply_to_telemetry(self, telemetry: dict, tick: int = 0) -> dict:
        """DEPRECATED — use compute_degradation_targets() instead.
        Kept for backward compatibility."""
        return telemetry

    def compute_degradation_targets(self) -> dict:
        """Compute degradation targets for all active events.
        
        Returns: {field_name: target_value}
        
        For each active event, computes a target value that will cross the threshold:
          - operator '<': 30% of the threshold's magnitude below it
          - operator '>': 15% of the threshold's magnitude above it
          - operator '=': target = exact value
        Offsets use the magnitude so negative thresholds cross too: harsh braking is
        ``deceleration < -3.9`` (m/s², negative), and ``-3.9 * 0.7`` = -2.73 never would.
        For positive thresholds this equals the old ``* 0.7`` / ``* 1.15``.
        """
        targets = {}
        for eid in self.active_events:
            evt = self.events[eid]
            # Rows with no condition_type load as "simple"; live safety rows also carry
            # "threshold" (the seed's name for a simple comparison). Both are one field
            # against one threshold.
            if evt["condition_type"] in ("simple", "threshold"):
                op = evt["threshold_operator"]
                threshold = evt["threshold_value"]
                for field in _fl_only_fields(evt["json_fields"]):
                    target = _crossing_target(op, threshold)
                    if target is not None:
                        targets[field] = target
            elif evt["condition_type"] == "composite":
                comp = evt.get("composite_condition", {})
                for cond in comp.get("conditions", []):
                    op = cond.get("operator", "=")
                    value = float(cond.get("value", 0))
                    fields = cond.get("json_fields", [cond.get("signal", "")])
                    for field in fields:
                        if isinstance(field, str) and field:
                            target = _crossing_target(op, value)
                            if target is not None:
                                targets[field] = target
        return targets

    def instant_fields(self) -> set:
        """Fields of the active events that take their target at once, not over the
        simulator's 15-tick ramp: every safety event (a hard brake is instant) and every
        equality condition (a flag ramped 0.1, 0.2, ... equals 1 only at the end)."""
        fields: set = set()
        for eid in self.active_events:
            evt = self.events[eid]
            safety = evt["category"] == "safety"
            if evt["condition_type"] in ("simple", "threshold"):
                if safety or evt["threshold_operator"] in ("=", "=="):
                    fields.update(f for f in evt["json_fields"] if isinstance(f, str))
            elif evt["condition_type"] == "composite":
                for cond in (evt.get("composite_condition") or {}).get("conditions", []):
                    if safety or cond.get("operator", "=") in ("=", "=="):
                        fields.update(f for f in cond.get("json_fields", [cond.get("signal", "")])
                                      if isinstance(f, str) and f)
        return fields

    def _apply_simple(self, telemetry: dict, evt: dict, tick: int) -> dict:
        """Force a simple threshold event by manipulating the signal."""
        fields = evt["json_fields"]
        op = evt["threshold_operator"]
        threshold = evt["threshold_value"]

        for field in fields:
            if field not in telemetry:
                continue
            current = float(telemetry[field])
            target = self._compute_target(current, op, threshold, tick)
            telemetry[field] = round(target, 1)
        return telemetry

    def _apply_composite(self, telemetry: dict, evt: dict, tick: int) -> dict:
        """Force a composite (AND/OR) event by satisfying all conditions."""
        comp = evt.get("composite_condition", {})
        conditions = comp.get("conditions", [])
        for cond in conditions:
            signal = cond.get("signal", "")
            value = float(cond.get("value", 0))
            op = cond.get("operator", "=")
            fields = cond.get("json_fields", [signal])
            for field in fields:
                if isinstance(field, str) and field in telemetry:
                    telemetry[field] = self._compute_target(
                        float(telemetry[field]), op, value, tick
                    )
        return telemetry

    def _compute_target(self, current: float, op: str, threshold: float, tick: int) -> float:
        """Compute a target value that crosses the threshold progressively.
        
        Progressive: values degrade over ticks rather than jumping instantly,
        making the telemetry stream look realistic.
        """
        # How aggressively to approach the threshold (more ticks = closer)
        progress = min(1.0, tick / max(1, 20))  # Full effect after ~20 ticks
        noise = random.uniform(-0.5, 0.5)

        if op == "<":
            # Need value to go below threshold
            target = threshold - (threshold * 0.3 * progress) + noise
            return min(current, target) if progress > 0.3 else current - (current * 0.05 * progress)
        elif op == ">":
            # Need value to go above threshold
            target = threshold + (threshold * 0.3 * progress) + noise
            return max(current, target) if progress > 0.3 else current + (current * 0.05 * progress)
        elif op == "=":
            # Need value to equal threshold
            if progress > 0.5:
                return threshold
            return current
        elif op == ">=":
            target = threshold + abs(noise)
            return max(current, target) if progress > 0.3 else current
        elif op == "<=":
            target = threshold - abs(noise)
            return min(current, target) if progress > 0.3 else current
        return current


    def get_safe_ranges(self) -> dict:
        """Build a map of json_field → (safe_min, safe_max) using signal catalog ranges
        and event catalog thresholds. The safe range is the zone that won't trigger any event.
        
        Returns: {field_name: (safe_min, safe_max, unit)}
        """
        # Load signal catalog for min/max ranges
        sig_ranges = {}
        try:
            sig_table_name = self.table_name.replace("event-catalog", "signal-catalog")
            table = self.ddb.Table(sig_table_name)
            resp = table.scan()
            items = resp.get("Items", [])
            while "LastEvaluatedKey" in resp:
                resp = table.scan(ExclusiveStartKey=resp["LastEvaluatedKey"])
                items.extend(resp.get("Items", []))
            for item in items:
                jf = item.get("json_field", "")
                if jf:
                    sig_ranges[jf] = {
                        "min": float(item.get("min_value", 0)),
                        "max": float(item.get("max_value", 100)),
                        "unit": item.get("unit", ""),
                    }
        except Exception as e:
            print(f"⚠️  Failed to load signal catalog: {e}")

        # Build threshold boundaries from event catalog
        # For each field, find the closest threshold and stay away from it
        safe = {}

        for field, sig in sig_ranges.items():
            sig_min = sig["min"]
            sig_max = sig["max"]
            safe_min = sig_min
            safe_max = sig_max

            # Find all thresholds for this field and stay on the safe side
            for eid, evt in self.events.items():
                if field not in evt.get("json_fields", []):
                    continue
                op = evt["threshold_operator"]
                threshold = evt["threshold_value"]
                # Use 10% of threshold value as margin (minimum 1.0)
                margin = max(1.0, abs(threshold) * 0.10)

                if op in ("<", "<="):
                    # Alert fires when value < threshold → safe is above
                    safe_min = max(safe_min, threshold + margin)
                elif op in (">", ">="):
                    # Alert fires when value > threshold → safe is below
                    safe_max = min(safe_max, threshold - margin)

            # Ensure valid range
            if safe_min >= safe_max:
                mid = (sig_min + sig_max) / 2
                safe_min = mid * 0.9
                safe_max = mid * 1.1

            safe[field] = (round(safe_min, 2), round(safe_max, 2), sig.get("unit", ""))

        return safe
