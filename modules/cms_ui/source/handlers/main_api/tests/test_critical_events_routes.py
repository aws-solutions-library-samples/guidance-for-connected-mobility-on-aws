# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for critical_events_routes.py and their dispatch in index.py.

Covers (spec 2026-12-08-critical-events-engine, T4.5):
  - GET /api/v1/vehicles/{id}/critical-events
      - _deny_vehicle_out_of_scope called first (S7)
      - open episodes returned before recent episodes
      - evidence and coverage included
      - fleetless car refused for scoped callers
  - GET /api/v1/critical-events/coverage
      - allowed_vehicle_ids=None (unscoped) vs set
      - empty set → empty result, no table read (S7)
      - never a truthiness test (set() is not None)
      - SIGNAL_MISSING derived from lastSeenAtCarMs > 24 h
  - GET /api/v1/critical-event-rules
      - platform-admin and viewer → 200
      - fleet-operator, fleet-guest, driver → 403
      - signal_name and vss_path resolved from catalog at read time
      - template_name from alert_code
  - per_wheel car and car_wide car with observed reason

Mutation tests (each mutant is a logical assertion in this file):
  M1 empty-set-treated-as-all (truthiness): set() is falsy; the test asserts no
     table read on set() — if the coverage function uses `if not allowed_vehicle_ids`
     instead of `if allowed_vehicle_ids is not None`, it would scan and this fails.
  M2 rules-route-open-to-fleet-guest: the 403 assertion for fleet-guest IS the guard.
  M3 IAM resource table/*: caught by test_ui_stack_critical_events_grant.py.
  M4 IAM action dynamodb:*: caught by test_ui_stack_critical_events_grant.py.
  M5 per-vehicle route without _deny_vehicle_out_of_scope: the fleetless-car 403
     assertion below is the guard.

Run (from modules/cms_ui/source/handlers/main_api/):
    pytest tests/test_critical_events_routes.py -v
"""
from __future__ import annotations

import json
import os
import sys
import time
import unittest
from decimal import Decimal
from unittest.mock import MagicMock, patch

SCRIPT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SCRIPT_DIR)

os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("REDIS_ENDPOINT", "")
os.environ.setdefault("CRITICAL_EVENTS_TABLE_NAME", "test-critical-events")
os.environ.setdefault("CRITICAL_EVENT_RULES_TABLE_NAME", "test-critical-event-rules")

# ---------------------------------------------------------------------------
# Stub heavy imports BEFORE importing critical_events_routes or index.
# boto3.dynamodb and boto3.dynamodb.conditions must be registered in sys.modules
# so that the lazy "from boto3.dynamodb.conditions import Key/Attr" inside the
# route functions resolves without hitting the real boto3.
# Pattern from test_last_known_state.py.
# ---------------------------------------------------------------------------

class _Key:
    """Minimal stand-in for boto3.dynamodb.conditions.Key.

    Records the attribute name each condition was built on (``_eq_name``, ``_prefix_name``), through ``&`` as
    well, so a fake can check the key names a real table would reject.
    """
    def __init__(self, name):
        self._name = name
        self._prefix = None
        self._eq_val = None
        self._eq_name = None
        self._prefix_name = None
    def eq(self, val):
        self._eq_val = val
        self._eq_name = self._name
        return self
    def begins_with(self, prefix):
        self._prefix = prefix
        self._prefix_name = self._name
        return self
    def __and__(self, other):
        result = _Key(self._name)
        result._prefix = getattr(other, "_prefix", None) or self._prefix
        result._prefix_name = getattr(other, "_prefix_name", None) or self._prefix_name
        result._eq_val = self._eq_val if self._eq_name else getattr(other, "_eq_val", None)
        result._eq_name = self._eq_name or getattr(other, "_eq_name", None)
        return result

class _Attr:
    """Minimal stand-in for boto3.dynamodb.conditions.Attr."""
    def __init__(self, name):
        self._name = name
    def begins_with(self, _prefix):
        return self

_conditions_stub = MagicMock()
_conditions_stub.Key = _Key
_conditions_stub.Attr = _Attr

_dynamodb_stub = MagicMock()
_dynamodb_stub.conditions = _conditions_stub

_boto3_stub = MagicMock()
_boto3_stub.resource = MagicMock(return_value=MagicMock())
_boto3_stub.client = MagicMock(return_value=MagicMock())
_boto3_stub.dynamodb = _dynamodb_stub

# Register as real modules before any import of critical_events_routes or index
sys.modules["boto3"] = _boto3_stub
sys.modules["boto3.dynamodb"] = _dynamodb_stub
sys.modules["boto3.dynamodb.conditions"] = _conditions_stub

_cache_stub = MagicMock()
_cache_stub.create_cached_dynamodb_client = MagicMock(return_value=MagicMock())
sys.modules.setdefault("cache_client", _cache_stub)
sys.modules.setdefault("event_catalog_helper", MagicMock())

import critical_events_routes as cer  # noqa: E402
import index  # noqa: E402

# ── Fixtures ──────────────────────────────────────────────────────────────────

_NOW_MS = 1_700_000_000_000  # fixed "now" for deterministic tests
_RECENT_MS = _NOW_MS - (10 * 60 * 1000)         # 10 min ago (within 30 days)
_OLD_MS = _NOW_MS - (40 * 24 * 60 * 60 * 1000)  # 40 days ago (outside 30 days)

_OPEN_EPISODE = {
    "vehicleId": "VEH-001",
    "episodeKey": "EP#critical_event.tire_fast_leak#1699999000000",
    "status": "OPEN",
    "detectedAt": Decimal(str(_RECENT_MS)),
    "openedAtCarMs": Decimal("1699999000000"),
    "evidence": [],
    "windows": [],
    "confidence": "rule",
    "engineVersion": "critical-event-engine/1",
    "ruleVersion": Decimal("1"),
    "notified": True,
    "form": "default",
}

_CLEARED_EPISODE = {
    "vehicleId": "VEH-001",
    "episodeKey": "EP#critical_event.engine_overheat_fast#1699998000000",
    "status": "CLEARED",
    "detectedAt": Decimal(str(_RECENT_MS - 60_000)),
    "openedAtCarMs": Decimal("1699998000000"),
    "evidence": [],
    "windows": [],
    "confidence": "rule",
    "engineVersion": "critical-event-engine/1",
    "ruleVersion": Decimal("1"),
    "notified": True,
    "form": "default",
}

_OLD_EPISODE = {
    "vehicleId": "VEH-001",
    "episodeKey": "EP#critical_event.tire_fast_leak#1690000000000",
    "status": "CLEARED",
    "detectedAt": Decimal(str(_OLD_MS)),
    "openedAtCarMs": Decimal("1690000000000"),
    "evidence": [],
    "windows": [],
    "confidence": "rule",
    "engineVersion": "critical-event-engine/1",
    "ruleVersion": Decimal("1"),
    "notified": True,
    "form": "default",
}

_OPEN_MARKER = {
    "vehicleId": "VEH-001",
    "episodeKey": "OPEN#critical_event.tire_fast_leak",
    "openEpisodeKey": "EP#critical_event.tire_fast_leak#1699999000000",
    "status": "OPEN",
}

_COVERAGE_PER_WHEEL = {
    "vehicleId": "VEH-001",
    "episodeKey": "COV#critical_event.tire_overheat",
    "eventId": "critical_event.tire_overheat",
    "ruleVersion": Decimal("1"),
    "formInUse": "per_wheel",
    "writtenAtMs": Decimal(str(_NOW_MS)),
    "forms": {
        "per_wheel": {
            "state": "RUNNABLE",
            "reason": None,
            "lastSeenAtCarMs": {"196": Decimal(str(_NOW_MS - 5000))},
            "medianIntervalMs": {"196": Decimal("15000")},
        }
    },
}

_COVERAGE_CAR_WIDE = {
    "vehicleId": "VEH-002",
    "episodeKey": "COV#critical_event.tire_overheat",
    "eventId": "critical_event.tire_overheat",
    "ruleVersion": Decimal("1"),
    "formInUse": "car_wide",
    "writtenAtMs": Decimal(str(_NOW_MS)),
    "forms": {
        "per_wheel": {
            "state": "NOT_RECEIVED",
            "reason": "per-wheel tire temperatures not received",
            "lastSeenAtCarMs": {"196": Decimal(str(_NOW_MS - 5000))},
            "medianIntervalMs": {"196": Decimal("15000")},
        },
        "car_wide": {
            "state": "RUNNABLE",
            "reason": None,
            "lastSeenAtCarMs": {"211": Decimal(str(_NOW_MS - 5000))},
            "medianIntervalMs": {"211": Decimal("15000")},
        },
    },
}

_STALE_COVERAGE = {
    "vehicleId": "VEH-003",
    "episodeKey": "COV#critical_event.tire_overheat",
    "eventId": "critical_event.tire_overheat",
    "ruleVersion": Decimal("1"),
    "formInUse": "per_wheel",
    "writtenAtMs": Decimal(str(_NOW_MS)),
    "forms": {
        "per_wheel": {
            "state": "RUNNABLE",
            "reason": None,
            # Last seen > 24 h ago — API must derive SIGNAL_MISSING
            "lastSeenAtCarMs": {"196": Decimal(str(_NOW_MS - 25 * 3600 * 1000))},
            "medianIntervalMs": {"196": Decimal("15000")},
        }
    },
}

# Stage 2 D5: the shape DynamoEpisodeStore.coverageItem writes for CoverageTracker.notApplicable —
# no formInUse; each form carries only state + reason (empty lastSeenAtCarMs/medianIntervalMs omitted).
_COVERAGE_NOT_APPLICABLE = {
    "vehicleId": "VEH-001",
    "episodeKey": "COV#critical_event.engine_overheat_fast",
    "ruleVersion": Decimal("1"),
    "writtenAtMs": Decimal(str(_NOW_MS)),
    "forms": {
        "default": {
            "state": "NOT_APPLICABLE",
            "reason": "powertrain EV",
        }
    },
}

# Stage 2 D4: the shape DynamoEpisodeStore.episodeItem writes for an episode with an alert group.
_OPEN_EPISODE_GROUPED = {
    "vehicleId": "VEH-001",
    "episodeKey": "EP#critical_event.tire_fast_leak#1699999500000",
    "alertCode": "EVT_TIRE_FAST_LEAK",
    "ruleVersion": Decimal("2"),
    "engineVersion": "critical-event-engine/2",
    "form": "per_wheel",
    "matchedLabel": "FL",
    "notified": True,
    "notifiedAt": Decimal(str(_RECENT_MS)),
    "openedAtCarMs": Decimal("1699999500000"),
    "detectedAt": Decimal(str(_RECENT_MS)),
    "expiresAtMs": Decimal(str(_NOW_MS + 3600 * 1000)),
    "completingArrivalMs": Decimal(str(_RECENT_MS)),
    "evidence": [],
    "windows": [],
    "confidence": "rule",
    "inputsHash": "abc123",
    "evidenceTruncated": False,
    "evidenceCount": Decimal("0"),
    "status": "OPEN",
    "alertGroup": "tire:FL",
}

_SIGNAL_CATALOG = {
    "196": {"name": "TirePressureFrontLeft", "vssPath": "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure", "unit": "PSI", "dataType": "float"},
    "257": {"name": "CoolantTemp", "vssPath": "Vehicle.Powertrain.CombustionEngine.EngineCoolant.Temperature", "unit": "°F", "dataType": "float"},
}


def _make_table(items: list) -> MagicMock:
    """Return a MagicMock DynamoDB Table whose query/scan returns all items in one page."""
    tbl = MagicMock()
    tbl.query.return_value = {"Items": items}
    tbl.scan.return_value = {"Items": items}
    return tbl


# ── get_vehicle_critical_events ───────────────────────────────────────────────

class TestGetVehicleCriticalEvents(unittest.TestCase):
    def test_open_episodes_come_before_recent(self):
        items = [_CLEARED_EPISODE, _OPEN_EPISODE, _OPEN_MARKER, _COVERAGE_PER_WHEEL]
        tbl = _make_table(items)
        result = cer.get_vehicle_critical_events("VEH-001", tbl, now_ms=_NOW_MS)
        self.assertEqual(len(result["openEpisodes"]), 1)
        self.assertEqual(result["openEpisodes"][0]["status"], "OPEN")
        self.assertEqual(len(result["recentEpisodes"]), 1)
        self.assertEqual(result["recentEpisodes"][0]["status"], "CLEARED")

    def test_old_episode_excluded_from_recent(self):
        items = [_OLD_EPISODE]
        tbl = _make_table(items)
        result = cer.get_vehicle_critical_events("VEH-001", tbl, now_ms=_NOW_MS)
        self.assertEqual(result["openEpisodes"], [])
        self.assertEqual(result["recentEpisodes"], [])

    def test_coverage_items_included(self):
        items = [_OPEN_EPISODE, _COVERAGE_PER_WHEEL]
        tbl = _make_table(items)
        result = cer.get_vehicle_critical_events("VEH-001", tbl, now_ms=_NOW_MS)
        self.assertEqual(len(result["coverage"]), 1)
        cov = result["coverage"][0]
        self.assertEqual(cov["formInUse"], "per_wheel")

    def test_open_markers_not_in_response(self):
        """OPEN# markers must not appear in any output list."""
        items = [_OPEN_MARKER]
        tbl = _make_table(items)
        result = cer.get_vehicle_critical_events("VEH-001", tbl, now_ms=_NOW_MS)
        all_items = result["openEpisodes"] + result["recentEpisodes"] + result["coverage"]
        for item in all_items:
            self.assertFalse(
                item.get("episodeKey", "").startswith("OPEN#"),
                f"OPEN# marker must not appear in response: {item}",
            )

    def test_decimal_converted(self):
        """Decimal fields must be int or float in the response."""
        items = [_OPEN_EPISODE]
        tbl = _make_table(items)
        result = cer.get_vehicle_critical_events("VEH-001", tbl, now_ms=_NOW_MS)
        ep = result["openEpisodes"][0]
        self.assertIsInstance(ep["ruleVersion"], int)
        self.assertIsInstance(ep["detectedAt"], (int, float))


# ── get_critical_events_coverage ─────────────────────────────────────────────

class TestGetCriticalEventsCoverage(unittest.TestCase):
    def test_none_allowed_ids_scans_all(self):
        """allowed_vehicle_ids=None → scan (unscoped)."""
        tbl = _make_table([_COVERAGE_PER_WHEEL, _COVERAGE_CAR_WIDE])
        result = cer.get_critical_events_coverage(None, tbl, now_ms=_NOW_MS)
        self.assertEqual(result["count"], 2)
        self.assertTrue(tbl.scan.called)

    def test_empty_set_returns_immediately_no_table_read(self):
        """M1 mutation guard: set() must NOT be treated as unscoped (truthiness).

        A truthiness check `if not allowed_vehicle_ids` would treat set() the
        same as None — returning all items. The correct check is `is not None`.
        This test asserts the empty-set path skips the table entirely.
        """
        tbl = _make_table([_COVERAGE_PER_WHEEL])
        result = cer.get_critical_events_coverage(set(), tbl, now_ms=_NOW_MS)
        self.assertEqual(result["coverage"], [])
        self.assertEqual(result["count"], 0)
        tbl.scan.assert_not_called()
        tbl.query.assert_not_called()

    def test_nonempty_set_keeps_only_callers_cars(self):
        """Scoped caller: one Scan (no per-car Query loop), other cars' items dropped."""
        tbl = _make_table([_COVERAGE_PER_WHEEL, _COVERAGE_CAR_WIDE])
        result = cer.get_critical_events_coverage({"VEH-001"}, tbl, now_ms=_NOW_MS)
        self.assertEqual([c["vehicleId"] for c in result["coverage"]], ["VEH-001"])
        self.assertEqual(result["count"], 1)
        self.assertEqual(tbl.scan.call_count, 1)
        tbl.query.assert_not_called()

    def test_scan_follows_last_evaluated_key(self):
        """Every page is read: a car on page 2 is returned."""
        tbl = MagicMock()
        tbl.scan.side_effect = [
            {"Items": [_COVERAGE_PER_WHEEL], "LastEvaluatedKey": {"vehicleId": "VEH-001", "episodeKey": "COV#x"}},
            {"Items": [_COVERAGE_CAR_WIDE]},
        ]
        result = cer.get_critical_events_coverage(None, tbl, now_ms=_NOW_MS)
        self.assertEqual(sorted(c["vehicleId"] for c in result["coverage"]), ["VEH-001", "VEH-002"])
        self.assertFalse(result["truncated"])
        self.assertEqual(
            tbl.scan.call_args_list[1].kwargs["ExclusiveStartKey"],
            {"vehicleId": "VEH-001", "episodeKey": "COV#x"},
        )

    def test_scan_stops_at_10_pages_and_says_truncated(self):
        """Ten pages at most (literal), then truncated: true."""
        tbl = MagicMock()
        tbl.scan.return_value = {"Items": [], "LastEvaluatedKey": {"vehicleId": "V", "episodeKey": "COV#x"}}
        result = cer.get_critical_events_coverage(None, tbl, now_ms=_NOW_MS)
        self.assertEqual(tbl.scan.call_count, 10)
        self.assertTrue(result["truncated"])

    def test_signal_missing_derived_for_stale_signal(self):
        """Coverage form with lastSeenAtCarMs > 24 h ago → state = SIGNAL_MISSING."""
        tbl = _make_table([_STALE_COVERAGE])
        result = cer.get_critical_events_coverage(None, tbl, now_ms=_NOW_MS)
        self.assertEqual(result["count"], 1)
        forms = result["coverage"][0]["forms"]
        self.assertEqual(forms["per_wheel"]["state"], "SIGNAL_MISSING")

    def test_runnable_form_with_fresh_signal_stays_runnable(self):
        """Coverage form with fresh signal → state unchanged."""
        tbl = _make_table([_COVERAGE_PER_WHEEL])
        result = cer.get_critical_events_coverage(None, tbl, now_ms=_NOW_MS)
        forms = result["coverage"][0]["forms"]
        self.assertEqual(forms["per_wheel"]["state"], "RUNNABLE")

    def test_car_wide_car_has_observed_reason(self):
        """per_wheel form with NOT_RECEIVED must carry its observed reason (D12)."""
        tbl = _make_table([_COVERAGE_CAR_WIDE])
        result = cer.get_critical_events_coverage(None, tbl, now_ms=_NOW_MS)
        forms = result["coverage"][0]["forms"]
        self.assertEqual(forms["per_wheel"]["state"], "NOT_RECEIVED")
        self.assertEqual(forms["per_wheel"]["reason"], "per-wheel tire temperatures not received")
        self.assertEqual(forms["car_wide"]["state"], "RUNNABLE")

    def test_coverage_item_eventid_derived_from_episode_key(self):
        """FC1: eventId must be derived from episodeKey at read time — not stored.

        A CMS-shaped item (exact stored fields, no eventId) must come back
        with eventId equal to the part after COV# in episodeKey.
        Mutant guard: omitting the eventId derivation makes this fail.
        """
        item_no_event_id = {
            "vehicleId": "VEH-FC1",
            "episodeKey": "COV#critical_event.tire_overheat",
            "ruleVersion": Decimal("1"),
            "formInUse": "per_wheel",
            "writtenAtMs": Decimal(str(_NOW_MS)),
            "forms": {},
        }
        tbl = _make_table([item_no_event_id])
        result = cer.get_critical_events_coverage(None, tbl, now_ms=_NOW_MS)
        self.assertEqual(result["count"], 1)
        cov = result["coverage"][0]
        self.assertEqual(cov["eventId"], "critical_event.tire_overheat")


# ── get_critical_event_rules ──────────────────────────────────────────────────

_RULE_ROW_TIRE_FAST_LEAK = {
    "event_id": "critical_event.tire_fast_leak",
    "kind": "event",
    "rule_version": Decimal("1"),
    "alert_code": "EVT_TIRE_FAST_LEAK",
    "severity_hint": "P0",
    "rule_type": "condition",
    "enabled": True,
    "any_of": [
        {"label": "FL", "condition": "prev_last_window_avg(signal(196), 60000) - last_window_avg(signal(196), 60000) >= 3"}
    ],
    "clear": {
        "condition": "signal(196) >= 28",
        "hold_ms": Decimal("120000"),
        "max_open_ms": Decimal("86400000"),
    },
    "inputs": [
        {
            "signal_id": Decimal("196"),
            "unit": "PSI",
            "max_interval_ms": Decimal("30000"),
            "valid_min": Decimal("1"),
            "valid_max": Decimal("80"),
        },
    ],
}


class TestGetCriticalEventRules(unittest.TestCase):
    def test_template_name_from_alert_code(self):
        tbl = _make_table([_RULE_ROW_TIRE_FAST_LEAK])
        result = cer.get_critical_event_rules(tbl, _SIGNAL_CATALOG)
        rule = result["rules"][0]
        # String literal in test — not read from the constant under test
        self.assertEqual(rule["template_name"], "pullover_safe_location")

    def test_engine_overheat_template_name(self):
        row = dict(_RULE_ROW_TIRE_FAST_LEAK, alert_code="EVT_ENGINE_OVERHEAT_FAST",
                   event_id="critical_event.engine_overheat_fast")
        tbl = _make_table([row])
        result = cer.get_critical_event_rules(tbl, _SIGNAL_CATALOG)
        self.assertEqual(result["rules"][0]["template_name"], "pullover_stop_engine")

    def test_signal_name_and_vss_path_resolved_at_read_time(self):
        tbl = _make_table([_RULE_ROW_TIRE_FAST_LEAK])
        result = cer.get_critical_event_rules(tbl, _SIGNAL_CATALOG)
        inp = result["rules"][0]["inputs"][0]
        self.assertEqual(inp["signal_name"], "TirePressureFrontLeft")
        self.assertEqual(inp["vss_path"], "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure")

    def test_unknown_signal_id_gets_empty_strings(self):
        """Signal IDs not in the catalog get empty signal_name and vss_path."""
        row = dict(_RULE_ROW_TIRE_FAST_LEAK, inputs=[{"signal_id": Decimal("9999"), "unit": "PSI"}])
        tbl = _make_table([row])
        result = cer.get_critical_event_rules(tbl, _SIGNAL_CATALOG)
        inp = result["rules"][0]["inputs"][0]
        self.assertEqual(inp["signal_name"], "")
        self.assertEqual(inp["vss_path"], "")

    def test_count_matches_number_of_rules(self):
        tbl = _make_table([_RULE_ROW_TIRE_FAST_LEAK])
        result = cer.get_critical_event_rules(tbl, _SIGNAL_CATALOG)
        self.assertEqual(result["count"], 1)
        self.assertEqual(len(result["rules"]), 1)


# ── Index dispatch: group checks ─────────────────────────────────────────────

def _make_event(path, method, groups=None, fleet_ids=None):
    """Minimal API GW event for route dispatch tests."""
    return {
        "path": path,
        "httpMethod": method,
        "requestContext": {
            "authorizer": {
                "claims": {
                    "cognito:groups": ",".join(groups or []),
                    "custom:fleetIds": ",".join(fleet_ids or []),
                    "email": "test@example.com",
                }
            }
        },
        "queryStringParameters": None,
        "headers": {"origin": "https://example.com"},
        "body": None,
        "multiValueQueryStringParameters": None,
    }


ENV_BASE = {
    "VEHICLES_TABLE_NAME": "t-vehicles",
    "CRITICAL_EVENTS_TABLE_NAME": "t-critical-events",
    "CRITICAL_EVENT_RULES_TABLE_NAME": "t-critical-event-rules",
    "FLEET_ENROLLMENT_TABLE_NAME": "t-enrollment",
    "FLEETS_TABLE_NAME": "t-fleets",
    "TRIPS_TABLE_NAME": "t-trips",
    "SAFETY_EVENTS_TABLE_NAME": "t-safety",
    "MAINTENANCE_ALERTS_TABLE_NAME": "t-maint",
    "DTC_HISTORY_TABLE_NAME": "t-dtc",
    "CAMPAIGNS_TABLE_NAME": "t-campaigns",
    "USER_PREFERENCES_TABLE_NAME": "t-prefs",
    "DASHBOARD_METRICS_CACHE_TABLE": "t-cache",
    "VEHICLE_CERTIFICATES_TABLE_NAME": "t-certs",
    "DRIVERS_TABLE_NAME": "t-drivers",
    "SERVICE_HISTORY_TABLE_NAME": "t-svc",
    "DEPLOYMENT_STAGE": "test",
    "USER_POOL_ID": "us-east-1_EXAMPLE",
    "DRIVER_SELF_GUARD_ENABLED": "false",
    "REDIS_ENDPOINT": "",
}


class TestRulesRouteGroupGate(unittest.TestCase):
    """M2 mutation guard: rules route must refuse fleet-operator, fleet-guest, and driver."""

    def _call(self, groups, fleet_ids=None):
        with patch.dict(os.environ, ENV_BASE):
            evt = _make_event("/api/v1/critical-event-rules", "GET",
                              groups=groups, fleet_ids=fleet_ids)
            return index.handler(evt, {})

    def test_platform_admin_gets_200(self):
        with patch.dict(os.environ, ENV_BASE):
            with patch.object(index, "dynamodb") as mock_dyn:
                mock_tbl = MagicMock()
                mock_tbl.scan.return_value = {"Items": []}
                mock_dyn.Table.return_value = mock_tbl
                evt = _make_event("/api/v1/critical-event-rules", "GET",
                                  groups=["platform-admin"])
                resp = index.handler(evt, {})
        self.assertEqual(resp["statusCode"], 200)

    def test_fleet_viewer_gets_200(self):
        with patch.dict(os.environ, ENV_BASE):
            with patch.object(index, "dynamodb") as mock_dyn:
                mock_tbl = MagicMock()
                mock_tbl.scan.return_value = {"Items": []}
                mock_dyn.Table.return_value = mock_tbl
                evt = _make_event("/api/v1/critical-event-rules", "GET",
                                  groups=["fleet-viewer"])
                resp = index.handler(evt, {})
        self.assertEqual(resp["statusCode"], 200)

    def test_fleet_operator_gets_403(self):
        """M2: rules route must not be open to fleet-operator."""
        resp = self._call(["fleet-operator"])
        self.assertEqual(resp["statusCode"], 403, resp.get("body"))

    def test_fleet_guest_gets_403(self):
        """M2: rules route must not be open to fleet-guest."""
        resp = self._call(["fleet-guest"])
        self.assertEqual(resp["statusCode"], 403, resp.get("body"))

    def test_no_groups_gets_403(self):
        """A groupless caller (driver or unrecognised) must get 403."""
        resp = self._call([])
        self.assertEqual(resp["statusCode"], 403, resp.get("body"))


class TestPerVehicleRouteScope(unittest.TestCase):
    """M5 mutation guard: per-vehicle route must call _deny_vehicle_out_of_scope."""

    def _call_scoped(self, vehicle_item, fleet_ids):
        with patch.dict(os.environ, ENV_BASE):
            with patch.object(index, "dynamodb") as mock_dyn:
                mock_vt = MagicMock()
                mock_vt.get_item.return_value = (
                    {"Item": vehicle_item} if vehicle_item else {}
                )
                mock_ce_table = MagicMock()
                mock_ce_table.query.return_value = {"Items": []}

                def _table(name):
                    if "critical-events" in name:
                        return mock_ce_table
                    return mock_vt

                mock_dyn.Table.side_effect = _table
                evt = _make_event(
                    "/api/v1/vehicles/VEH-001/critical-events", "GET",
                    groups=["fleet-operator"], fleet_ids=fleet_ids,
                )
                return index.handler(evt, {})

    def test_fleetless_car_refused_for_scoped_caller(self):
        """M5: a scoped caller on a vehicle with no fleetId must get 403."""
        resp = self._call_scoped({"vehicleId": "VEH-001"}, fleet_ids=["fleet-A"])
        self.assertEqual(resp["statusCode"], 403, resp.get("body"))

    def test_car_in_other_fleet_refused(self):
        """Scoped caller holding fleet-A cannot see fleet-B vehicles."""
        resp = self._call_scoped({"vehicleId": "VEH-001", "fleetId": "fleet-B"},
                                  fleet_ids=["fleet-A"])
        self.assertEqual(resp["statusCode"], 403, resp.get("body"))

    def test_car_in_own_fleet_allowed(self):
        """Scoped caller holding the vehicle's fleet gets 200."""
        resp = self._call_scoped({"vehicleId": "VEH-001", "fleetId": "fleet-A"},
                                  fleet_ids=["fleet-A"])
        self.assertEqual(resp["statusCode"], 200, resp.get("body"))

    def test_unscoped_admin_sees_fleetless_car(self):
        """platform-admin (unscoped) is not denied by _deny_vehicle_out_of_scope."""
        with patch.dict(os.environ, ENV_BASE):
            with patch.object(index, "dynamodb") as mock_dyn:
                mock_vt = MagicMock()
                mock_vt.get_item.return_value = {"Item": {"vehicleId": "VEH-001"}}
                mock_ce_table = MagicMock()
                mock_ce_table.query.return_value = {"Items": []}

                def _table(name):
                    if "critical-events" in name:
                        return mock_ce_table
                    return mock_vt

                mock_dyn.Table.side_effect = _table
                evt = _make_event(
                    "/api/v1/vehicles/VEH-001/critical-events", "GET",
                    groups=["platform-admin"],
                )
                resp = index.handler(evt, {})
        self.assertEqual(resp["statusCode"], 200, resp.get("body"))


class TestStage2NotApplicableAndAlertGroup(unittest.TestCase):
    """Stage 2 D5 (NOT_APPLICABLE coverage passes through with reason) and D4 (alertGroup returned)."""

    def test_coverage_route_returns_not_applicable_with_reason(self):
        tbl = _make_table([_COVERAGE_NOT_APPLICABLE])
        result = cer.get_critical_events_coverage(None, tbl, now_ms=_NOW_MS)
        self.assertEqual(result["count"], 1)
        form = result["coverage"][0]["forms"]["default"]
        self.assertEqual(form["state"], "NOT_APPLICABLE")
        self.assertEqual(form["reason"], "powertrain EV")

    def test_not_applicable_never_promoted_to_signal_missing(self):
        """Even with a stale lastSeenAtCarMs, NOT_APPLICABLE stays NOT_APPLICABLE (a car property)."""
        item = dict(_COVERAGE_NOT_APPLICABLE, forms={"default": {
            "state": "NOT_APPLICABLE",
            "reason": "powertrain EV",
            "lastSeenAtCarMs": {"257": Decimal(str(_NOW_MS - 25 * 3600 * 1000))},
        }})
        result = cer.get_critical_events_coverage(None, _make_table([item]), now_ms=_NOW_MS)
        form = result["coverage"][0]["forms"]["default"]
        self.assertEqual(form["state"], "NOT_APPLICABLE")
        self.assertEqual(form["reason"], "powertrain EV")

    def test_per_vehicle_route_returns_not_applicable_and_alert_group(self):
        tbl = _make_table([_OPEN_EPISODE_GROUPED, _COVERAGE_NOT_APPLICABLE])
        result = cer.get_vehicle_critical_events("VEH-001", tbl, now_ms=_NOW_MS)
        self.assertEqual(result["openEpisodes"][0]["alertGroup"], "tire:FL")
        form = result["coverage"][0]["forms"]["default"]
        self.assertEqual(form["state"], "NOT_APPLICABLE")
        self.assertEqual(form["reason"], "powertrain EV")

    def test_handler_proxy_result_carries_not_applicable_and_alert_group(self):
        """Through index.handler (ProxyResult path): JSON body keeps reason and alertGroup."""
        with patch.dict(os.environ, ENV_BASE):
            with patch.object(index, "dynamodb") as mock_dyn:
                mock_vt = MagicMock()
                mock_vt.get_item.return_value = {"Item": {"vehicleId": "VEH-001", "fleetId": "fleet-A"}}
                mock_ce_table = MagicMock()
                mock_ce_table.query.return_value = {
                    "Items": [_OPEN_EPISODE_GROUPED, _COVERAGE_NOT_APPLICABLE]
                }

                def _table(name):
                    if "critical-events" in name:
                        return mock_ce_table
                    return mock_vt

                mock_dyn.Table.side_effect = _table
                evt = _make_event(
                    "/api/v1/vehicles/VEH-001/critical-events", "GET",
                    groups=["fleet-operator"], fleet_ids=["fleet-A"],
                )
                resp = index.handler(evt, {})
        self.assertEqual(resp["statusCode"], 200, resp.get("body"))
        body = json.loads(resp["body"])
        self.assertEqual(body["openEpisodes"][0]["alertGroup"], "tire:FL")
        form = body["coverage"][0]["forms"]["default"]
        self.assertEqual(form["state"], "NOT_APPLICABLE")
        self.assertEqual(form["reason"], "powertrain EV")


# ── Stage 2 D7 (T7.2): the car column ─────────────────────────────────────────

_EV = "critical_event.tire_blowout"
_PLAN = {
    _EV: {
        "carForm": True, "campaignName": "cms-critical-tire_blowout", "windowOnly": True,
        "inputs": [{"signalId": 196, "name": "TirePressureFrontLeft"}],
        "models": {
            "M-EV": {"state": "COULD_RUN", "campaignId": "cms-critical-tire_blowout#m-ev-v1"},
            "M-OLD": {"state": "NOT_DECODED", "missing": [{"signalId": 196, "name": "TirePressureFrontLeft"}]},
            "M-ICE": {"state": "NOT_APPLICABLE", "reason": "powertrain ICE not in [EV]"},
        },
    },
    "critical_event.stranded": {"carForm": False, "notCarExpressible": "rule_type hold runs only in the cloud"},
    "critical_event.tire_overheat": {"carForm": False},
}


def _cov(vid, event=_EV):
    return {"vehicleId": vid, "episodeKey": f"COV#{event}", "eventId": event, "forms": {}}


def _vehicles(pairs, pages=1):
    """Scan fake: vehicle rows split over *pages* pages."""
    items = [{"vehicleId": v, **({"modelManifestName": m} if m else {})} for v, m in pairs]
    tbl = MagicMock()
    chunk = max(1, -(-len(items) // pages))
    resps = []
    for i in range(pages):
        r = {"Items": items[i * chunk:(i + 1) * chunk]}
        if i < pages - 1:
            r["LastEvaluatedKey"] = {"vehicleId": f"p{i}"}
        resps.append(r)
    tbl.scan.side_effect = resps
    return tbl


_TB = "cms-critical-tire_blowout"


def _srow(vid, name=_TB, **kw):
    """A status row as VehicleCampaignStatusSink writes it for a per-car campaign row (``<name>-<VIN>``)."""
    return {"vehicleId": vid, "sk": f"CAMPAIGN#{name}-{vid}", "campaignId": f"{name}-{vid}",
            "campaignName": name, **kw}


def _status(rows):
    """Query fake over real-shaped status rows: the base table (vehicleId + sk prefix) or ``campaignId-index``."""
    tbl = MagicMock()

    def _query(**kw):
        k = kw["KeyConditionExpression"]
        if kw.get("IndexName") == "campaignId-index":
            return {"Items": [r for r in rows if r["campaignId"] == k._eq_val]}
        assert "IndexName" not in kw, kw
        # The table's keys (campaign_status_stack.py): another name is a ValidationException on the real table.
        assert (k._eq_name, k._prefix_name) == ("vehicleId", "sk"), (k._eq_name, k._prefix_name)
        return {"Items": [r for r in rows
                          if r["vehicleId"] == k._eq_val and r["sk"].startswith(k._prefix or "")]}

    tbl.query.side_effect = _query
    return tbl


class TestCarState(unittest.TestCase):
    """car_state: each D7 state, in its precedence order."""

    def test_not_car_expressible_names_the_rule_type(self):
        self.assertEqual(cer.car_state(_PLAN["critical_event.stranded"], "M-EV", True, None),
                         {"state": "NOT_CAR_EXPRESSIBLE", "reason": "rule_type hold runs only in the cloud"})

    def test_condition_row_without_car_form_has_no_car_side(self):
        self.assertIsNone(cer.car_state(_PLAN["critical_event.tire_overheat"], "M-EV", True, None))
        self.assertIsNone(cer.car_state(None, "M-EV", True, None))

    def test_not_decoded_names_the_input(self):
        out = cer.car_state(_PLAN[_EV], "M-OLD", True, None)
        self.assertEqual(out["state"], "NOT_DECODED")
        self.assertIn("TirePressureFrontLeft (196)", out["reason"])
        self.assertEqual(out["missingInputs"], [{"signalId": 196, "name": "TirePressureFrontLeft"}])

    def test_model_without_fwe_manifest_is_not_decoded_with_every_input(self):
        out = cer.car_state(_PLAN[_EV], "OEM1-SEDAN", True, None)
        self.assertEqual(out["state"], "NOT_DECODED")
        self.assertIn("OEM1-SEDAN has no FWE decoder manifest", out["reason"])
        self.assertEqual(out["missingInputs"], _PLAN[_EV]["inputs"])
        self.assertEqual(cer.car_state(_PLAN[_EV], None, True, None)["reason"],
                         "vehicle has no modelManifestName")

    def test_not_applicable_keeps_the_powertrain_reason(self):
        self.assertEqual(cer.car_state(_PLAN[_EV], "M-ICE", True, None),
                         {"state": "NOT_APPLICABLE", "reason": "powertrain ICE not in [EV]"})

    def test_active_only_on_a_healthy_status_row(self):
        out = cer.car_state(_PLAN[_EV], "M-EV", True, {"syncStatus": "HEALTHY", "carSyncSince": Decimal("5")})
        self.assertEqual(out["state"], "ACTIVE")
        self.assertEqual(out["syncedSinceMs"], 5)
        self.assertEqual(out["campaignId"], "cms-critical-tire_blowout#m-ev-v1")

    def test_unsynced_status_row_is_could_run_with_the_status(self):
        out = cer.car_state(_PLAN[_EV], "M-EV", True, {"syncStatus": "PENDING", "syncReason": "awaiting checkin"})
        self.assertEqual(out["state"], "COULD_RUN")
        self.assertEqual(out["reason"], "campaign PENDING: awaiting checkin")

    def test_no_status_row_is_could_run(self):
        out = cer.car_state(_PLAN[_EV], "M-EV", True, None)
        self.assertEqual(out["state"], "COULD_RUN")
        self.assertEqual(out["reason"], "no campaign on this car yet")

    def test_agent_too_old_beats_active_on_a_window_only_row(self):
        """A synced window-only campaign never fires on an agent without patch 6: not ACTIVE."""
        healthy = {"syncStatus": "HEALTHY"}
        out = cer.car_state(_PLAN[_EV], "M-EV", True, healthy, agent_has_window_conditions=False)
        self.assertEqual(out["state"], "AGENT_TOO_OLD")
        not_window = dict(_PLAN[_EV], windowOnly=False)
        self.assertEqual(cer.car_state(not_window, "M-EV", True, healthy,
                                       agent_has_window_conditions=False)["state"], "ACTIVE")

    def test_unread_vehicle_row_is_no_state(self):
        self.assertEqual(cer.car_state(_PLAN[_EV], None, False, None),
                         {"state": None, "reason": "vehicle model not read"})

    def test_unknown_plan_state_is_no_state(self):
        plan = dict(_PLAN[_EV], models={"M-EV": {"state": "BOGUS", "campaignId": "c"}})
        self.assertEqual(cer.car_state(plan, "M-EV", True, {"syncStatus": "HEALTHY"}),
                         {"state": None, "reason": "unknown plan state"})

    def test_capped_status_read_without_a_row_is_no_state(self):
        out = cer.car_state(_PLAN[_EV], "M-EV", True, None, status_known=False)
        self.assertIsNone(out["state"])
        self.assertEqual(out["reason"], "campaign status not read")
        # A row that was read still counts when the read was capped.
        self.assertEqual(cer.car_state(_PLAN[_EV], "M-EV", True, {"syncStatus": "HEALTHY"},
                                       status_known=False)["state"], "ACTIVE")

    def test_car_reported_undecodable_input_is_not_decoded(self):
        row = {"syncStatus": "HEALTHY", "undecodableSignals": [Decimal("196"), Decimal("9999")]}
        out = cer.car_state(_PLAN[_EV], "M-EV", True, row)
        self.assertEqual(out["state"], "NOT_DECODED")
        self.assertEqual(out["missingInputs"], [{"signalId": 196, "name": "TirePressureFrontLeft"}])
        self.assertIn("the car reports TirePressureFrontLeft (196) undecodable", out["reason"])
        other = {"syncStatus": "HEALTHY", "undecodableSignals": [Decimal("9999")]}
        self.assertEqual(cer.car_state(_PLAN[_EV], "M-EV", True, other)["state"], "ACTIVE")
        # Car-reported NOT_DECODED outranks AGENT_TOO_OLD (review t72 c2 S1).
        self.assertEqual(cer.car_state(_PLAN[_EV], "M-EV", True, row,
                                       agent_has_window_conditions=False)["state"], "NOT_DECODED")

    def test_patch_6_constant_matches_the_fwe_dockerfile(self):
        """FWE_AGENT_HAS_WINDOW_CONDITIONS is True only while Dockerfile.fwe applies patch 6."""
        repo = os.path.abspath(os.path.join(SCRIPT_DIR, *[".."] * 5))
        with open(os.path.join(repo, "services", "simulation", "Dockerfile.fwe"), encoding="utf-8") as fh:
            applies = "git apply --verbose /tmp/0006-window-function-condition-not-static.patch" in fh.read()
        self.assertEqual(cer.FWE_AGENT_HAS_WINDOW_CONDITIONS, applies)
        self.assertTrue(applies)


class TestAddCarColumn(unittest.TestCase):
    """add_car_column: reads only listed cars and needed campaigns; failures never become a state."""

    def _body(self, *items):
        return {"coverage": list(items), "count": len(items), "truncated": False}

    def test_joins_model_and_status_per_car(self):
        body = self._body(_cov("V1"), _cov("V2"), _cov("V3"), _cov("V4"), _cov("V1", "critical_event.stranded"))
        veh = _vehicles([("V1", "M-EV"), ("V2", "M-EV"), ("V3", "M-OLD"), ("V4", "M-ICE"), ("V9", "M-EV")])
        st = _status([_srow("V1", syncStatus="HEALTHY"), _srow("V9", syncStatus="HEALTHY")])
        out = cer.add_car_column(body, veh, st, plan=_PLAN)
        by = {(c["vehicleId"], c["eventId"]): c["car"] for c in out["coverage"]}
        self.assertEqual(by[("V1", _EV)]["state"], "ACTIVE")
        self.assertEqual(by[("V2", _EV)]["state"], "COULD_RUN")
        self.assertEqual(by[("V3", _EV)]["state"], "NOT_DECODED")
        self.assertEqual(by[("V4", _EV)]["state"], "NOT_APPLICABLE")
        self.assertEqual(by[("V1", "critical_event.stranded")]["state"], "NOT_CAR_EXPRESSIBLE")
        self.assertFalse(out["carUnavailable"])
        self.assertFalse(out["carTruncated"])
        self.assertNotIn("V9", {c["vehicleId"] for c in out["coverage"]})  # scope: only listed cars
        # One Query per listed car with a COULD_RUN car-form plan (V3/V4's models don't sync one).
        queried = {kw.kwargs["KeyConditionExpression"]._eq_val for kw in st.query.call_args_list}
        self.assertEqual(queried, {"V1", "V2"})
        self.assertEqual(st.query.call_count, 2)

    def test_healthy_per_car_row_is_active(self):
        """The real row shape: campaignId ``<name>-<VIN>``, not the plan's ``<name>#<ref>`` (issue 2026-12-18)."""
        st = _status([_srow("V1", syncStatus="HEALTHY", carSyncSince=Decimal("7"))])
        out = cer.add_car_column(self._body(_cov("V1")), _vehicles([("V1", "M-EV")]), st, plan=_PLAN)
        car = out["coverage"][0]["car"]
        self.assertEqual(car["state"], "ACTIVE")
        self.assertEqual(car["syncedSinceMs"], 7)
        self.assertEqual(car["campaignId"], "cms-critical-tire_blowout#m-ev-v1")
        kw = st.query.call_args.kwargs
        self.assertNotIn("IndexName", kw)
        self.assertEqual(kw["KeyConditionExpression"]._eq_name, "vehicleId")
        self.assertEqual(kw["KeyConditionExpression"]._eq_val, "V1")
        self.assertEqual(kw["KeyConditionExpression"]._prefix_name, "sk")
        self.assertEqual(kw["KeyConditionExpression"]._prefix, "CAMPAIGN#cms-critical-")

    def test_row_of_another_campaign_on_the_same_car_is_not_active(self):
        st = _status([_srow("V1", "cms-critical-crash_stopped", syncStatus="HEALTHY"),
                      _srow("V2", syncStatus="HEALTHY")])
        out = cer.add_car_column(self._body(_cov("V1")), _vehicles([("V1", "M-EV")]), st, plan=_PLAN)
        self.assertEqual(out["coverage"][0]["car"]["state"], "COULD_RUN")
        self.assertEqual(out["coverage"][0]["car"]["reason"], "no campaign on this car yet")

    def test_healthy_row_wins_over_a_duplicate_of_the_same_name(self):
        dup = dict(_srow("V1", syncStatus="NOT_SENT", syncReason=f"DUPLICATE: superseded by {_TB}-V1"),
                   sk=f"CAMPAIGN#{_TB}-old", campaignId=f"{_TB}-old")
        st = _status([dup, _srow("V1", syncStatus="HEALTHY")])
        out = cer.add_car_column(self._body(_cov("V1")), _vehicles([("V1", "M-EV")]), st, plan=_PLAN)
        self.assertEqual(out["coverage"][0]["car"]["state"], "ACTIVE")

    def test_healthy_row_wins_even_when_it_is_not_the_cars_own_row(self):
        """A lower-id ``vehicle:`` row won the processor's dedup; the car's own ``<name>-<VIN>`` row lost."""
        winner = dict(_srow("V1", syncStatus="HEALTHY"), sk=f"CAMPAIGN#{_TB}-0assign", campaignId=f"{_TB}-0assign")
        own = _srow("V1", syncStatus="NOT_SENT", syncReason=f"DUPLICATE: superseded by {_TB}-0assign")
        st = _status([winner, own])  # sk order, as the Query returns them
        out = cer.add_car_column(self._body(_cov("V1")), _vehicles([("V1", "M-EV")]), st, plan=_PLAN)
        self.assertEqual(out["coverage"][0]["car"]["state"], "ACTIVE")

    def test_two_unsynced_rows_of_one_name_show_the_cars_own_rows_reason(self):
        """Neither row HEALTHY: the ``<name>-<VIN>`` row (a ``vehicle:`` target, which beats ``all``) is shown."""
        loser = dict(_srow("V1", syncStatus="NOT_SENT", syncReason=f"DUPLICATE: superseded by {_TB}-V1"),
                     sk=f"CAMPAIGN#{_TB}-0fleet", campaignId=f"{_TB}-0fleet")
        own = _srow("V1", syncStatus="PENDING")
        st = _status([loser, own])  # sk order: the loser is read first
        out = cer.add_car_column(self._body(_cov("V1")), _vehicles([("V1", "M-EV")]), st, plan=_PLAN)
        self.assertEqual(out["coverage"][0]["car"]["state"], "COULD_RUN")
        self.assertEqual(out["coverage"][0]["car"]["reason"], "campaign PENDING")

    def test_car_budget_caps_the_cars_queried_and_truncates_the_rest(self):
        body = self._body(_cov("V1"), _cov("V2"), _cov("V3"))
        veh = _vehicles([("V1", "M-EV"), ("V2", "M-EV"), ("V3", "M-EV")])
        st = _status([_srow(v, syncStatus="HEALTHY") for v in ("V1", "V2", "V3")])
        with patch.object(cer, "_CAR_QUERY_MAX_CARS", 2):
            out = cer.add_car_column(body, veh, st, plan=_PLAN)
        self.assertEqual(st.query.call_count, 2)
        queried = {kw.kwargs["KeyConditionExpression"]._eq_val for kw in st.query.call_args_list}
        self.assertEqual(queried, {"V1", "V2"})
        by = {c["vehicleId"]: c["car"] for c in out["coverage"]}
        self.assertEqual(by["V1"]["state"], "ACTIVE")
        self.assertEqual(by["V2"]["state"], "ACTIVE")
        self.assertEqual(by["V3"]["state"], None)
        self.assertEqual(by["V3"]["reason"], "campaign status not read")
        self.assertTrue(out["carTruncated"])
        self.assertFalse(out["carUnavailable"])

    def test_car_budget_is_300(self):
        self.assertEqual(cer._CAR_QUERY_MAX_CARS, 300)

    def test_per_car_page_cap_degrades_that_car_only(self):
        st = MagicMock()

        def _query(**kw):
            if kw["KeyConditionExpression"]._eq_val == "V1":
                return {"Items": [_srow("V1", "cms-critical-crash_stopped", syncStatus="HEALTHY")],
                        "LastEvaluatedKey": {"vehicleId": "V1", "sk": "x"}}
            return {"Items": [_srow("V2", syncStatus="HEALTHY")]}

        st.query.side_effect = _query
        veh = _vehicles([("V1", "M-EV"), ("V2", "M-EV")])
        out = cer.add_car_column(self._body(_cov("V1"), _cov("V2")), veh, st, plan=_PLAN)
        self.assertEqual(st.query.call_count, cer._STATUS_QUERY_MAX_PAGES + 1)
        self.assertTrue(out["carTruncated"])
        self.assertEqual(out["coverage"][0]["car"]["state"], None)
        self.assertEqual(out["coverage"][0]["car"]["reason"], "campaign status not read")
        self.assertEqual(out["coverage"][1]["car"]["state"], "ACTIVE")
        later = [c.kwargs for c in st.query.call_args_list if c.kwargs["KeyConditionExpression"]._eq_val == "V1"][1:]
        self.assertTrue(all(kw["ExclusiveStartKey"] == {"vehicleId": "V1", "sk": "x"} for kw in later))

    def test_vehicle_scan_projects_only_id_and_model_and_follows_pages(self):
        veh = _vehicles([("V0", "M-EV"), ("V1", "M-EV")], pages=2)
        out = cer.add_car_column(self._body(_cov("V1")), veh, _status([]), plan=_PLAN)
        self.assertEqual(veh.scan.call_count, 2)
        kw = veh.scan.call_args_list[0].kwargs
        self.assertEqual(set(kw["ExpressionAttributeNames"].values()), {"vehicleId", "modelManifestName"})
        self.assertEqual(out["coverage"][0]["car"]["state"], "COULD_RUN")

    def test_no_reads_when_no_listed_event_has_a_car_form(self):
        veh, st = _vehicles([]), _status([])
        out = cer.add_car_column(self._body(_cov("V1", "critical_event.tire_overheat")), veh, st, plan=_PLAN)
        veh.scan.assert_not_called()
        st.query.assert_not_called()
        self.assertIsNone(out["coverage"][0]["car"])

    def test_failed_read_is_car_unavailable_not_a_state(self):
        veh = MagicMock()
        veh.scan.side_effect = RuntimeError("AccessDenied")
        out = cer.add_car_column(self._body(_cov("V1")), veh, _status([]), plan=_PLAN)
        self.assertTrue(out["carUnavailable"])
        self.assertIsNone(out["coverage"][0]["car"])
        st = MagicMock()
        st.query.side_effect = RuntimeError("ThrottlingException")
        out = cer.add_car_column(self._body(_cov("V1")), _vehicles([("V1", "M-EV")]), st, plan=_PLAN)
        self.assertTrue(out["carUnavailable"])
        self.assertIsNone(out["coverage"][0]["car"])

    def test_capped_status_query_is_truncated_and_rowless_cars_have_no_state(self):
        st = MagicMock()
        st.query.return_value = {"Items": [_srow("V1", "cms-critical-crash_stopped", syncStatus="HEALTHY")],
                                 "LastEvaluatedKey": {"vehicleId": "V1", "sk": "x"}}
        out = cer.add_car_column(self._body(_cov("V1")), _vehicles([("V1", "M-EV")]), st, plan=_PLAN)
        self.assertEqual(st.query.call_count, cer._STATUS_QUERY_MAX_PAGES)
        self.assertTrue(out["carTruncated"])
        self.assertEqual(out["coverage"][0]["car"]["state"], None)
        self.assertEqual(out["coverage"][0]["car"]["reason"], "campaign status not read")

    def test_vehicle_scan_stops_once_every_listed_car_is_found(self):
        veh = _vehicles([("V1", "M-EV"), ("V0", "M-EV")], pages=2)
        out = cer.add_car_column(self._body(_cov("V1")), veh, _status([]), plan=_PLAN)
        self.assertEqual(veh.scan.call_count, 1)
        self.assertFalse(out["carTruncated"])

    def test_malformed_status_row_degrades_that_car_only(self):
        st = _status([_srow("V1", syncStatus="HEALTHY", undecodableSignals="196"),
                      _srow("V2", syncStatus="HEALTHY", undecodableSignals=[{"bad": 1}])])
        veh = _vehicles([("V1", "M-EV"), ("V2", "M-EV")])
        out = cer.add_car_column(self._body(_cov("V1"), _cov("V2")), veh, st, plan=_PLAN)
        self.assertEqual(out["coverage"][0]["car"]["state"], "ACTIVE")  # a string is not a list of ids
        self.assertEqual(out["coverage"][1]["car"]["state"], "ACTIVE")  # non-numeric entry skipped
        with patch.object(cer, "car_state", side_effect=TypeError("boom")):
            out = cer.add_car_column(self._body(_cov("V1")), _vehicles([("V1", "M-EV")]), st, plan=_PLAN)
        self.assertEqual(out["coverage"][0]["car"], {"state": None, "reason": "car state not computed"})
        self.assertFalse(out["carUnavailable"])

    def test_capped_vehicle_scan_says_truncated_and_unread_car_has_no_state(self):
        veh = MagicMock()
        veh.scan.return_value = {"Items": [{"vehicleId": "Vx", "modelManifestName": "M-EV"}],
                                 "LastEvaluatedKey": {"vehicleId": "Vx"}}
        out = cer.add_car_column(self._body(_cov("V1")), veh, _status([]), plan=_PLAN)
        self.assertEqual(veh.scan.call_count, cer._VEHICLE_SCAN_MAX_PAGES)
        self.assertTrue(out["carTruncated"])
        self.assertEqual(out["coverage"][0]["car"], {"state": None, "reason": "vehicle model not read"})

    def test_committed_plan_loads(self):
        plan = cer.load_car_plan()
        self.assertTrue(plan["critical_event.tire_blowout"]["carForm"])
        self.assertTrue(plan["critical_event.tire_blowout"]["windowOnly"])
        self.assertIn("notCarExpressible", plan["critical_event.crash_silent"])

    def test_handler_adds_car_column(self):
        with patch.dict(os.environ, dict(ENV_BASE, VEHICLE_CAMPAIGN_STATUS_TABLE="t-status")):
            with patch.object(index, "dynamodb") as mock_dyn:
                ce = _make_table([_cov("V1", "critical_event.tire_blowout")])
                veh = _vehicles([("V1", "MERIDIAN-AZIMUTH")])
                st = _status([_srow("V1", syncStatus="HEALTHY")])
                mock_dyn.Table.side_effect = lambda n: {"t-critical-events": ce, "t-vehicles": veh,
                                                        "t-status": st}.get(n, MagicMock())
                resp = index.handler(_make_event("/api/v1/critical-events/coverage", "GET",
                                                 groups=["platform-admin"]), {})
        self.assertEqual(resp["statusCode"], 200, resp.get("body"))
        body = json.loads(resp["body"])
        self.assertEqual(body["coverage"][0]["car"]["state"], "ACTIVE")
        self.assertFalse(body["carUnavailable"])

    def test_handler_without_status_table_is_car_unavailable(self):
        env = {k: v for k, v in ENV_BASE.items()}
        with patch.dict(os.environ, env):
            os.environ.pop("VEHICLE_CAMPAIGN_STATUS_TABLE", None)
            with patch.object(index, "dynamodb") as mock_dyn:
                mock_dyn.Table.return_value = _make_table([_cov("V1")])
                resp = index.handler(_make_event("/api/v1/critical-events/coverage", "GET",
                                                 groups=["platform-admin"]), {})
        body = json.loads(resp["body"])
        self.assertTrue(body["carUnavailable"])
        self.assertIsNone(body["coverage"][0]["car"])


if __name__ == "__main__":
    unittest.main()
