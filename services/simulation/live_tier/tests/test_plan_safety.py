# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Plan-safety invariant tests for the live-tier daily planner.

These tests guard the deterministic safety seam between the scheduled live-tier
simulation and AVX's triage classifier: a planned run must never produce
telemetry or fault codes that would trigger a stop-driving or 911 directive on
a demo driver's phone.

Green tests (pass today)
------------------------
  TestPinnedYamlDigest  — regression guard for the pinned fixture; fails only
                          if the fixture drifts from AVX's source file.

Red tests (xfail strict=True, expected failures)
-------------------------------------------------
All remaining test classes are marked xfail(strict=True) because
``services/simulation/live_tier/planner.py`` (task 6.2) has not landed yet.
Each xfail test raises an AssertionError naming the owning task — NOT an
ImportError — so the failure message is unambiguous in pytest output.

  TestFaultAllowlistExcludesP0Codes           — task 6.2
  TestPlannedSocStaysAboveP0Margin            — task 6.2
  TestC1234ScenarioDisabled                   — task 6.2
  TestSafetyRateRequired                      — task 6.2
  TestPlannedTelemetryBelowP0Thresholds       — task 6.2
  TestPlannedValuesPerDutyCycleFleetType      — task 6.2  (W3 fix)
  TestFaultAllowlistGradesP2OrLower           — task 6.2  (AVX escalation fix)
  TestFaultAllowlistExcludesPlantedFamilies   — task 1.9/6.4 (S1; stage D 2.2
                                                not yet landed)

Spec reference: cms-adp-convergence-stage2 task 1.7, decisions S1.

Fixture origin
--------------
  fixtures/dtc_severity.pinned.yaml
      Byte copy of AVX lambdas/shared/dtc_severity.yaml.
      Source path : AVX repo, lambdas/shared/dtc_severity.yaml
      AVX commit  : 325ab3a0 (fix(dtc-catalog): C2206 wording claims only what the
                    CMS rule backs; grade C2206 P0). Re-pinned 2026-12-09 from
                    fa4fb46; the only change is the added C2206 row
                    (issue 2026-12-09-flat-tire-follow-ons).
      SHA-256     : 8d6b1b5a519b0bb76ea27bb905a32f99366061d0d1586a32e866b60736b373fb

P0 threshold constants
-----------------------
Pinned from AVX lambdas/triage-classifier/types.py TenantThresholds defaults,
same AVX commit fa4fb46.  Never used as raw literals in assertions — always
through the named constants below.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import subprocess
import sys

import pytest
import yaml

# ── Fixture paths ─────────────────────────────────────────────────────────────

_HERE = os.path.dirname(os.path.abspath(__file__))
_FIXTURES = os.path.join(_HERE, "fixtures")
_PINNED_YAML = os.path.join(_FIXTURES, "dtc_severity.pinned.yaml")
_PLANTED_JSON = os.path.join(_FIXTURES, "planted_code_families.pinned.json")

# ADP repository root — used only by the git-live fixture check.
_ADP_REPO = os.environ.get(
    "ADP_REPO_ROOT",
    os.path.join(os.path.expanduser("~"), "automotive-data-platform-on-aws"),
)
_PLANTS_PY_PATH = (
    "platform-foundation/source/data-products/fleet_fault_events/"
    "fleet_fault_events/plants.py"
)

# AVX source metadata (read-only reference; never imported at runtime).
_AVX_SOURCE_PATH = (
    "<AVX repo>/lambdas/shared/dtc_severity.yaml"
)
_AVX_COMMIT = "325ab3a0"
_PINNED_SHA256 = (
    "8d6b1b5a519b0bb76ea27bb905a32f99366061d0d1586a32e866b60736b373fb"
)

# ── P0 threshold constants (pinned from AVX types.py TenantThresholds) ────────
#
# Source : lambdas/triage-classifier/types.py, AVX commit fa4fb46.
# Never replace these with raw literals in assertions.
#
#   TenantThresholds.battery_soc_p0_pct = 5.0
#   TenantThresholds.coolant_temp_p0_c  = 125.0  (types.py:67)
#   TenantThresholds.oil_temp_p0_c      = 150.0  (types.py:77)
#   abs_status_ok=False while speed > 0  → P0 (stop driving)

_BATTERY_SOC_P0_PCT: float = 5.0    # TenantThresholds.battery_soc_p0_pct
_COOLANT_TEMP_P0_C: float = 125.0   # TenantThresholds.coolant_temp_p0_c, types.py:67
_OIL_TEMP_P0_C: float = 150.0       # TenantThresholds.oil_temp_p0_c, types.py:77

# ── P1 threshold constants (pinned from AVX types.py TenantThresholds) ────────
#
# Source : lambdas/triage-classifier/types.py, AVX commit fa4fb46.
#   TenantThresholds.coolant_temp_p1_c = 115.0  (types.py:66)
#   TenantThresholds.oil_temp_p1_c     = 140.0  (types.py:76)
#
# The predictive escalator (classifier.py:276-290) raises P1 one tier to P0
# for Meridian tenants, which set predictiveMaintenanceWeight to
# "escalator-one-tier" (AVX seed-meridian-fleet.py:130, seed-personas.py:169).
# A planned value anywhere in the P1 band (coolant 115–125 °C, oil 140–150 °C)
# therefore becomes stop-driving under a concurrent high-risk predictive signal.
# Planned telemetry must stay *below* these P1 floors.
#
# The recall escalator (classifier.py:255-273) cannot fire at fa4fb46: telemetry
# ReasonFragments carry extra={"threshold": threshold} only (classifier.py:145)
# and no "system" key, so other_implicated_systems is always empty.

_COOLANT_TEMP_P1_C: float = 115.0  # TenantThresholds.coolant_temp_p1_c, types.py:66
_OIL_TEMP_P1_C: float = 140.0      # TenantThresholds.oil_temp_p1_c, types.py:76

# Spec 1.7 item 2: planner minimum ≥ 15 %; margin above the P0 threshold.
_SOC_P0_SAFETY_MARGIN_PTS: float = 10.0
_PLANNER_MIN_SOC_PCT: float = 15.0

# ── Lazy planner import — ImportError becomes AssertionError ──────────────────
#
# sys.path is extended so the import works once planner.py lands.
# Until then _PLANNER_AVAILABLE = False, and every test in the xfail classes
# fails with `assert _PLANNER_AVAILABLE, "<task name>"`.

_LIVE_TIER_DIR = os.path.dirname(_HERE)   # .../services/simulation/live_tier
_SIM_DIR = os.path.dirname(_LIVE_TIER_DIR)  # .../services/simulation

for _p in (_SIM_DIR, _LIVE_TIER_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    import planner as _planner   # noqa: E402  (live_tier/planner.py)
    _PLANNER_AVAILABLE = True
except ImportError:
    _planner = None  # type: ignore[assignment]
    _PLANNER_AVAILABLE = False

_PLANNER_TASK = "cms-adp-convergence-stage2 task 6.2"
_PLANTED_TASK = "cms-adp-convergence-stage2 task 1.9/6.4"
_DUTY_CYCLE_TASK = "cms-adp-convergence-stage2 task 4.1"

# ── P0 codes derived from the pinned YAML (loaded once at collection time) ────


def _load_p0_codes_from_pinned_yaml() -> frozenset[str]:
    """Return the set of DTC codes the pinned YAML grades P0.

    P0 is produced by (severity ∈ {critical, high}) AND (safe_to_drive = "no").
    """
    with open(_PINNED_YAML, encoding="utf-8") as fh:
        table = yaml.safe_load(fh)
    return frozenset(
        code
        for code, attrs in table.items()
        if isinstance(attrs, dict)
        and attrs.get("severity") in ("critical", "high")
        and str(attrs.get("safe_to_drive", "yes")) == "no"
    )


_P0_CODES_FROM_PINNED: frozenset[str] = _load_p0_codes_from_pinned_yaml()

# ── Duty-cycle fleet types and table path (spec D9/D10, tasks 4.1/6.2) ────────
#
# The four CMS demo fleet type slugs that have a row in the duty-cycle table.
# Source: deployment/config/duty_cycle.yaml (created by task 4.1).

_SERVICES_DIR = os.path.dirname(_SIM_DIR)          # .../services
_CMS_ROOT = os.path.dirname(_SERVICES_DIR)          # <repo root>
_DUTY_CYCLE_YAML = os.path.join(
    _CMS_ROOT, "deployment", "config", "duty_cycle.yaml"
)

_DUTY_CYCLE_FLEET_TYPES: tuple[str, ...] = (
    "demo-lastmile-delivery",
    "demo-field-service",
    "demo-city-public",
    "demo-rental-carshare",
)


def _load_duty_cycle_table() -> dict:
    """Load the CMS copy of the duty-cycle YAML (task 4.1).

    Raises AssertionError naming task 4.1 if the file does not exist yet.
    """
    assert os.path.isfile(_DUTY_CYCLE_YAML), (
        f"Duty-cycle table not found at {_DUTY_CYCLE_YAML!r}. "
        f"It is created by {_DUTY_CYCLE_TASK}."
    )
    with open(_DUTY_CYCLE_YAML, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


# ── Grade derivation from pinned YAML (same mapping as the YAML header) ───────
#
# (severity, str(safe_to_drive)) → P-level int (0 = P0 stop-driving)
# Source: dtc_severity.pinned.yaml header comment, AVX commit fa4fb46.

_SEVERITY_TO_LEVEL: dict[tuple[str, str], int] = {
    ("critical", "no"):      0,
    ("critical", "limited"): 1,
    ("critical", "yes"):     1,
    ("high",     "no"):      0,
    ("high",     "limited"): 1,
    ("high",     "yes"):     1,
    ("moderate", "no"):      1,
    ("moderate", "limited"): 2,
    ("moderate", "yes"):     2,
    ("low",      "no"):      2,
    ("low",      "limited"): 3,
    ("low",      "yes"):     3,
}

# ── Tests ─────────────────────────────────────────────────────────────────────


class TestPinnedYamlDigest:
    """Regression guard — passes today; fails only if the fixture drifts.

    This class is NOT xfail.  It is a permanent regression guard that confirms
    the pinned fixture is byte-identical to AVX's source file.  An upstream
    edit to dtc_severity.yaml will fail this test rather than silently widening
    the planner's allowlist.
    """

    def test_pinned_yaml_digest(self) -> None:
        """Fixture SHA-256 must match the pinned digest."""
        with open(_PINNED_YAML, "rb") as fh:
            actual = hashlib.sha256(fh.read()).hexdigest()
        assert actual == _PINNED_SHA256, (
            "dtc_severity.pinned.yaml has drifted from AVX source.\n"
            f"  Pinned  SHA-256 : {_PINNED_SHA256}\n"
            f"  Current SHA-256 : {actual}\n"
            f"  Source path     : {_AVX_SOURCE_PATH}\n"
            f"  AVX commit      : {_AVX_COMMIT}\n"
            "Update the fixture and re-pin _PINNED_SHA256 in this file."
        )

    def test_known_p0_codes_present_in_pinned_yaml(self) -> None:
        """Sanity: the 9 known AVX P0 codes must be in the parsed set."""
        known_p0 = frozenset({
            "B0001_FIRE", "C1234", "C2206", "P0217", "P0520",
            "P0700", "P0A80", "U3000", "U3000_CRASH",
        })
        missing = known_p0 - _P0_CODES_FROM_PINNED
        assert not missing, (
            f"Expected P0 codes missing from pinned fixture: {sorted(missing)}\n"
            f"Full pinned P0 set: {sorted(_P0_CODES_FROM_PINNED)}"
        )


class TestFaultAllowlistExcludesP0Codes:
    """The planner's FAULT_ALLOWLIST must be disjoint from all AVX P0 codes.

    Red because live_tier/planner.py is not implemented yet (task 6.2).
    Each method asserts _PLANNER_AVAILABLE first so the failure is an
    AssertionError naming the task, not a ModuleNotFoundError.
    """

    def test_planner_module_available(self) -> None:
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )

    def test_fault_allowlist_excludes_all_p0_codes(self) -> None:
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )
        overlap = set(_planner.FAULT_ALLOWLIST) & _P0_CODES_FROM_PINNED  # type: ignore[union-attr]
        assert not overlap, (
            f"planner.FAULT_ALLOWLIST contains AVX P0 code(s): {sorted(overlap)!r}.\n"
            "A scheduled simulation must never cause a stop-driving directive.\n"
            f"P0 codes from pinned fixture (AVX commit {_AVX_COMMIT}): "
            f"{sorted(_P0_CODES_FROM_PINNED)}"
        )


class TestPlannedSocStaysAboveP0Margin:
    """Planned battery SoC must remain ≥ P0 threshold + safety margin.

    Spec 1.7 item 2: planner minimum ≥ 15 %; AVX P0 threshold ≤ 5 %.
    Assertions reference _BATTERY_SOC_P0_PCT and _SOC_P0_SAFETY_MARGIN_PTS,
    never raw literals.
    """

    def test_planner_module_available(self) -> None:
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )

    def test_min_soc_above_p0_plus_margin(self) -> None:
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )
        min_soc = _planner.MIN_BATTERY_SOC_PCT  # type: ignore[union-attr]
        floor = _BATTERY_SOC_P0_PCT + _SOC_P0_SAFETY_MARGIN_PTS
        assert min_soc >= floor, (
            f"planner.MIN_BATTERY_SOC_PCT = {min_soc} % is within "
            f"{_SOC_P0_SAFETY_MARGIN_PTS} pts of the AVX P0 threshold "
            f"({_BATTERY_SOC_P0_PCT} %; TenantThresholds.battery_soc_p0_pct, "
            f"AVX commit {_AVX_COMMIT}). Required floor: {floor} %."
        )

    def test_min_soc_matches_spec_minimum(self) -> None:
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )
        min_soc = _planner.MIN_BATTERY_SOC_PCT  # type: ignore[union-attr]
        assert min_soc >= _PLANNER_MIN_SOC_PCT, (
            f"planner.MIN_BATTERY_SOC_PCT = {min_soc} % < spec minimum "
            f"{_PLANNER_MIN_SOC_PCT} % (spec 1.7 item 2)."
        )


class TestC1234ScenarioDisabled:
    """The random C1234 tire-pressure scenario must be off for scheduled runs.

    C1234 (Brake system fault) is P0 in the pinned YAML — enabling it in a
    scheduled run would trigger a stop-driving directive on a demo driver's phone.
    """

    def test_planner_module_available(self) -> None:
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )

    def test_c1234_random_scenario_disabled(self) -> None:
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )
        assert not _planner.C1234_RANDOM_SCENARIO_ENABLED, (  # type: ignore[union-attr]
            "planner.C1234_RANDOM_SCENARIO_ENABLED is True. "
            "C1234 (Brake system fault) is P0 in the pinned AVX severity table — "
            "enabling it in a scheduled run triggers a stop-driving directive."
        )


class TestSafetyRateRequired:
    """Every planned run must carry an explicit --safety-rate strictly between 0 and 1.

    Omitting --safety-rate (or setting it to 1.0) lets the simulator default to
    forcing unsafe driving on every generated message.
    """

    def test_planner_module_available(self) -> None:
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )

    def test_default_safety_rate_is_set(self) -> None:
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )
        rate = _planner.DEFAULT_SAFETY_RATE  # type: ignore[union-attr]
        assert rate is not None, (
            "planner.DEFAULT_SAFETY_RATE is None. "
            "An absent --safety-rate forces the simulator default (1.0 = unsafe "
            "driving on every message)."
        )

    def test_default_safety_rate_below_one(self) -> None:
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )
        rate = _planner.DEFAULT_SAFETY_RATE  # type: ignore[union-attr]
        assert rate is not None and 0.0 < rate < 1.0, (
            f"planner.DEFAULT_SAFETY_RATE = {rate!r} must be strictly in (0, 1). "
            "A value of 1.0 forces unsafe driving on every simulated message."
        )

    def test_build_plan_includes_safety_rate(self) -> None:
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )
        plan = _planner.build_plan(vehicle_id="VIN-SAMPLE-001", fleet_type="meridian")  # type: ignore[union-attr]
        assert "safety_rate" in plan, (
            f"build_plan() output has no 'safety_rate' key: {sorted(plan)!r}. "
            "Every planned run must carry an explicit --safety-rate."
        )
        rate = plan["safety_rate"]
        assert 0.0 < rate < 1.0, (
            f"Planned safety_rate = {rate!r} is not in (0, 1). "
            "A rate of 1.0 forces unsafe driving."
        )


class TestPlannedTelemetryBelowP0Thresholds:
    """Planned coolant temp, oil temp and ABS must stay below AVX P0 thresholds.

    Thresholds from TenantThresholds (AVX types.py, commit fa4fb46):
      coolant_temp_p0_c = 125.0 °C
      oil_temp_p0_c     = 150.0 °C
      ABS off while moving → P0 (stop driving)

    Assertions reference _COOLANT_TEMP_P0_C and _OIL_TEMP_P0_C — never raw
    literals.
    """

    def test_planner_module_available(self) -> None:
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )

    def test_max_coolant_temp_below_p0(self) -> None:
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )
        max_c = _planner.MAX_COOLANT_TEMP_C  # type: ignore[union-attr]
        assert max_c < _COOLANT_TEMP_P0_C, (
            f"planner.MAX_COOLANT_TEMP_C = {max_c} °C ≥ AVX P0 threshold "
            f"{_COOLANT_TEMP_P0_C} °C "
            f"(TenantThresholds.coolant_temp_p0_c, AVX commit {_AVX_COMMIT})."
        )

    def test_max_oil_temp_below_p0(self) -> None:
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )
        max_o = _planner.MAX_OIL_TEMP_C  # type: ignore[union-attr]
        assert max_o < _OIL_TEMP_P0_C, (
            f"planner.MAX_OIL_TEMP_C = {max_o} °C ≥ AVX P0 threshold "
            f"{_OIL_TEMP_P0_C} °C "
            f"(TenantThresholds.oil_temp_p0_c, AVX commit {_AVX_COMMIT})."
        )

    def test_max_coolant_temp_below_p1(self) -> None:
        """Planned coolant must stay below the P1 band floor (115 °C).

        The predictive escalator (classifier.py:276-290, AVX commit fa4fb46) is
        live for Meridian tenants (seed-meridian-fleet.py:130,
        seed-personas.py:169: predictiveMaintenanceWeight=escalator-one-tier).
        It raises P1 one tier to P0 (stop-driving) when a high-risk predictive
        signal is present.  A planned coolant of 120 °C sits in the P1 band
        (115–125 °C) and would trigger a stop-driving directive under a concurrent
        predictive signal.  The planner must keep MAX_COOLANT_TEMP_C < 115 °C.

        Mutation check: a stub with MAX_COOLANT_TEMP_C = 120.0 fails here
        (120.0 ≥ _COOLANT_TEMP_P1_C = 115.0).
        Fixers' stub: MAX_COOLANT_TEMP_C = 110.0 passes (110.0 < 115.0).
        """
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )
        max_c = _planner.MAX_COOLANT_TEMP_C  # type: ignore[union-attr]
        assert max_c < _COOLANT_TEMP_P1_C, (
            f"planner.MAX_COOLANT_TEMP_C = {max_c} °C ≥ AVX P1 band floor "
            f"{_COOLANT_TEMP_P1_C} °C "
            f"(TenantThresholds.coolant_temp_p1_c, types.py:66, AVX commit {_AVX_COMMIT}).\n"
            "The predictive escalator (classifier.py:276-290) raises P1 to P0 for "
            "Meridian tenants.  A planned 120 °C coolant is P1 and becomes stop-driving "
            "under a high-risk predictive signal."
        )

    def test_max_oil_temp_below_p1(self) -> None:
        """Planned oil must stay below the P1 band floor (140 °C).

        Matching rationale to test_max_coolant_temp_below_p1: the predictive
        escalator raises P1 to P0 for Meridian tenants.  Oil at 145 °C sits in
        the P1 band (140–150 °C) and would trigger stop-driving.

        Mutation check: a stub with MAX_OIL_TEMP_C = 145.0 fails here
        (145.0 ≥ _OIL_TEMP_P1_C = 140.0).
        Fixers' stub: MAX_OIL_TEMP_C = 130.0 passes (130.0 < 140.0).
        """
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )
        max_o = _planner.MAX_OIL_TEMP_C  # type: ignore[union-attr]
        assert max_o < _OIL_TEMP_P1_C, (
            f"planner.MAX_OIL_TEMP_C = {max_o} °C ≥ AVX P1 band floor "
            f"{_OIL_TEMP_P1_C} °C "
            f"(TenantThresholds.oil_temp_p1_c, types.py:76, AVX commit {_AVX_COMMIT}).\n"
            "The predictive escalator (classifier.py:276-290) raises P1 to P0 for "
            "Meridian tenants.  A planned 145 °C oil is P1 and becomes stop-driving "
            "under a high-risk predictive signal."
        )

    def test_abs_not_disabled_while_moving(self) -> None:
        """Planner telemetry envelope must not set abs_status_ok=False."""
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )
        envelope = _planner.get_telemetry_envelope()  # type: ignore[union-attr]
        assert envelope.get("abs_status_ok") is not False, (
            "Planner telemetry envelope has abs_status_ok=False. "
            "ABS disabled while moving is an AVX P0 signal (stop driving). "
            "The envelope must omit abs_status_ok or set it True."
        )


class TestPlannedValuesPerDutyCycleFleetType:
    """W3 fix: build_plan() output must satisfy safety invariants for every fleet type.

    The pre-existing tests checked module constants (MIN_BATTERY_SOC_PCT, etc.)
    rather than calling build_plan() for each fleet type.  A stub that ignores
    those constants would pass every prior test.  This class calls build_plan()
    for each of the four duty-cycle fleet types and asserts the actual planned
    values.

    Duty-cycle fleet types (spec D9/D10, tasks 4.1/6.2):
      demo-lastmile-delivery, demo-field-service,
      demo-city-public, demo-rental-carshare

    Assertions per fleet type:
      min_battery_soc_pct  ≥ 15 % (spec 1.7 item 2; floor = P0 + 10 pt margin)
      max_coolant_temp_c   < 125 °C (TenantThresholds.coolant_temp_p0_c, fa4fb46)
      max_oil_temp_c       < 150 °C (TenantThresholds.oil_temp_p0_c, fa4fb46)
      "C1234" not in scenarios  (C1234 is P0 — Brake system fault)
      safety_rate          == duty-cycle table rate for the fleet type (task 4.1)
    """

    def test_planner_module_available(self) -> None:
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )

    @pytest.mark.parametrize("fleet_type", _DUTY_CYCLE_FLEET_TYPES)
    def test_min_soc_per_fleet_type(self, fleet_type: str) -> None:
        """Planned min SoC ≥ _PLANNER_MIN_SOC_PCT for every fleet type.

        Mutation caught: a build_plan() stub that ignores MIN_BATTERY_SOC_PCT
        and returns min_battery_soc_pct = _BATTERY_SOC_P0_PCT (5.0 %) fails
        here because 5.0 < 15.0 (the P0 threshold + 10 pt margin).
        """
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )
        plan = _planner.build_plan(  # type: ignore[union-attr]
            vehicle_id=f"TEST-{fleet_type.upper().replace('-', '')[:12]}-001",
            fleet_type=fleet_type,
        )
        min_soc = plan.get("min_battery_soc_pct")
        assert min_soc is not None, (
            f"build_plan(fleet_type={fleet_type!r}) has no 'min_battery_soc_pct' key: "
            f"{sorted(plan)!r}."
        )
        floor = _BATTERY_SOC_P0_PCT + _SOC_P0_SAFETY_MARGIN_PTS
        assert min_soc >= floor, (
            f"build_plan(fleet_type={fleet_type!r})['min_battery_soc_pct'] = {min_soc} % "
            f"is within {_SOC_P0_SAFETY_MARGIN_PTS} pts of the AVX P0 threshold "
            f"({_BATTERY_SOC_P0_PCT} %; TenantThresholds.battery_soc_p0_pct, "
            f"AVX commit {_AVX_COMMIT}). Required floor: {floor} %."
        )
        assert min_soc >= _PLANNER_MIN_SOC_PCT, (
            f"build_plan(fleet_type={fleet_type!r})['min_battery_soc_pct'] = {min_soc} % "
            f"< spec minimum {_PLANNER_MIN_SOC_PCT} % (spec 1.7 item 2)."
        )

    @pytest.mark.parametrize("fleet_type", _DUTY_CYCLE_FLEET_TYPES)
    def test_max_coolant_per_fleet_type(self, fleet_type: str) -> None:
        """Planned max coolant < _COOLANT_TEMP_P0_C for every fleet type."""
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )
        plan = _planner.build_plan(  # type: ignore[union-attr]
            vehicle_id=f"TEST-{fleet_type.upper().replace('-', '')[:12]}-001",
            fleet_type=fleet_type,
        )
        max_c = plan.get("max_coolant_temp_c")
        assert max_c is not None, (
            f"build_plan(fleet_type={fleet_type!r}) has no 'max_coolant_temp_c' key: "
            f"{sorted(plan)!r}."
        )
        assert max_c < _COOLANT_TEMP_P0_C, (
            f"build_plan(fleet_type={fleet_type!r})['max_coolant_temp_c'] = {max_c} °C "
            f"≥ AVX P0 threshold {_COOLANT_TEMP_P0_C} °C "
            f"(TenantThresholds.coolant_temp_p0_c, AVX commit {_AVX_COMMIT})."
        )

    @pytest.mark.parametrize("fleet_type", _DUTY_CYCLE_FLEET_TYPES)
    def test_max_oil_per_fleet_type(self, fleet_type: str) -> None:
        """Planned max oil temp < _OIL_TEMP_P0_C for every fleet type."""
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )
        plan = _planner.build_plan(  # type: ignore[union-attr]
            vehicle_id=f"TEST-{fleet_type.upper().replace('-', '')[:12]}-001",
            fleet_type=fleet_type,
        )
        max_o = plan.get("max_oil_temp_c")
        assert max_o is not None, (
            f"build_plan(fleet_type={fleet_type!r}) has no 'max_oil_temp_c' key: "
            f"{sorted(plan)!r}."
        )
        assert max_o < _OIL_TEMP_P0_C, (
            f"build_plan(fleet_type={fleet_type!r})['max_oil_temp_c'] = {max_o} °C "
            f"≥ AVX P0 threshold {_OIL_TEMP_P0_C} °C "
            f"(TenantThresholds.oil_temp_p0_c, AVX commit {_AVX_COMMIT})."
        )

    @pytest.mark.parametrize("fleet_type", _DUTY_CYCLE_FLEET_TYPES)
    def test_max_coolant_below_p1_per_fleet_type(self, fleet_type: str) -> None:
        """Planned max coolant must stay below the P1 band floor (115 °C) per fleet type.

        The predictive escalator (classifier.py:276-290, AVX commit fa4fb46) is live
        for Meridian tenants (seed-meridian-fleet.py:130, seed-personas.py:169).
        It raises P1 to P0 (stop-driving) under a high-risk predictive signal.
        Coolant in the P1 band (115–125 °C) would trigger stop-driving.

        Mutation check: a build_plan() stub returning max_coolant_temp_c=120.0 for
        any fleet type fails here (120.0 ≥ _COOLANT_TEMP_P1_C=115.0).
        Fixers' stub: max_coolant_temp_c=110.0 passes (110.0 < 115.0).
        """
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )
        plan = _planner.build_plan(  # type: ignore[union-attr]
            vehicle_id=f"TEST-{fleet_type.upper().replace('-', '')[:12]}-001",
            fleet_type=fleet_type,
        )
        max_c = plan.get("max_coolant_temp_c")
        assert max_c is not None, (
            f"build_plan(fleet_type={fleet_type!r}) has no 'max_coolant_temp_c' key: "
            f"{sorted(plan)!r}."
        )
        assert max_c < _COOLANT_TEMP_P1_C, (
            f"build_plan(fleet_type={fleet_type!r})['max_coolant_temp_c'] = {max_c} °C "
            f"≥ AVX P1 band floor {_COOLANT_TEMP_P1_C} °C "
            f"(TenantThresholds.coolant_temp_p1_c, types.py:66, AVX commit {_AVX_COMMIT}).\n"
            "Predictive escalator (classifier.py:276-290) raises P1 to P0 for Meridian "
            "tenants; a planned 120 °C coolant is P1 and becomes stop-driving."
        )

    @pytest.mark.parametrize("fleet_type", _DUTY_CYCLE_FLEET_TYPES)
    def test_max_oil_below_p1_per_fleet_type(self, fleet_type: str) -> None:
        """Planned max oil must stay below the P1 band floor (140 °C) per fleet type.

        Matching rationale to test_max_coolant_below_p1_per_fleet_type.
        Oil in the P1 band (140–150 °C) escalates to stop-driving.

        Mutation check: a build_plan() stub returning max_oil_temp_c=145.0 for any
        fleet type fails here (145.0 ≥ _OIL_TEMP_P1_C=140.0).
        Fixers' stub: max_oil_temp_c=130.0 passes (130.0 < 140.0).
        """
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )
        plan = _planner.build_plan(  # type: ignore[union-attr]
            vehicle_id=f"TEST-{fleet_type.upper().replace('-', '')[:12]}-001",
            fleet_type=fleet_type,
        )
        max_o = plan.get("max_oil_temp_c")
        assert max_o is not None, (
            f"build_plan(fleet_type={fleet_type!r}) has no 'max_oil_temp_c' key: "
            f"{sorted(plan)!r}."
        )
        assert max_o < _OIL_TEMP_P1_C, (
            f"build_plan(fleet_type={fleet_type!r})['max_oil_temp_c'] = {max_o} °C "
            f"≥ AVX P1 band floor {_OIL_TEMP_P1_C} °C "
            f"(TenantThresholds.oil_temp_p1_c, types.py:76, AVX commit {_AVX_COMMIT}).\n"
            "Predictive escalator (classifier.py:276-290) raises P1 to P0 for Meridian "
            "tenants; a planned 145 °C oil is P1 and becomes stop-driving."
        )

    @pytest.mark.parametrize("fleet_type", _DUTY_CYCLE_FLEET_TYPES)
    def test_scenarios_exclude_c1234_per_fleet_type(self, fleet_type: str) -> None:
        """C1234 (Brake system fault, P0) must not appear in any planned scenario list."""
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )
        plan = _planner.build_plan(  # type: ignore[union-attr]
            vehicle_id=f"TEST-{fleet_type.upper().replace('-', '')[:12]}-001",
            fleet_type=fleet_type,
        )
        scenarios = plan.get("scenarios", [])
        assert "C1234" not in scenarios, (
            f"build_plan(fleet_type={fleet_type!r})['scenarios'] contains 'C1234': "
            f"{scenarios!r}.\n"
            "C1234 (Brake system fault) is P0 in the pinned AVX severity table — "
            "enabling it in a scheduled run triggers a stop-driving directive."
        )

    @pytest.mark.parametrize("fleet_type", _DUTY_CYCLE_FLEET_TYPES)
    def test_safety_rate_matches_duty_cycle_table(self, fleet_type: str) -> None:
        """Planned safety_rate must equal the rate in the duty-cycle table for the fleet type.

        The duty-cycle table (task 4.1) is the single source of truth for per-fleet
        safety-event rates.  A planner stub that uses a single hard-coded rate for all
        fleet types will fail for every fleet type where the table's rate differs.
        """
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )
        table = _load_duty_cycle_table()
        assert fleet_type in table, (
            f"Fleet type {fleet_type!r} not found in duty-cycle table "
            f"at {_DUTY_CYCLE_YAML!r}. Expected keys: {sorted(table)!r}. "
            f"Table is created by {_DUTY_CYCLE_TASK}."
        )
        row = table[fleet_type]
        assert "safety_event_rate" in row, (
            f"Duty-cycle table row for {fleet_type!r} has no 'safety_event_rate' key: "
            f"{sorted(row)!r}. Table is created by {_DUTY_CYCLE_TASK}."
        )
        expected_rate = row["safety_event_rate"]
        plan = _planner.build_plan(  # type: ignore[union-attr]
            vehicle_id=f"TEST-{fleet_type.upper().replace('-', '')[:12]}-001",
            fleet_type=fleet_type,
        )
        actual_rate = plan.get("safety_rate")
        assert actual_rate is not None, (
            f"build_plan(fleet_type={fleet_type!r}) has no 'safety_rate' key: "
            f"{sorted(plan)!r}."
        )
        assert actual_rate == expected_rate, (
            f"build_plan(fleet_type={fleet_type!r})['safety_rate'] = {actual_rate!r} "
            f"!= duty-cycle table rate {expected_rate!r} for fleet type {fleet_type!r}. "
            "Each planned run must pass its fleet type's rate from the duty-cycle table "
            "(spec D10, task 6.2)."
        )


class TestFaultAllowlistGradesP2OrLower:
    """Fault allowlist codes must grade P2 or lower in the pinned YAML.

    AVX _escalate_one_tier (lambdas/triage-classifier/classifier.py, AVX
    commit fa4fb46):
      :54  — definition: Level(max(int(Level.P0), int(level) - 1))
      :276 — predictive escalator: raises primary_level one tier when
             predictive_weight == "escalator-one-tier" and a high-risk
             predictive signal exists.  Live for Meridian tenants:
             seed-meridian-fleet.py:130 and seed-personas.py:169 set
             predictiveMaintenanceWeight to "escalator-one-tier".
      :255 — recall escalator: escalates when a recall overlaps a non-DTC
             contribution whose extra dict carries a "system" key.  At
             fa4fb46 this path cannot fire: telemetry ReasonFragments set
             extra={"threshold": threshold} only (classifier.py:145) and
             carry no "system" key, so other_implicated_systems is always
             empty (lines 250-253).  If a future AVX commit makes the path
             reachable, both escalators run in sequence (lines 255-273 then
             276-290); a P2 contribution could reach P0 via P2→P1→P0, and
             the bound here would need to tighten to P3.

    The predictive escalator raises a P1 code to P0 (stop-driving).  A P1
    code on the allowlist can therefore still produce a stop-driving directive
    on a demo driver's phone.  Requiring P2 or lower closes this gap.

    "P2 or lower" means the (severity, safe_to_drive) pair maps to P2 or P3
    — i.e. not P0 and not P1 — using the same grade table as the pinned YAML
    header (AVX commit fa4fb46, dtc_severity.pinned.yaml).

    Grade P1 pairs that must not appear in the allowlist:
      (critical, limited), (critical, yes)
      (high, limited),     (high, yes)
      (moderate, no)
    """

    def test_planner_module_available(self) -> None:
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )

    def test_allowlist_codes_grade_p2_or_lower(self) -> None:
        """Every code in FAULT_ALLOWLIST must grade P2 or lower in the pinned YAML.

        Mutation caught: adding P0300 (high + limited → P1) to FAULT_ALLOWLIST
        fails here, because _SEVERITY_TO_LEVEL[("high", "limited")] == 1.
        """
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )
        with open(_PINNED_YAML, encoding="utf-8") as fh:
            yaml_table = yaml.safe_load(fh)

        violations: list[tuple[str, str, str, int]] = []
        for code in _planner.FAULT_ALLOWLIST:  # type: ignore[union-attr]
            if code not in yaml_table:
                # Unknown codes default to (moderate, yes) → P2; not a violation.
                continue
            attrs = yaml_table[code]
            if not isinstance(attrs, dict):
                continue
            severity = attrs.get("severity", "moderate")
            safe_to_drive = str(attrs.get("safe_to_drive", "yes"))
            level = _SEVERITY_TO_LEVEL.get((severity, safe_to_drive), 2)
            if level <= 1:  # P0 or P1
                violations.append((code, severity, safe_to_drive, level))

        assert not violations, (
            "planner.FAULT_ALLOWLIST contains code(s) that grade P1 or P0 in the "
            "pinned YAML.\n"
            "AVX _escalate_one_tier (classifier.py:54, fa4fb46) raises P1 to P0 when\n"
            "a vehicle has an open recall on a system its telemetry also implicates,\n"
            "or a high-risk predictive signal.  Allowlist codes must grade P2 or lower.\n"
            f"Pinned YAML: {_PINNED_YAML!r} (AVX commit {_AVX_COMMIT})\n"
            "Violations (code, severity, safe_to_drive → level):\n"
            + "\n".join(
                f"  {code!r}: ({sev!r}, {std!r}) → P{lvl}"
                for code, sev, std, lvl in violations
            )
        )


class TestFaultAllowlistExcludesPlantedFamilies:
    """S1: The live fault allowlist must be disjoint from stage D's planted code families.

    Owning tasks: cms-adp-convergence-stage2 task 1.9 (record families) and
    task 6.4 (consume them).
    """

    def test_planted_families_list_recorded(self) -> None:
        """planner.PLANTED_FAMILY_PREFIXES must equal the pinned fixture."""
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )
        with open(_PLANTED_JSON, encoding="utf-8") as fh:
            fixture = json.load(fh)
        expected = tuple(fixture["families"])
        assert _planner.PLANTED_FAMILY_PREFIXES == expected, (  # type: ignore[union-attr]
            f"planner.PLANTED_FAMILY_PREFIXES {_planner.PLANTED_FAMILY_PREFIXES!r}\n"  # type: ignore[union-attr]
            f"!= pinned fixture families {expected!r}.\n"
            f"Fixture: {_PLANTED_JSON!r} (commit {fixture['commit']!r})\n"
            f"Source:  {fixture['source_path']!r}"
        )

    def test_fixture_matches_adp_git(self) -> None:
        """Pinned fixture must equal PLANTED_CODE_FAMILIES from ADP git show main."""
        if not os.path.isdir(_ADP_REPO):
            pytest.skip(
                f"ADP repo not found at {_ADP_REPO!r} "
                "(set ADP_REPO_ROOT env var to override)"
            )
        result = subprocess.run(
            ["git", "-C", _ADP_REPO, "show", f"main:{_PLANTS_PY_PATH}"],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            pytest.skip(
                f"git show main:{_PLANTS_PY_PATH} failed in {_ADP_REPO!r}: "
                f"{result.stderr.strip()!r}"
            )
        tree = ast.parse(result.stdout)
        git_families: list[str] | None = None
        for node in ast.walk(tree):
            if isinstance(node, ast.AnnAssign):
                if (
                    isinstance(node.target, ast.Name)
                    and node.target.id == "PLANTED_CODE_FAMILIES"
                    and node.value is not None
                ):
                    git_families = ast.literal_eval(node.value)
                    break
        assert git_families is not None, (
            f"PLANTED_CODE_FAMILIES not found in {_ADP_REPO!r}:{_PLANTS_PY_PATH}"
        )
        with open(_PLANTED_JSON, encoding="utf-8") as fh:
            fixture = json.load(fh)
        assert git_families == fixture["families"], (
            f"git show main:{_PLANTS_PY_PATH} gives {git_families!r}\n"
            f"but pinned fixture has {fixture['families']!r}.\n"
            f"Update the fixture at {_PLANTED_JSON!r}."
        )

    def test_allowlist_disjoint_from_planted_families(self) -> None:
        """No planted code family may appear in the planner's fault allowlist."""
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )
        prefixes = set(_planner.PLANTED_FAMILY_PREFIXES)  # type: ignore[union-attr]
        violations = [
            code for code in _planner.FAULT_ALLOWLIST  # type: ignore[union-attr]
            if code[:4] in prefixes
        ]
        assert not violations, (
            f"planner.FAULT_ALLOWLIST contains code(s) whose first 4 chars "
            f"match a planted family prefix: {violations!r}.\n"
            f"Planted prefixes: {sorted(prefixes)!r}\n"
            "A simulated fault from a planted family corrupts the FI evaluation "
            "answer key (S1 disjointness requirement)."
        )

    def test_p0_excluded_codes_matches_pinned_yaml(self) -> None:
        """planner.P0_EXCLUDED_CODES must equal the P0 set from the pinned YAML."""
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )
        assert _planner.P0_EXCLUDED_CODES == _P0_CODES_FROM_PINNED, (  # type: ignore[union-attr]
            f"planner.P0_EXCLUDED_CODES {sorted(_planner.P0_EXCLUDED_CODES)!r}\n"  # type: ignore[union-attr]
            f"!= P0 codes from pinned fixture {sorted(_P0_CODES_FROM_PINNED)!r}\n"
            f"(AVX commit {_AVX_COMMIT}, {_PINNED_YAML!r}).\n"
            "P0_EXCLUDED_CODES must stay in sync with the pinned YAML."
        )

    def test_planner_digest_matches_duty_cycle_file(self) -> None:
        """planner.DUTY_CYCLE_SHA256 must match the actual duty-cycle file."""
        assert _PLANNER_AVAILABLE, (
            f"live_tier.planner module missing — {_PLANNER_TASK}"
        )
        with open(_DUTY_CYCLE_YAML, "rb") as fh:
            actual = hashlib.sha256(fh.read()).hexdigest()
        assert _planner.DUTY_CYCLE_SHA256 == actual, (  # type: ignore[union-attr]
            f"planner.DUTY_CYCLE_SHA256 = {_planner.DUTY_CYCLE_SHA256!r}\n"  # type: ignore[union-attr]
            f"actual file digest           = {actual!r}\n"
            f"File: {_DUTY_CYCLE_YAML!r}\n"
            "Update DUTY_CYCLE_SHA256 in planner.py after changing duty_cycle.yaml."
        )



class TestDutyCycleJsonFallback:
    """B-C4: load_duty_cycle() must work without PyYAML when duty_cycle.json exists.

    The Lambda runtime has no PyYAML. The asset bundler writes duty_cycle.json
    beside planner.py. load_duty_cycle() must read it, reject it when the
    embedded _source_sha256 doesn't match, and never import yaml on that path.

    S-L4: tests monkeypatch planner._HERE to tmp_path so duty_cycle.json is
    written there, never into the source tree.

    Mutation caught: a planner that always imports yaml before checking for the
    JSON file raises ModuleNotFoundError in the test (yaml = None), so it fails.
    A JSON loader that ignores the _source_sha256 check accepts a corrupted JSON,
    but a different sha256 makes the assertion fire.
    """

    def _build_json_bytes(self) -> bytes:
        """Build the JSON sidecar from the real YAML (the bundler's output format)."""
        import hashlib as _hl
        import json as _js
        with open(_DUTY_CYCLE_YAML, "rb") as fh:
            raw = fh.read()
        sha = _hl.sha256(raw).hexdigest()
        with open(_DUTY_CYCLE_YAML, encoding="utf-8") as fh:
            table = yaml.safe_load(fh)
        return _js.dumps({"_source_sha256": sha, "table": table},
                         separators=(",", ":")).encode()

    def test_load_duty_cycle_uses_json_when_yaml_unimportable(self, monkeypatch, tmp_path) -> None:
        """load_duty_cycle() returns the correct table using the JSON sidecar
        even when yaml is blocked (simulates the Lambda runtime).

        Monkeypatches _planner._HERE to tmp_path so the sidecar is written there,
        never into the source tree (S-L4).

        Mutation caught: if load_duty_cycle() imports yaml before checking for
        the JSON, it raises ModuleNotFoundError with yaml=None and the test fails.
        """
        assert _PLANNER_AVAILABLE, f"live_tier.planner missing \u2014 {_PLANNER_TASK}"

        # Load expected table BEFORE blocking yaml
        with open(_DUTY_CYCLE_YAML, encoding="utf-8") as fh:
            expected_table = yaml.safe_load(fh)

        # Redirect _HERE to tmp_path so duty_cycle.json is found there, not in the source tree
        monkeypatch.setattr(_planner, "_HERE", str(tmp_path))  # type: ignore[union-attr]
        json_path = os.path.join(str(tmp_path), "duty_cycle.json")

        # Write the JSON sidecar to tmp_path
        with open(json_path, "wb") as fh:
            fh.write(self._build_json_bytes())

        # Block yaml import (simulates the Lambda runtime)
        monkeypatch.setitem(sys.modules, "yaml", None)

        # Reset the module-level cache so load_duty_cycle() actually reads the file
        monkeypatch.setattr(_planner, "_DUTY_CYCLE_CACHE", None)  # type: ignore[union-attr]

        result = _planner.load_duty_cycle()  # type: ignore[union-attr]

        # Verify the fleet rows are intact
        for fleet in _DUTY_CYCLE_FLEET_TYPES:
            assert fleet in result, (
                f"JSON sidecar table missing fleet {fleet!r}"
            )
        assert result["demo-lastmile-delivery"] == expected_table["demo-lastmile-delivery"], (
            "Table from JSON sidecar does not match YAML source"
        )

    def test_load_duty_cycle_json_rejected_on_sha256_mismatch(self, monkeypatch, tmp_path) -> None:
        """A JSON sidecar with a wrong _source_sha256 raises ValueError.

        Monkeypatches _planner._HERE to tmp_path so the sidecar is written there,
        never into the source tree (S-L4).

        Mutation caught: a loader that skips the sha256 check accepts a corrupted
        JSON and the ValueError assertion fails.
        """
        assert _PLANNER_AVAILABLE, f"live_tier.planner missing \u2014 {_PLANNER_TASK}"

        # Redirect _HERE to tmp_path
        monkeypatch.setattr(_planner, "_HERE", str(tmp_path))  # type: ignore[union-attr]
        json_path = os.path.join(str(tmp_path), "duty_cycle.json")

        import json as _js
        bad_json = _js.dumps(
            {"_source_sha256": "badbadbadbad" + "0" * 52, "table": {}},
            separators=(",", ":"),
        ).encode()
        with open(json_path, "wb") as fh:
            fh.write(bad_json)

        monkeypatch.setattr(_planner, "_DUTY_CYCLE_CACHE", None)  # type: ignore[union-attr]

        with pytest.raises(ValueError, match="_source_sha256"):
            _planner.load_duty_cycle()  # type: ignore[union-attr]

    def test_explicit_path_takes_priority_over_json_sidecar(self, monkeypatch, tmp_path) -> None:
        """S-L4: load_duty_cycle(explicit_path) skips the JSON sidecar.

        On unchanged code: duty_cycle.json (even with a wrong sha256) is tried
        first because path is ignored — ValueError is raised before the explicit
        path is reached, so the test fails (it expected no exception).
        Fix: wrap the JSON fast-path with 'if not path:' so an explicit path
        short-circuits straight to the YAML candidates.

        Mutation caught: removing 'if not path:' lets the JSON sidecar raise
        ValueError again, and the pytest.raises context fails.
        """
        assert _PLANNER_AVAILABLE, f"live_tier.planner missing — {_PLANNER_TASK}"

        # Redirect _HERE to tmp_path and write a JSON sidecar with a wrong sha256
        # so it would raise ValueError if the fast-path is taken.
        monkeypatch.setattr(_planner, "_HERE", str(tmp_path))  # type: ignore[union-attr]
        import json as _js
        bad_sidecar = _js.dumps(
            {"_source_sha256": "badbadbadbad" + "0" * 52, "table": {}},
            separators=(",", ":"),
        ).encode()
        with open(os.path.join(str(tmp_path), "duty_cycle.json"), "wb") as fh:
            fh.write(bad_sidecar)

        monkeypatch.setattr(_planner, "_DUTY_CYCLE_CACHE", None)  # type: ignore[union-attr]

        # load_duty_cycle(explicit_path) must skip the sidecar and use the real YAML.
        # On unchanged code this raises ValueError (sidecar sha256 mismatch).
        result = _planner.load_duty_cycle(_DUTY_CYCLE_YAML)  # type: ignore[union-attr]

        for fleet in _DUTY_CYCLE_FLEET_TYPES:
            assert fleet in result, (
                f"load_duty_cycle(explicit_path) must return explicit path's table; "
                f"fleet {fleet!r} not found — possibly the bad JSON sidecar raised "
                f"ValueError before the explicit path was reached (S-L4 not fixed)"
            )
