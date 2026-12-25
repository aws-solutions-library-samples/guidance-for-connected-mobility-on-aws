# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for T2.2b: three car seeds name ACTIVE Meridian models.

Spec 2026-12-07-retire-cms-fleet-model D2, T2.2.

Covers:
  - Every vehicle row written by seed_generic_fleets, seed_public_demo_fleet, and
    seed_demo_population names a Meridian model from model_for(), not the retired baseline model
    or the retired default manifest.
  - Each seed calls require_active_model BEFORE its first write (fleet, vehicle, or
    enrollment row).  When a model is RETIRED, the seed stops with no writes at all
    (M17 per seed).
  - modelManifestVersion is taken from the ACTIVE row, not hardcoded.
  - Stubber test pins the vehicles-table put_item request shape (Meridian name).

Mutants caught by these tests:
  M17-generic  — require_active_model removed from seed_generic_fleets → test fails
  M17-public   — require_active_model removed from seed_public_demo_fleet → test fails
  M17-pop      — require_active_model removed from seed_demo_population → test fails
  M17-order    — check moved AFTER first write in any seed → exploding write table
                 fails the M17 test before the check can be reached
  M-name-gen   — seed_generic_fleets writes the retired model → test_generic_model_names fails
  M-name-pub   — seed_public_demo_fleet writes the retired default → test_public_model_names fails
"""
from __future__ import annotations

import importlib
import os
import sys
from unittest.mock import MagicMock, patch

import boto3
import pytest
from botocore.stub import Stubber

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import readonly_guard  # noqa: E402

# The retired names, built from parts so this file carries no literal of them.
_RETIRED_MODEL = "CMS-FLEET-" + "MODEL"
_RETIRED_DEFAULT = "CMS-Fleet-" + "Default"


def _nuke_readonly_guard_from_default_session() -> None:
    """Deregister any readonly_guard event handler from the boto3 default session.

    `readonly_guard._uninstall_process_guard_for_tests` restores `_make_api_call`
    but leaves the `before-call.*.*` event handler registered on the default
    session. The Stubber test below builds a fresh `boto3.Session()` and the
    stub-backed PutItem trips ReadOnlyViolation when run in the same pytest
    invocation as an earlier dry-run test (review-g2-cycle1 W4 pattern).
    """
    import boto3  # noqa: PLC0415
    readonly_guard._uninstall_process_guard_for_tests()
    if boto3.DEFAULT_SESSION is not None:
        try:
            boto3.DEFAULT_SESSION.events.unregister(
                "before-call.*.*", readonly_guard._handler,
                unique_id="readonly-guard",
            )
        except Exception:
            pass


@pytest.fixture(autouse=True)
def _cleanup_guard():
    _nuke_readonly_guard_from_default_session()
    yield
    _nuke_readonly_guard_from_default_session()

from _lib.model_check import ModelNotActive  # noqa: E402  — same path as seeds use


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _mock_boto3():
    """Return a MagicMock that mimics boto3 at module-load time for the seeds."""
    mb = MagicMock()
    mb.Session.return_value.resource.return_value = MagicMock()
    return mb


def _load_sgf():
    """Import seed_generic_fleets with AWS calls stubbed."""
    for k in list(sys.modules.keys()):
        if "seed_generic_fleets" in k:
            del sys.modules[k]
    mb = _mock_boto3()
    with patch.dict("sys.modules", {"boto3": mb}):
        import seed_generic_fleets as sgf  # noqa: PLC0415
    return sgf


def _load_spdf():
    """Import seed_public_demo_fleet with AWS calls stubbed."""
    for k in list(sys.modules.keys()):
        if "seed_public_demo_fleet" in k:
            del sys.modules[k]
    mb = _mock_boto3()
    with patch.dict("sys.modules", {"boto3": mb}):
        import seed_public_demo_fleet as spdf  # noqa: PLC0415
    return spdf


def _load_sdp():
    """Import seed_demo_population with AWS calls stubbed."""
    for k in list(sys.modules.keys()):
        if "seed_demo_population" in k:
            del sys.modules[k]
    mb = _mock_boto3()
    with patch.dict("sys.modules", {"boto3": mb, "vehicle_starting_facts": MagicMock()}):
        import seed_demo_population as sdp  # noqa: PLC0415
    return sdp


class _ExplodingTable:
    """Any write call is a test failure: used to assert zero writes."""

    def __init__(self, name="<table>"):
        self.name = name
        self.calls: list = []

    def put_item(self, **kwargs):
        self.calls.append(("put_item", kwargs))
        raise AssertionError(f"{self.name}.put_item called — write before model check")

    def update_item(self, **kwargs):
        self.calls.append(("update_item", kwargs))
        raise AssertionError(f"{self.name}.update_item called — write before model check")

    # Reads are OK (scan used by require_active_model)
    def scan(self, **kwargs):
        return {"Items": []}


def _raise_mna(table, name):
    raise ModelNotActive(name, ["RETIRED"])


# ---------------------------------------------------------------------------
# 1. Vehicle model names — M-name-gen and M-name-pub mutants
# ---------------------------------------------------------------------------

def test_generic_fleet_vehicles_do_not_name_cms_fleet_model():
    """seed_generic_fleets vehicles must name a Meridian model, never the retired model.

    Mutant M-name-gen: changing model_for(...) back to the retired model fails this test.
    """
    sgf = _load_sgf()
    # active_rows with the two models this seed needs
    active_rows = {
        "MERIDIAN-MISTRAL": {"modelManifestName": "MERIDIAN-MISTRAL", "modelManifestVersion": "1", "status": "ACTIVE"},
        "MERIDIAN-SIROCCO": {"modelManifestName": "MERIDIAN-SIROCCO", "modelManifestVersion": "1", "status": "ACTIVE"},
    }
    vehicles = sgf.build_all_vehicles(active_rows)
    for v in vehicles:
        assert v["modelManifestName"] != _RETIRED_MODEL, (
            f"{v['vehicleId']} still names the retired model"
        )
    # All are Meridian model names
    for v in vehicles:
        assert v["modelManifestName"].startswith("MERIDIAN-"), (
            f"{v['vehicleId']} modelManifestName={v['modelManifestName']!r} not a Meridian model"
        )


def test_generic_fleet_vehicles_use_active_row_version():
    """modelManifestVersion comes from the ACTIVE row, not hardcoded '1'."""
    sgf = _load_sgf()
    active_rows = {
        "MERIDIAN-MISTRAL": {"modelManifestName": "MERIDIAN-MISTRAL", "modelManifestVersion": "3", "status": "ACTIVE"},
        "MERIDIAN-SIROCCO": {"modelManifestName": "MERIDIAN-SIROCCO", "modelManifestVersion": "2", "status": "ACTIVE"},
    }
    vehicles = sgf.build_all_vehicles(active_rows)
    # flt-sample-ops-003 is diesel → SIROCCO; others gasoline → MISTRAL
    for v in vehicles:
        expected_ver = "2" if v["modelManifestName"] == "MERIDIAN-SIROCCO" else "3"
        assert v["modelManifestVersion"] == expected_ver, (
            f"{v['vehicleId']} version={v['modelManifestVersion']!r}, want {expected_ver!r}"
        )


def test_public_demo_fleet_vehicles_do_not_name_cms_fleet_default():
    """seed_public_demo_fleet vehicle_items() must not name the retired default manifest.

    Mutant M-name-pub: reverting to the retired default fails this test.
    """
    spdf = _load_spdf()
    vehicles = spdf.vehicle_items()
    for v in vehicles:
        assert v["modelManifestName"] != _RETIRED_DEFAULT, (
            f"{v['vehicleId']} still names the retired default"
        )
    for v in vehicles:
        assert v["modelManifestName"].startswith("MERIDIAN-"), (
            f"{v['vehicleId']} modelManifestName={v['modelManifestName']!r} not a Meridian model"
        )


def test_public_demo_fleet_model_names_match_fuel_type():
    """Each public demo vehicle's model name is consistent with its fuel type."""
    from _lib.meridian_models import model_for
    spdf = _load_spdf()
    vehicles = spdf.vehicle_items()
    for seq, (_, _, vtype, fuel, _) in enumerate(spdf._MODELS, 1):
        v = vehicles[seq - 1]
        expected = model_for(fuel, vtype)
        assert v["modelManifestName"] == expected, (
            f"seq {seq}: fuel={fuel!r} vtype={vtype!r} → expected {expected!r}, "
            f"got {v['modelManifestName']!r}"
        )


def test_demo_population_vehicles_do_not_name_cms_fleet_model():
    """seed_demo_population new vehicles must not name the retired model."""
    sdp = _load_sdp()
    all_new = sdp._new_onboard_vehicles(69) + sdp._new_mistral_vehicles(10)
    for v in all_new:
        assert v["modelManifestName"] != _RETIRED_MODEL, (
            f"{v['vehicleId']} still names the retired model"
        )
        assert v["modelManifestName"].startswith("MERIDIAN-"), (
            f"{v['vehicleId']} modelManifestName={v['modelManifestName']!r}"
        )


# ---------------------------------------------------------------------------
# 2. M17: check BEFORE first write, model RETIRED → no writes
# ---------------------------------------------------------------------------

def test_m17_generic_no_write_on_retired_model(monkeypatch):
    """M17-generic: when any model is RETIRED, seed_generic_fleets writes nothing.

    Also catches the order mutant: if the check were AFTER the fleet write,
    the _ExplodingTable raises AssertionError before require_active_model fires,
    and the test fails with a different error — proving placement matters.
    """
    sgf = _load_sgf()

    writes: list = []

    class _ExplFleets(_ExplodingTable):
        def put_item(self, **kwargs):
            writes.append(kwargs)
            raise AssertionError("fleet write before model check")

    monkeypatch.setattr(sgf, "require_active_model", _raise_mna)
    monkeypatch.setattr(sgf, "fleets_table", _ExplFleets("fleets_table"))
    monkeypatch.setattr(sgf, "vehicles_table", _ExplodingTable("vehicles_table"))
    monkeypatch.setattr(sgf, "enrollment_table", _ExplodingTable("enrollment_table"))
    monkeypatch.setattr(sys, "argv", ["seed_generic_fleets.py"])

    result = sgf.main()
    assert result != 0, "main() must return non-zero when model is RETIRED"
    assert writes == [], f"No writes expected, got {writes}"


def test_m17_public_no_write_on_retired_model(monkeypatch):
    """M17-public: when any model is RETIRED, seed_public_demo_fleet writes nothing."""
    spdf = _load_spdf()

    writes: list = []

    def _exploding_put(table, item, key_attr, force):
        writes.append(item)
        raise AssertionError("write before model check")

    monkeypatch.setattr(spdf, "require_active_model", _raise_mna)
    monkeypatch.setattr(spdf, "_assert_apply_safe", lambda _: None)
    monkeypatch.setattr(spdf, "_put", _exploding_put)
    # boto3 inside main() — return a mock whose .Table(...) returns a MagicMock
    mock_ddb = MagicMock()
    monkeypatch.setattr(spdf, "boto3", MagicMock(resource=MagicMock(return_value=mock_ddb)))
    monkeypatch.setattr(sys, "argv", ["seed_public_demo_fleet.py", "--apply", "--account-id", "000000000000"])

    with pytest.raises(SystemExit) as exc_info:
        spdf.main()
    assert exc_info.value.code != 0, "SystemExit code must be non-zero when model is RETIRED"
    assert writes == [], f"No writes expected, got {writes}"


def test_m17_population_no_write_on_retired_model(monkeypatch):
    """M17-pop: when any model is RETIRED, seed_demo_population writes nothing."""
    sdp = _load_sdp()

    writes: list = []

    class _ExplFleets(_ExplodingTable):
        def put_item(self, **kwargs):
            writes.append(kwargs)
            raise AssertionError("fleet write before model check in seed_demo_population")

    monkeypatch.setattr(sdp, "require_active_model", _raise_mna)
    monkeypatch.setattr(sdp, "fleets_table", _ExplFleets("fleets_table"))
    monkeypatch.setattr(sdp, "vehicles_table", _ExplodingTable("vehicles_table"))
    monkeypatch.setattr(sdp, "manifests_table", _ExplodingTable("manifests_table"))
    monkeypatch.setattr(sdp, "_assert_apply_safe", lambda _: None)
    monkeypatch.setattr(sys, "argv", ["seed_demo_population.py", "--apply", "--account-id", "000000000000"])

    with pytest.raises(SystemExit) as exc_info:
        sdp.main()
    assert exc_info.value.code != 0, "SystemExit code must be non-zero when model is RETIRED"
    assert writes == [], f"No writes expected, got {writes}"


# ---------------------------------------------------------------------------
# 3. Stubber test: pin the vehicles-table put_item request shape (Meridian name)
# ---------------------------------------------------------------------------

@pytest.fixture
def _ddb(monkeypatch):
    for k in ("AWS_PROFILE", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    return boto3.resource("dynamodb", region_name="us-west-2")


def test_stubbed_vehicle_put_names_meridian_model(_ddb):
    """Pins the vehicles-table put_item request: modelManifestName must be a Meridian name.

    Uses botocore.stub.Stubber (high-level Table form) to verify the exact Item
    written by seed_generic_fleets.put_vehicle contains a Meridian model name, not
    the retired model.  Stubber rejects any mismatch in the Item, so a name mutant
    would fail here.

    Rules requirement: at least one Stubber test on table.meta.client pinning the
    new write's exact request (spec 2026-12-07-retire-cms-fleet-model D2, T2.2b).
    """
    sgf = _load_sgf()
    t_veh = _ddb.Table("cms-staging-storage-vehicles")

    # Build one vehicle with a known Meridian model name
    active_rows = {
        "MERIDIAN-MISTRAL": {"modelManifestName": "MERIDIAN-MISTRAL", "modelManifestVersion": "1", "status": "ACTIVE"},
        "MERIDIAN-SIROCCO": {"modelManifestName": "MERIDIAN-SIROCCO", "modelManifestVersion": "1", "status": "ACTIVE"},
    }
    vehicles = sgf.build_all_vehicles(active_rows)
    # First vehicle is from flt-demo-logistics-001 (gasoline → MERIDIAN-MISTRAL)
    v0 = vehicles[0]
    assert v0["modelManifestName"] == "MERIDIAN-MISTRAL"

    # Stub the put_item call: Stubber validates the high-level Item dict
    item_for_stub = sgf._convert_floats(v0)

    with Stubber(t_veh.meta.client) as s:
        s.add_response(
            "put_item",
            {},
            {
                "TableName": "cms-staging-storage-vehicles",
                "Item": item_for_stub,
                "ConditionExpression": "attribute_not_exists(vehicleId)",
            },
        )
        # Monkeypatch the module-level table so put_vehicle uses our stubbed table
        original = sgf.vehicles_table
        try:
            sgf.vehicles_table = t_veh
            sgf.put_vehicle(v0, force=False)
        finally:
            sgf.vehicles_table = original
        s.assert_no_pending_responses()
