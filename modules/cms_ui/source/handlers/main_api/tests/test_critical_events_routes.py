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
    """Minimal stand-in for boto3.dynamodb.conditions.Key."""
    def __init__(self, name):
        self._name = name
        self._prefix = None
        self._eq_val = None
    def eq(self, val):
        self._eq_val = val
        return self
    def begins_with(self, prefix):
        self._prefix = prefix
        return self
    def __and__(self, other):
        result = _Key(self._name)
        result._prefix = getattr(other, "_prefix", None) or self._prefix
        result._eq_val = self._eq_val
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

_SIGNAL_CATALOG = {
    "196": {"name": "TirePressureFrontLeft", "vssPath": "Vehicle.Chassis.Axle.Row1.Wheel.Left.Tire.Pressure", "unit": "PSI", "dataType": "float"},
    "257": {"name": "CoolantTemp", "vssPath": "Vehicle.Powertrain.Engine.CoolantTemperature", "unit": "°F", "dataType": "float"},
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


if __name__ == "__main__":
    unittest.main()
