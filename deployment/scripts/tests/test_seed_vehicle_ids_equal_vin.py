# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Red tests: every vehicle-table row each seed writes must have vehicleId == vin.

Fails against today's code because the seeds use VEH-* ids as vehicleId
rather than the VIN. See spec cms-wt-vehicleid-vin-cutover/.kiro/specs/
2026-10-28-vehicleid-equals-vin/ T1.3 (C1).

Each section imports one seed, exercises its row-building code via a
recording fake that never reaches AWS, then asserts vehicleId == vin on
every row written.
"""
from __future__ import annotations

import importlib
import os
import re
import sys
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

# VIN alphabet: 17 uppercase alphanumeric chars excluding I, O, Q (per WMI standard).
_VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")


def _check_vin_shape(vin: str) -> bool:
    """Return True if vin is a valid 17-char VIN-alphabet string."""
    return bool(_VIN_RE.match(vin))


# ---------------------------------------------------------------------------
# Safety fixture: strip AWS_* env vars so fakes can never reach live AWS
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _no_aws(monkeypatch):
    for key in list(os.environ):
        if key.startswith("AWS_"):
            monkeypatch.delenv(key, raising=False)


# ===========================================================================
# seed_driver_users.py  --demo-personas
#
# Tests:
#   1. vehicle rows (create=True personas) have vehicleId == vin
#   2. driver rows have assignedVehicleId == vin
#   3. Cognito _build_demo_attrs custom:vehicleId == vin
# ===========================================================================

# seed_driver_users.py is publish-excluded (a customer-tenant script), so it is absent on the
# public mirror; the tests that need it skip there (issue 2026-12-09-mirror-seed-test-imports).
try:
    import seed_driver_users  # noqa: E402
except ModuleNotFoundError as _exc:
    if _exc.name != "seed_driver_users":
        raise
    seed_driver_users = None
_NEEDS_SEED_DRIVER_USERS = pytest.mark.skipif(
    seed_driver_users is None, reason="seed_driver_users.py is not published (public mirror)")


class _FakeVehiclesTable:
    """Records put_item / update_item; get_item returns absent (row missing)."""

    def __init__(self):
        self.puts: list[dict] = []
        self.updates: list[dict] = []

    def get_item(self, **_kw):
        return {}  # "Item" absent → creates row

    def put_item(self, Item, **_kw):
        self.puts.append(Item)

    def update_item(self, **kw):
        self.updates.append(kw)


class _FakeDriversTable:
    def __init__(self):
        self.puts: list[dict] = []

    def put_item(self, Item, **_kw):
        self.puts.append(Item)


_NOW = "2026-10-28T00:00:00+00:00"


@_NEEDS_SEED_DRIVER_USERS
def test_driver_seed_vehicle_rows_vehicleid_equals_vin():
    """Every create=True vehicle row written by seed_driver_users has vehicleId == vin."""
    bad = []
    for p in seed_driver_users.DEMO_PERSONAS:
        if not p.get("vehicle", {}).get("create"):
            continue
        table = _FakeVehiclesTable()
        seed_driver_users._put_demo_vehicle_row(table, p, _NOW, dry_run=False)
        for row in table.puts:
            vid = row["vehicleId"]
            vin = row.get("vin", "<no vin in seed>")
            if vid != vin:
                bad.append(
                    f"seed_driver_users [{vid}]: vehicleId={vid!r} != vin={vin!r}"
                )
    assert not bad, "\n".join(bad)


@_NEEDS_SEED_DRIVER_USERS
def test_driver_seed_driver_rows_assigned_vehicle_id_equals_vin():
    """Driver rows written by seed_driver_users carry assignedVehicleId == vin."""
    bad = []
    for p in seed_driver_users.DEMO_PERSONAS:
        table = _FakeDriversTable()
        seed_driver_users._put_demo_driver_row(table, p, _NOW, dry_run=False)
        for row in table.puts:
            avid = row["assignedVehicleId"]
            expected = p.get("vehicle", {}).get("vin", "<no vin in seed>")
            if avid != expected:
                bad.append(
                    f"seed_driver_users [{p['vehicle']['vehicleId']}]: "
                    f"driver assignedVehicleId={avid!r} != vin={expected!r}"
                )
    assert not bad, "\n".join(bad)


@_NEEDS_SEED_DRIVER_USERS
def test_driver_seed_cognito_vehicleid_attr_equals_vin():
    """Cognito custom:vehicleId for each demo persona must equal the vehicle's VIN."""
    bad = []
    for p in seed_driver_users.DEMO_PERSONAS:
        attrs = seed_driver_users._build_demo_attrs(p)
        cog_vid = next(
            (a["Value"] for a in attrs if a["Name"] == "custom:vehicleId"), None
        )
        if cog_vid is None:
            continue
        expected = p.get("vehicle", {}).get("vin", "<no vin in seed>")
        if cog_vid != expected:
            bad.append(
                f"seed_driver_users [{p['vehicle']['vehicleId']}]: "
                f"Cognito custom:vehicleId={cog_vid!r} != vin={expected!r}"
            )
    assert not bad, "\n".join(bad)


# ===========================================================================
# seed_demo_population.py
#
# Module creates boto3 session at top level; load with a patched boto3.
# Test: all 79 vehicle rows (_new_onboard_vehicles + _new_mistral_vehicles)
# have vehicleId == vin.
# ===========================================================================


def _load_mod_pop() -> Any:
    """Import seed_demo_population with module-level AWS calls stubbed."""
    mock_boto3 = MagicMock()
    mock_resource = MagicMock()
    mock_boto3.Session.return_value.resource.return_value = mock_resource
    mock_resource.Table.return_value = MagicMock()
    with patch.dict("sys.modules", {"boto3": mock_boto3}):
        if "seed_demo_population" in sys.modules:
            del sys.modules["seed_demo_population"]
        return importlib.import_module("seed_demo_population")


@pytest.fixture(scope="module")
def pop():
    return _load_mod_pop()


def test_demo_population_all_vehicle_rows_vehicleid_equals_vin(pop):
    """Every vehicle row seed_demo_population would write has vehicleId == vin."""
    vehicles = pop._new_onboard_vehicles(69) + pop._new_mistral_vehicles(10)
    bad = [
        f"seed_demo_population [{v['vehicleId']}]: "
        f"vehicleId={v['vehicleId']!r} != vin={v.get('vin', '<no vin>')!r}"
        for v in vehicles
        if v["vehicleId"] != v.get("vin", "<no vin>")
    ]
    # Truncate to first 3 so the output is readable; count is in the summary.
    summary = "\n".join(bad[:3])
    if len(bad) > 3:
        summary += f"\n... ({len(bad) - 3} more)"
    assert not bad, summary


# ===========================================================================
# seed_public_demo_fleet.py
#
# vehicle_items() is a pure function; no boto3 at module level.
# Test: all 5 VEH-DEMO-PUB-* rows have vehicleId == vin.
# ===========================================================================

import seed_public_demo_fleet as _spdf  # noqa: E402


def test_public_demo_fleet_vehicle_rows_vehicleid_equals_vin():
    """Every vehicle row seed_public_demo_fleet would write has vehicleId == vin."""
    bad = [
        f"seed_public_demo_fleet [{v['vehicleId']}]: "
        f"vehicleId={v['vehicleId']!r} != vin={v.get('vin', '<no vin>')!r}"
        for v in _spdf.vehicle_items()
        if v["vehicleId"] != v.get("vin", "<no vin>")
    ]
    assert not bad, "\n".join(bad)


# ===========================================================================
# seed_meridian_fleet.py
#
# build_plan() → (fleets, vehicles, enrollments); 10 rows.
# gen_vehicle(seq, spec) → vehicleId=VEH-MRDN-{seq:04d}, vin=MRDN{seq:013d}.
# ===========================================================================


def _load_mod_mrdn():
    """Import seed_meridian_fleet with module-level boto3 stubbed."""
    mock_boto3 = MagicMock()
    mock_resource = MagicMock()
    mock_boto3.Session.return_value.resource.return_value = mock_resource
    mock_resource.Table.return_value = MagicMock()
    with patch.dict("sys.modules", {"boto3": mock_boto3}):
        if "seed_meridian_fleet" in sys.modules:
            del sys.modules["seed_meridian_fleet"]
        return importlib.import_module("seed_meridian_fleet")


@pytest.fixture(scope="module")
def mrdn():
    return _load_mod_mrdn()


def test_meridian_fleet_vehicle_rows_vehicleid_equals_vin(mrdn):
    """Every vehicle row seed_meridian_fleet would write has vehicleId == vin."""
    _, vehicles, _ = mrdn.build_plan()
    bad = [
        f"seed_meridian_fleet [{v['vehicleId']}]: "
        f"vehicleId={v['vehicleId']!r} != vin={v.get('vin', '<no vin>')!r}"
        for v in vehicles
        if v["vehicleId"] != v.get("vin", "<no vin>")
    ]
    assert not bad, "\n".join(bad)


# ===========================================================================
# seed_generic_fleets.py
#
# build_all_vehicles() → 18 rows (8 + 5 + 5 across three fleets).
# gen_vehicle(seq, fleet_id, plan) → vehicleId=vin=revin_map.new_vin_for_seed('gen', seq)
#   = MRDN{4_000_000+seq:013d} (distinct from csp/dem/5yj blocks).
# ===========================================================================


def _load_mod_gfx():
    """Import seed_generic_fleets with module-level boto3 stubbed; revin_map is pure."""
    mock_boto3 = MagicMock()
    mock_resource = MagicMock()
    mock_boto3.Session.return_value.resource.return_value = mock_resource
    mock_resource.Table.return_value = MagicMock()
    with patch.dict("sys.modules", {"boto3": mock_boto3}):
        if "seed_generic_fleets" in sys.modules:
            del sys.modules["seed_generic_fleets"]
        return importlib.import_module("seed_generic_fleets")


def _active_rows(mod):
    """One ACTIVE row per model the generic fleets use (build_all_vehicles takes them; retire spec D2)."""
    names = {mod.model_for(p["fuelType"], p["vehicleType"]) for p in mod.FLEET_VEHICLE_PLANS.values()}
    return {n: {"modelManifestName": n, "modelManifestVersion": "1", "status": "ACTIVE"} for n in names}


@pytest.fixture(scope="module")
def gfx():
    return _load_mod_gfx()


def test_generic_fleets_vehicle_rows_vehicleid_equals_vin(gfx):
    """Every vehicle row seed_generic_fleets would write has vehicleId == vin."""
    vehicles = gfx.build_all_vehicles(_active_rows(gfx))
    bad = [
        f"seed_generic_fleets [{v['vehicleId']}]: "
        f"vehicleId={v['vehicleId']!r} != vin={v.get('vin', '<no vin>')!r}"
        for v in vehicles
        if v["vehicleId"] != v.get("vin", "<no vin>")
    ]
    summary = "\n".join(bad[:3])
    if len(bad) > 3:
        summary += f"\n... ({len(bad) - 3} more)"
    assert not bad, summary


# ===========================================================================
# seed_engineering_fleets.py
#
# build_be6_vehicles() → 200 rows: vehicleId=VEH-BE6-{seq:04d},
#   vin=MA1BE6PRD{seq:08d} (17 chars).
# build_be07_vehicles() → 25 rows: vehicleId=VEH-BE07-{seq:04d},
#   vin=MA1BE7VAL{seq:08d} (17 chars).
# ===========================================================================


def _load_mod_eng():
    """Import seed_engineering_fleets with module-level boto3 stubbed."""
    mock_boto3 = MagicMock()
    mock_resource = MagicMock()
    mock_boto3.Session.return_value.resource.return_value = mock_resource
    mock_resource.Table.return_value = MagicMock()
    with patch.dict("sys.modules", {"boto3": mock_boto3}):
        if "seed_engineering_fleets" in sys.modules:
            del sys.modules["seed_engineering_fleets"]
        # Publish-excluded like seed_driver_users.py: absent on the public mirror.
        try:
            return importlib.import_module("seed_engineering_fleets")
        except ModuleNotFoundError as exc:
            if exc.name != "seed_engineering_fleets":
                raise
            pytest.skip("seed_engineering_fleets.py is not published (public mirror)")


@pytest.fixture(scope="module")
def eng():
    return _load_mod_eng()


def test_engineering_be6_vehicle_rows_vehicleid_equals_vin(eng):
    """Every BE6 vehicle row seed_engineering_fleets would write has vehicleId == vin."""
    vehicles = eng.build_be6_vehicles()
    bad = [
        f"seed_engineering_fleets BE6 [{v['vehicleId']}]: "
        f"vehicleId={v['vehicleId']!r} != vin={v.get('vin', '<no vin>')!r}"
        for v in vehicles
        if v["vehicleId"] != v.get("vin", "<no vin>")
    ]
    summary = "\n".join(bad[:3])
    if len(bad) > 3:
        summary += f"\n... ({len(bad) - 3} more)"
    assert not bad, summary


def test_engineering_be07_vehicle_rows_vehicleid_equals_vin(eng):
    """Every BE07 vehicle row seed_engineering_fleets would write has vehicleId == vin."""
    vehicles = eng.build_be07_vehicles()
    bad = [
        f"seed_engineering_fleets BE07 [{v['vehicleId']}]: "
        f"vehicleId={v['vehicleId']!r} != vin={v.get('vin', '<no vin>')!r}"
        for v in vehicles
        if v["vehicleId"] != v.get("vin", "<no vin>")
    ]
    assert not bad, "\n".join(bad[:3])


# ===========================================================================
# Cross-seed uniqueness: no two CMS seeds and no persona share a vehicleId.
#
# Warning 1 guard: seed_generic_fleets previously used the 'dem' VIN block,
# colliding with public-demo, persona, and migrated VEH-DEMO-* cars.  After
# moving to the 'gen' block (MRDN + 4_000_000+seq) no collision exists.
# ===========================================================================


def _persona_vehicle_ids() -> set[str]:
    """vehicleIds declared in DEMO_PERSONAS (all entries, create=True or False)."""
    return {
        p["vehicle"]["vehicleId"]
        for p in seed_driver_users.DEMO_PERSONAS
        if p.get("vehicle", {}).get("vehicleId")
    }


@_NEEDS_SEED_DRIVER_USERS
def test_no_two_cms_seeds_share_a_vehicleid(mrdn, gfx, pop, eng):
    """No two CMS seeds write the same vehicleId, and none collides with personas.

    Checks the four vehicle-writing seeds and all persona vehicleIds:
      seed_meridian_fleet   → 10 MRDN VINs (low block)
      seed_generic_fleets   → 18 VINs (gen/4M block)
      seed_demo_population  → 79 VINs (csp/1M block)
      seed_engineering_fleets → BE6+BE07 (MA1BE6/MA1BE7 prefix)
      seed_public_demo_fleet  → 5 VINs (dem/2M block, seqs 1-5)
      seed_driver_users personas → 3 VINs (2 create=True, 1 create=False)
    """
    _, mrdn_vehicles, _ = mrdn.build_plan()
    gen_vehicles = gfx.build_all_vehicles(_active_rows(gfx))
    pop_vehicles = pop._new_onboard_vehicles(69) + pop._new_mistral_vehicles(10)
    be6_vehicles = eng.build_be6_vehicles()
    be07_vehicles = eng.build_be07_vehicles()
    pub_vehicles = _spdf.vehicle_items()
    persona_ids = _persona_vehicle_ids()

    all_ids: list[tuple[str, str]] = []  # (vehicleId, source)
    for v in mrdn_vehicles:
        all_ids.append((v["vehicleId"], "seed_meridian_fleet"))
    for v in gen_vehicles:
        all_ids.append((v["vehicleId"], "seed_generic_fleets"))
    for v in pop_vehicles:
        all_ids.append((v["vehicleId"], "seed_demo_population"))
    for v in be6_vehicles:
        all_ids.append((v["vehicleId"], "seed_engineering_fleets BE6"))
    for v in be07_vehicles:
        all_ids.append((v["vehicleId"], "seed_engineering_fleets BE07"))
    for v in pub_vehicles:
        all_ids.append((v["vehicleId"], "seed_public_demo_fleet"))
    for pid in persona_ids:
        all_ids.append((pid, "seed_driver_users persona"))

    seen: dict[str, str] = {}
    collisions: list[str] = []
    for vid, source in all_ids:
        if vid in seen:
            collisions.append(f"{vid!r}: {seen[vid]} and {source}")
        else:
            seen[vid] = source
    assert not collisions, (
        f"{len(collisions)} vehicleId collision(s) across CMS seeds:\n"
        + "\n".join(collisions[:5])
        + (f"\n... ({len(collisions) - 5} more)" if len(collisions) > 5 else "")
    )


def test_generic_seed_vins_are_all_in_gen_block(gfx):
    """Every vehicleId seed_generic_fleets writes starts with 'MRDN00000040' (gen/4M block).

    N1 guard: if the gen offset were moved to 2_000_010 (onto the dem block), this
    assertion fails because the VINs would start with 'MRDN00000020' instead.
    """
    gen_vehicles = gfx.build_all_vehicles(_active_rows(gfx))
    bad = [v["vehicleId"] for v in gen_vehicles if not v["vehicleId"].startswith("MRDN00000040")]
    assert not bad, (
        f"Generic seed vehicles not in gen/4M block: {bad[:5]}. "
        "The gen block must be MRDN0000004000001..MRDN0000004999999."
    )



# Pin VIN shape so a seed setting both fields to an old VEH-* id would fail.
# ===========================================================================


def test_all_cms_seed_vins_are_valid_vin_alphabet(mrdn, gfx, pop, eng):
    """Every VIN written by CMS seeds must be 17 chars in the VIN alphabet.

    Guards against a seed that sets both vehicleId and vin to a surrogate VEH-
    id: the equality check would pass, but the VIN shape
    check would not.  VIN alphabet: A-H, J-N, P-R (excluding I, O, Q), plus 0-9.
    """
    _, mrdn_vehicles, _ = mrdn.build_plan()
    gen_vehicles = gfx.build_all_vehicles(_active_rows(gfx))
    pop_vehicles = pop._new_onboard_vehicles(69) + pop._new_mistral_vehicles(10)
    be6_vehicles = eng.build_be6_vehicles()
    be07_vehicles = eng.build_be07_vehicles()
    pub_vehicles = _spdf.vehicle_items()

    all_rows: list[tuple[str, dict]] = (
        [("seed_meridian_fleet", v) for v in mrdn_vehicles]
        + [("seed_generic_fleets", v) for v in gen_vehicles]
        + [("seed_demo_population", v) for v in pop_vehicles]
        + [("seed_engineering_fleets BE6", v) for v in be6_vehicles]
        + [("seed_engineering_fleets BE07", v) for v in be07_vehicles]
        + [("seed_public_demo_fleet", v) for v in pub_vehicles]
    )

    bad = [
        f"{src} [{v['vehicleId']}]: vin={v.get('vin', '<missing>')!r} is not a valid VIN"
        for src, v in all_rows
        if not _check_vin_shape(v.get("vin", ""))
    ]
    summary = "\n".join(bad[:5])
    if len(bad) > 5:
        summary += f"\n... ({len(bad) - 5} more)"
    assert not bad, summary
