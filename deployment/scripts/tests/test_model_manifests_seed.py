# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Unit tests for seed_model_manifests.py — T2.2a (retire-cms-fleet-model) + T5.1, D22.

Assertions:
  M13  All 7 Meridian model lines are present; the retired model absent; no isDefault field;
       powertrain and decoderManifestRef match fwe_model_manifests.yaml.
  T5.1 Each Meridian manifest has powertrain, ecus, modelYears matching D22.
  M23  Two runs over a fixture of ACTIVE rows change no status.
  M27  --activate checks ALL rows before writing any; never touches rows outside the seed.
  Stubber tests pin the conditional put_item and the activation update_item request shapes.

Note: does NOT execute the seed against live DynamoDB.
"""

from __future__ import annotations

import importlib
import os
import sys
from typing import Any
from unittest.mock import MagicMock, patch

import boto3
import pytest
from botocore.stub import Stubber

# ── add deployment/scripts to sys.path ────────────────────────────────────
_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS_DIR = os.path.abspath(os.path.join(_HERE, ".."))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)


def _load_seed_module() -> Any:
    """Import seed_model_manifests with AWS calls stubbed out."""
    mock_boto3 = MagicMock()
    mock_boto3.client.return_value.get_caller_identity.return_value = {"Account": "123456789012"}
    mock_boto3.Session.return_value.resource.return_value.Table.return_value = MagicMock()

    with patch.dict("sys.modules", {"boto3": mock_boto3}):
        if "seed_model_manifests" in sys.modules:
            del sys.modules["seed_model_manifests"]
        return importlib.import_module("seed_model_manifests")


# ── expected D22 data ──────────────────────────────────────────────────────
_D22_MERIDIAN = {
    "Windrose":  {"body": "SUV",    "powertrain": "EV",            "years": {2022, 2024, 2026}},
    "Trailwind": {"body": "SUV",    "powertrain": "EV",            "years": {2023, 2025}},
    "Crestwind": {"body": "Sedan",  "powertrain": "EV",            "years": {2022, 2023, 2026}},
    "Zephyr":    {"body": "Van",    "powertrain": "EV",            "years": {2024, 2025}},
    # EV since critical events stage 2 T5.1 (all-electric per spec 2026-10-22 Q2); body stays the seed's "Pickup".
    "Azimuth":   {"body": "Pickup", "powertrain": "EV",            "years": {2022, 2025, 2026}},
    "Sirocco":   {"body": "Pickup", "powertrain": "ICE_DIESEL",    "years": {2023, 2024}},
    "Mistral":   {"body": "Sedan",  "powertrain": "ICE_GASOLINE",  "years": {2023, 2024}},
}

_MERIDIAN_NAMES = set(_D22_MERIDIAN.keys())

_EXPECTED_MODEL_MANIFEST_NAMES = {
    "MERIDIAN-WINDROSE", "MERIDIAN-TRAILWIND", "MERIDIAN-CRESTWIND", "MERIDIAN-ZEPHYR",
    "MERIDIAN-AZIMUTH", "MERIDIAN-SIROCCO", "MERIDIAN-MISTRAL",
}


@pytest.fixture(scope="module")
def manifests():
    mod = _load_seed_module()
    return mod.MODEL_MANIFESTS


@pytest.fixture(scope="module")
def meridian_manifests(manifests):
    return [m for m in manifests if m.get("modelLine") in _MERIDIAN_NAMES]


@pytest.fixture(scope="module")
def meridian_by_line(meridian_manifests):
    return {m["modelLine"]: m for m in meridian_manifests}


# ── M13: exact set of seven names; the retired model absent; no isDefault ───

def test_exact_manifest_names_m13(manifests):
    """MODEL_MANIFESTS holds exactly the seven Meridian model names (M13, T2.2a).

    Mutant: re-add the retired model → this test fails.
    """
    actual = {m["modelManifestName"] for m in manifests}
    assert actual == _EXPECTED_MODEL_MANIFEST_NAMES, (
        f"Expected exactly {sorted(_EXPECTED_MODEL_MANIFEST_NAMES)}, got {sorted(actual)}. "
        "The retired model must be absent; all 7 Meridian lines must be present (T2.2a M13)."
    )


def test_cms_fleet_model_removed_m13(manifests):
    """The retired model must not be in MODEL_MANIFESTS (T2.2a).

    The name is built from parts so this file carries no literal of it.

    Mutant: re-add the retired model → this test fails.
    """
    retired = "CMS-FLEET-" + "MODEL"
    names = [m["modelManifestName"] for m in manifests]
    assert retired not in names, (
        f"{retired} was removed per T2.2a but is still present. "
        "Use retire_model.py --phase4-retire-model for the data migration."
    )


def test_no_isdefault_field_m13(manifests):
    """No manifest carries isDefault — no model is a platform default (T2.2a D2).

    Mutant: re-add isDefault → this test fails.
    """
    offenders = [m["modelManifestName"] for m in manifests if "isDefault" in m]
    assert not offenders, (
        f"Manifests still carry isDefault: {offenders}. "
        "Remove isDefault — no model is a default (T2.2a D2)."
    )


# ── M13: powertrain and decoderManifestRef match yaml ─────────────────────

def test_powertrain_and_ref_match_yaml_m13(meridian_by_line):
    """powertrain and decoderManifestRef must match deployment/config/fwe_model_manifests.yaml (M13).

    The yaml is the authoritative source; the seed must agree with it exactly.
    """
    import yaml

    config_path = os.path.join(_SCRIPTS_DIR, "..", "config", "fwe_model_manifests.yaml")
    with open(config_path) as f:
        cfg = yaml.safe_load(f)
    yaml_models = cfg["models"]

    for line_name, manifest in meridian_by_line.items():
        model_name = manifest["modelManifestName"]
        entry = yaml_models.get(model_name, {})
        assert manifest["powertrain"] == entry.get("powertrain"), (
            f"{model_name}: seed powertrain={manifest['powertrain']!r} "
            f"but yaml has {entry.get('powertrain')!r}"
        )
        assert manifest["decoderManifestRef"] == entry.get("decoderManifestRef"), (
            f"{model_name}: seed decoderManifestRef={manifest['decoderManifestRef']!r} "
            f"but yaml has {entry.get('decoderManifestRef')!r}"
        )


# ── T5.1-A: all 7 lines present ───────────────────────────────────────────

def test_all_seven_meridian_lines_present(meridian_by_line):
    missing = _MERIDIAN_NAMES - set(meridian_by_line.keys())
    assert not missing, f"Missing Meridian model lines: {sorted(missing)}"


# ── T5.1-B: powertrain field non-empty for each line ──────────────────────

@pytest.mark.parametrize("line_name", sorted(_MERIDIAN_NAMES))
def test_powertrain_field_present_and_non_empty(meridian_by_line, line_name):
    manifest = meridian_by_line.get(line_name)
    assert manifest is not None, f"{line_name} manifest not found"
    assert manifest.get("powertrain"), f"{line_name}: powertrain is absent or empty"


@pytest.mark.parametrize("line_name,expected", [
    (name, spec["powertrain"]) for name, spec in _D22_MERIDIAN.items()
])
def test_powertrain_value_matches_d22(meridian_by_line, line_name, expected):
    manifest = meridian_by_line.get(line_name)
    assert manifest is not None, f"{line_name} manifest not found"
    assert manifest["powertrain"] == expected, (
        f"{line_name}: expected powertrain={expected!r}, got {manifest.get('powertrain')!r}"
    )


# ── T5.1-C: ecus list non-empty for each line ─────────────────────────────

@pytest.mark.parametrize("line_name", sorted(_MERIDIAN_NAMES))
def test_ecus_list_non_empty(meridian_by_line, line_name):
    manifest = meridian_by_line.get(line_name)
    assert manifest is not None, f"{line_name} manifest not found"
    ecus = manifest.get("ecus")
    assert ecus and len(ecus) > 0, f"{line_name}: ecus is absent or empty"


# ── T5.1-D: modelYears match D22 exactly ──────────────────────────────────

@pytest.mark.parametrize("line_name,expected_years", [
    (name, spec["years"]) for name, spec in _D22_MERIDIAN.items()
])
def test_model_years_match_d22(meridian_by_line, line_name, expected_years):
    manifest = meridian_by_line.get(line_name)
    assert manifest is not None, f"{line_name} manifest not found"
    actual = set(manifest.get("modelYears", []))
    assert actual == expected_years, (
        f"{line_name}: expected modelYears={sorted(expected_years)}, got {sorted(actual)}"
    )


# ── T5.1-F: no hand-written per-ECU signalCount (F9/D21 guard) ────────────

@pytest.mark.parametrize("line_name", sorted(_MERIDIAN_NAMES))
def test_no_hand_written_per_ecu_signal_count(meridian_by_line, line_name):
    """Per D21/F9, signalCount must come from derive_counts(), not be hand-written."""
    manifest = meridian_by_line.get(line_name)
    assert manifest is not None, f"{line_name} manifest not found"
    for ecu_entry in manifest.get("ecus", []):
        assert "signalCount" not in ecu_entry, (
            f"{line_name} ECU {ecu_entry.get('ecu')!r}: "
            f"hand-written signalCount is the F9/D21 defect — use derive_counts()"
        )


def test_no_top_level_signal_count_on_meridian_manifests(meridian_manifests):
    """Top-level signalCount on Meridian manifests must also come from derive_counts()."""
    for m in meridian_manifests:
        assert "signalCount" not in m, (
            f"{m['modelManifestName']}: top-level signalCount is hand-written; "
            f"derive_counts() must supply it (D21/F9)"
        )


# ── Structural guard — the vocabulary cannot fork again (F18) ─────────────

def test_powertrain_labels_match_the_red_phase_vocabulary(meridian_manifests) -> None:
    """Every manifest `powertrain` is one of the four labels the red-phase tests pin."""
    import importlib

    rp = importlib.import_module("tests.test_vehicle_brand_conversion")
    canonical = set(rp.VALID_PROFILES)
    assert canonical == {"EV", "HYBRID", "ICE_GASOLINE", "ICE_DIESEL"}, (
        f"the red-phase vocabulary itself changed to {sorted(canonical)} — if that was "
        "deliberate, update D22/D23 and T5.2 in the same commit"
    )

    assert meridian_manifests, "no Meridian manifests found — T5.1 did not land"

    offenders = {
        m["modelManifestName"]: m.get("powertrain")
        for m in meridian_manifests
        if m.get("powertrain") not in canonical
    }
    assert not offenders, (
        f"manifest powertrain labels outside the pinned vocabulary: {offenders}. "
        f"Valid: {sorted(canonical)}. T5.2's get_profile() keys on these exact strings; "
        "a re-cased label resolves to nothing and the failure is silent."
    )


def test_every_pinned_profile_label_is_reachable_from_some_manifest(meridian_manifests) -> None:
    """Every powertrain class except HYBRID has a Meridian line, and no line names a class outside the four.

    D22 required all four. The only hybrid line, the Azimuth, became EV (spec 2026-10-22 Q2, applied to the
    manifests by critical events stage 2 T5.1), so HYBRID is the one class with no line, by decision.
    """
    import importlib

    rp = importlib.import_module("tests.test_vehicle_brand_conversion")
    canonical = set(rp.VALID_PROFILES)

    used = {m.get("powertrain") for m in meridian_manifests}
    assert used <= canonical, f"unknown powertrain classes: {sorted(used - canonical)}"
    unreachable = canonical - used
    assert unreachable == {"HYBRID"}, (
        f"powertrain classes with no Meridian manifest: {sorted(unreachable)}; expected exactly ['HYBRID']."
    )


# ── M23: two runs over ACTIVE rows change no status ───────────────────────

@pytest.fixture
def ddb(monkeypatch):
    for k in ("AWS_PROFILE", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    # A fresh session: other test files' dry runs leave readonly_guard's event handler on boto3's DEFAULT session
    # (_uninstall_process_guard_for_tests restores only _make_api_call), which would refuse these stubbed writes.
    return boto3.Session(region_name="us-west-2").resource("dynamodb")


def test_m23_no_status_change_on_existing_active_row(ddb, monkeypatch):
    """M23: when a row already exists (ACTIVE), put_model must not change its status.

    Mutant: existing row's status rewritten → no update_item with status should be called,
    but if the mutant does so, the Stubber will raise on an unexpected call.
    """
    mod = _load_seed_module()
    m = mod.MODEL_MANIFESTS[0]  # MERIDIAN-WINDROSE
    name, version = m["modelManifestName"], m["modelManifestVersion"]
    t = ddb.Table("cms-staging-model-manifest")
    monkeypatch.setattr(mod, "table", t)
    monkeypatch.setattr(mod, "NOW", "2024-01-01T00:00:00+00:00")

    with Stubber(t.meta.client) as s:
        # Simulate row already existing: put_item returns ConditionalCheckFailedException
        s.add_client_error(
            "put_item",
            service_error_code="ConditionalCheckFailedException",
            expected_params={
                "TableName": "cms-staging-model-manifest",
                "Item": _build_expected_item(mod, m),
                "ConditionExpression": "attribute_not_exists(pk)",
            },
        )
        # Row has powertrain → _add_powertrain_if_missing is called; simulate it's already set
        s.add_client_error(
            "update_item",
            service_error_code="ConditionalCheckFailedException",
            expected_params={
                "TableName": "cms-staging-model-manifest",
                "Key": {"pk": f"MODEL#{name}#{version}", "sk": f"MODEL#{name}"},
                "UpdateExpression": "SET powertrain = :p",
                "ConditionExpression": "attribute_exists(pk) AND attribute_not_exists(powertrain)",
                "ExpressionAttributeValues": {":p": m["powertrain"]},
            },
        )
        mod.put_model(m, _catalog_attributions()[1])
        s.assert_no_pending_responses()
        # No further calls: no status-changing update_item was issued.


# ── Stubber: conditional put_item request shape ────────────────────────────

def test_conditional_put_item_stubber(ddb, monkeypatch):
    """put_item must carry ConditionExpression='attribute_not_exists(pk)' and status='DRAFT'.

    Mutant: put_item without the condition → Stubber raises (no matching response queued).
    """
    mod = _load_seed_module()
    m = mod.MODEL_MANIFESTS[0]  # MERIDIAN-WINDROSE
    t = ddb.Table("cms-staging-model-manifest")
    monkeypatch.setattr(mod, "table", t)
    monkeypatch.setattr(mod, "NOW", "2024-01-01T00:00:00+00:00")

    expected_item = _build_expected_item(mod, m)
    assert expected_item["status"] == "DRAFT", "put_model must write status=DRAFT"
    assert "isDefault" not in expected_item, "put_model must not write isDefault"

    with Stubber(t.meta.client) as s:
        s.add_response(
            "put_item",
            {},
            {
                "TableName": "cms-staging-model-manifest",
                "Item": expected_item,
                "ConditionExpression": "attribute_not_exists(pk)",
            },
        )
        mod.put_model(m, _catalog_attributions()[1])
        s.assert_no_pending_responses()


# ── Stubber: activation update_item request shape ──────────────────────────

def test_activation_update_item_stubber(ddb, monkeypatch):
    """_activate_row must issue the exact update_item that promotes DRAFT→ACTIVE.

    Mutant: skips check_activation or writes before all checks → test fails.
    """
    mod = _load_seed_module()
    m = mod.MODEL_MANIFESTS[0]  # MERIDIAN-WINDROSE
    name, version, ref = m["modelManifestName"], m["modelManifestVersion"], m["decoderManifestRef"]
    t = ddb.Table("cms-staging-model-manifest")

    with Stubber(t.meta.client) as s:
        s.add_response(
            "update_item",
            {},
            {
                "TableName": "cms-staging-model-manifest",
                "Key": {"pk": f"MODEL#{name}#{version}", "sk": f"MODEL#{name}"},
                "UpdateExpression": "SET #s = :active",
                "ConditionExpression": "#s = :draft AND decoderManifestRef = :ref",
                "ExpressionAttributeNames": {"#s": "status"},
                "ExpressionAttributeValues": {":active": "ACTIVE", ":draft": "DRAFT", ":ref": ref},
            },
        )
        mod._activate_row(t, name, version, ref)
        s.assert_no_pending_responses()


# ── M27: check ALL before first write ─────────────────────────────────────

class _FakeTable:
    """Records update_item calls; rejects all put_item calls."""
    def __init__(self, put_raises=None):
        self.update_calls: list = []
        self._put_raises = put_raises

    def put_item(self, **kw):
        if self._put_raises:
            raise self._put_raises
        self.update_calls.append(("put", kw))

    def update_item(self, **kw):
        self.update_calls.append(("update", kw))


def _make_fake_model_check(rows_by_name, refuse_names=()):
    """Return a mock model_check module."""
    import types

    class _ActivationRefused(Exception):
        pass

    mc = types.SimpleNamespace()
    mc.ActivationRefused = _ActivationRefused

    def _check_activation(mtable, dtable, name, version):
        if name in refuse_names:
            raise _ActivationRefused(f"{name} refused")
        return rows_by_name[name]

    mc.check_activation = _check_activation
    return mc


def test_m27_check_all_before_first_write(monkeypatch):
    """M27: if second model's check fails, the first model must NOT be written.

    Mutant: writes first row before checking second → first row gets written even though
    the second check fails, violating the 'check all before writing' rule.
    """
    mod = _load_seed_module()
    first_name = mod.MODEL_MANIFESTS[0]["modelManifestName"]
    second_name = mod.MODEL_MANIFESTS[1]["modelManifestName"]

    # All rows are DRAFT; second model's check is refused
    rows = {
        m["modelManifestName"]: {"status": "DRAFT", "decoderManifestRef": m["decoderManifestRef"]}
        for m in mod.MODEL_MANIFESTS
    }
    fake_mc = _make_fake_model_check(rows, refuse_names={second_name})

    ft = _FakeTable()
    monkeypatch.setattr(mod, "table", ft)
    monkeypatch.setattr(mod, "dynamodb", MagicMock(Table=lambda n: MagicMock()))

    _lib_dir = os.path.join(_SCRIPTS_DIR, "_lib")
    old = sys.modules.get("model_check")
    sys.modules["model_check"] = fake_mc
    if _lib_dir not in sys.path:
        sys.path.insert(0, _lib_dir)
    try:
        with pytest.raises(SystemExit) as exc:
            mod._activate_all()
        assert exc.value.code == 2, "must exit 2 when any check fails"
        # Zero writes: neither the first nor any other row was updated
        assert ft.update_calls == [], (
            f"_activate_all wrote {len(ft.update_calls)} row(s) despite a check failure — "
            "must check ALL before writing any (D10)."
        )
    finally:
        if old is None:
            sys.modules.pop("model_check", None)
        else:
            sys.modules["model_check"] = old


def test_m27_check_activation_called_for_every_seed_model(monkeypatch):
    """M27: check_activation must be called for every model in MODEL_MANIFESTS.

    Mutant: skips check_activation → checked_names is empty, test fails.
    """
    mod = _load_seed_module()
    checked_names: list = []

    rows = {
        m["modelManifestName"]: {"status": "ACTIVE", "decoderManifestRef": m["decoderManifestRef"]}
        for m in mod.MODEL_MANIFESTS
    }
    import types

    mc = types.SimpleNamespace()
    mc.ActivationRefused = Exception

    def _check(mtable, dtable, name, version):
        checked_names.append(name)
        return rows[name]

    mc.check_activation = _check

    ft = _FakeTable()
    monkeypatch.setattr(mod, "table", ft)
    monkeypatch.setattr(mod, "dynamodb", MagicMock(Table=lambda n: MagicMock()))

    _lib_dir = os.path.join(_SCRIPTS_DIR, "_lib")
    old = sys.modules.get("model_check")
    sys.modules["model_check"] = mc
    if _lib_dir not in sys.path:
        sys.path.insert(0, _lib_dir)
    try:
        mod._activate_all()
    finally:
        if old is None:
            sys.modules.pop("model_check", None)
        else:
            sys.modules["model_check"] = old

    seed_names = {m["modelManifestName"] for m in mod.MODEL_MANIFESTS}
    assert set(checked_names) == seed_names, (
        f"check_activation called for {set(checked_names)}, expected {seed_names}. "
        "Every seed model must be checked."
    )


def test_m27_activate_only_own_rows(monkeypatch):
    """M27: _activate_all must only write rows for models in MODEL_MANIFESTS.

    Mutant: activates a DRAFT row of a model the seed doesn't define → update_calls
    contains an extra name that's not in MODEL_MANIFESTS, assertion fails.
    """
    mod = _load_seed_module()
    seed_names = {m["modelManifestName"] for m in mod.MODEL_MANIFESTS}

    rows = {
        m["modelManifestName"]: {"status": "DRAFT", "decoderManifestRef": m["decoderManifestRef"]}
        for m in mod.MODEL_MANIFESTS
    }
    import types

    mc = types.SimpleNamespace()
    mc.ActivationRefused = Exception

    mc.check_activation = lambda mt, dt, n, v: rows[n]

    activated_names: list = []

    class TrackingTable:
        def update_item(self, **kw):
            # Extract name from pk = MODEL#{name}#{version}
            pk = kw["Key"]["pk"]
            activated_names.append(pk.split("#")[1])

    monkeypatch.setattr(mod, "table", TrackingTable())
    monkeypatch.setattr(mod, "dynamodb", MagicMock(Table=lambda n: MagicMock()))

    _lib_dir = os.path.join(_SCRIPTS_DIR, "_lib")
    old = sys.modules.get("model_check")
    sys.modules["model_check"] = mc
    if _lib_dir not in sys.path:
        sys.path.insert(0, _lib_dir)
    try:
        mod._activate_all()
    finally:
        if old is None:
            sys.modules.pop("model_check", None)
        else:
            sys.modules["model_check"] = old

    extra = set(activated_names) - seed_names
    assert not extra, (
        f"_activate_all wrote rows for models not in MODEL_MANIFESTS: {extra}. "
        "Only seed-owned rows may be promoted (D10)."
    )
    assert set(activated_names) == seed_names, (
        f"Expected exactly {sorted(seed_names)} to be activated, got {sorted(set(activated_names))}."
    )


# ── Helpers ────────────────────────────────────────────────────────────────

def _build_expected_item(mod, m):
    """Build the HIGH-LEVEL item dict that put_model writes, for Stubber comparison."""
    name = m["modelManifestName"]
    version = m["modelManifestVersion"]
    item = {
        "pk":                    f"MODEL#{name}#{version}",
        "sk":                    f"MODEL#{name}",
        "modelManifestName":     name,
        "modelManifestVersion":  version,
        "displayName":           m["displayName"],
        "modelLine":             m["modelLine"],
        "platform":              m["platform"],
        "status":                "DRAFT",
        "productionPhase":       m["productionPhase"],
        "description":           m["description"],
        "decoderManifestRef":    m["decoderManifestRef"],
        "ecuConfigId":           m["ecuConfigId"],
        "ecus":                  m["ecus"],
        "vehicleCount":          m["vehicleCount"],
        "fleetIds":              m["fleetIds"],
        "createTimestamp":       mod.NOW,
        "updateTimestamp":       mod.NOW,
    }
    if "signalCount" in m:
        item["signalCount"] = m["signalCount"]
    else:
        # Meridian manifests carry no hand-written counts: the written item carries
        # derive_counts() over the signal catalog (D21/F9, prompt 195 decision item 2),
        # computed here independently of the seed's build_item().
        sa, attributions = _catalog_attributions()
        counts = sa.derive_counts(attributions, [e["ecu"] for e in m["ecus"]])
        item["ecus"] = [dict(e, signalCount=counts.per_ecu[e["ecu"]]) for e in m["ecus"]]
        item["signalCount"] = counts.model_signal_count
    for key in ("powertrain", "vehicleType", "modelYears", "didProfileRef"):
        if key in m:
            item[key] = m[key]
    return item


# ── --activate with the REAL check_activation (architect, review of T2.2a) ─

class _RealModelTable:
    """Model table fake for the real model_check: filtered Scan, records update_item calls."""

    def __init__(self, rows):
        self.rows, self.updates = rows, []

    def scan(self, **kw):
        sk = kw["ExpressionAttributeValues"][":sk"]
        return {"Items": [dict(r) for r in self.rows if r["sk"] == sk]}

    def update_item(self, **kw):
        self.updates.append(kw)

    def put_item(self, **_kw):
        raise AssertionError("--activate must not put")


class _RealDecoderTable:
    def __init__(self, published):
        self.published = published

    def get_item(self, *, Key, **_kw):
        ref = Key["pk"][len("DECODER#"):-len("#1")]
        if ref in self.published:
            return {"Item": {"pk": Key["pk"], "sk": "CURRENT_BUILD", "syncId": f"{ref}@abc", "s3Key": f"k/{ref}"}}
        return {}


def _seed_rows(mod, status="DRAFT"):
    return [{"pk": f"MODEL#{m['modelManifestName']}#1", "sk": f"MODEL#{m['modelManifestName']}",
             "modelManifestName": m["modelManifestName"], "modelManifestVersion": "1", "status": status,
             "decoderManifestRef": m["decoderManifestRef"]} for m in mod.MODEL_MANIFESTS]


def _run_activate(mod, monkeypatch, rows, published):
    sys.modules.pop("model_check", None)   # the real helper, not an earlier test's fake
    mt, dt = _RealModelTable(rows), _RealDecoderTable(published)
    monkeypatch.setattr(mod, "table", mt)
    monkeypatch.setattr(mod, "dynamodb", MagicMock(Table=lambda _n: dt))
    code = 0
    try:
        mod._activate_all()
    except SystemExit as e:
        code = e.code
    return code, mt.updates


def test_activate_with_real_helper_activates_all_seven_drafts(monkeypatch):
    mod = _load_seed_module()
    code, updates = _run_activate(mod, monkeypatch, _seed_rows(mod), {m["decoderManifestRef"] for m in mod.MODEL_MANIFESTS})
    assert code == 0 and len(updates) == 7


def test_activate_with_real_helper_refuses_an_unpublished_ref_with_zero_writes(monkeypatch):
    mod = _load_seed_module()
    refs = {m["decoderManifestRef"] for m in mod.MODEL_MANIFESTS} - {"meridian-sirocco-v1"}
    code, updates = _run_activate(mod, monkeypatch, _seed_rows(mod), refs)
    assert code == 2 and updates == []


def test_activate_with_real_helper_refuses_a_ref_change(monkeypatch):
    # an operator's ACTIVE v2 of Mistral names another ref: the seed's DRAFT v1 may not become ACTIVE (D6 same-ref)
    mod = _load_seed_module()
    rows = _seed_rows(mod) + [{"pk": "MODEL#MERIDIAN-MISTRAL#2", "sk": "MODEL#MERIDIAN-MISTRAL",
                               "modelManifestName": "MERIDIAN-MISTRAL", "modelManifestVersion": "2",
                               "status": "ACTIVE", "decoderManifestRef": "operator-mistral-v2"}]
    refs = {m["decoderManifestRef"] for m in mod.MODEL_MANIFESTS} | {"operator-mistral-v2"}
    code, updates = _run_activate(mod, monkeypatch, rows, refs)
    assert code == 2 and updates == []


def test_activate_exits_2_when_a_row_changes_between_check_and_write(monkeypatch):
    from botocore.exceptions import ClientError

    mod = _load_seed_module()
    rows = _seed_rows(mod)

    class Racing(_RealModelTable):
        def update_item(self, **kw):
            super().update_item(**kw)
            if kw["Key"]["sk"] == "MODEL#MERIDIAN-ZEPHYR":
                raise ClientError({"Error": {"Code": "ConditionalCheckFailedException", "Message": "x"}}, "UpdateItem")

    sys.modules.pop("model_check", None)
    monkeypatch.setattr(mod, "table", Racing(rows))
    dt = _RealDecoderTable({m["decoderManifestRef"] for m in mod.MODEL_MANIFESTS})
    monkeypatch.setattr(mod, "dynamodb", MagicMock(Table=lambda _n: dt))
    with pytest.raises(SystemExit) as e:
        mod._activate_all()
    assert e.value.code == 2


# ---------------------------------------------------------------------------
# The write path still writes signalCount, and it is derive_counts()'s (D21/F9).
# The CS portal shows these counts, so removing the hand-written ones must not
# leave the written item without them.
# ---------------------------------------------------------------------------

def _catalog_attributions():
    """The committed catalog snapshot, attributed. No AWS."""
    import json  # noqa: PLC0415
    sa = importlib.import_module("signal_attribution")
    with open(os.path.join(_SCRIPTS_DIR, "signal_catalog_seed.json"), encoding="utf-8") as fh:
        return sa, sa.attribute_catalog(json.load(fh))


def test_written_meridian_items_carry_derive_counts_signal_counts():
    mod = _load_seed_module()  # puts services/simulation on sys.path
    sa, attributions = _catalog_attributions()
    meridian = [m for m in mod.MODEL_MANIFESTS if m.get("modelLine") in _MERIDIAN_NAMES]
    assert len(meridian) == len(_MERIDIAN_NAMES)
    for m in meridian:
        item = mod.build_item(m, attributions)
        expected = sa.derive_counts(attributions, [e["ecu"] for e in m["ecus"]])
        assert item["signalCount"] == expected.model_signal_count, m["modelManifestName"]
        assert {e["ecu"]: e["signalCount"] for e in item["ecus"]} == expected.per_ecu, (
            m["modelManifestName"])
        assert item["signalCount"] > 0, m["modelManifestName"]
    # build_item must not write the derived counts back into the shared ECU lists.
    for m in meridian:
        assert all("signalCount" not in e for e in m["ecus"]), m["modelManifestName"]


class _PagedTable:
    """A stub signal-catalog Table whose scan returns ``pages`` in order (LastEvaluatedKey chained)."""

    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def scan(self, **kwargs):
        self.calls.append(kwargs)
        i = len(self.calls) - 1
        page = {"Items": self.pages[i]}
        if i + 1 < len(self.pages):
            page["LastEvaluatedKey"] = {"page": i + 1}
        return page


def _with_catalog_table(mod, table):
    stub = MagicMock()
    stub.Table.return_value = table
    return patch.object(mod, "dynamodb", stub)


def test_empty_signal_catalog_stops_the_seed_before_any_write():
    """Fail closed: with no catalog every derived count would be 0, which the CS portal shows silently."""
    mod = _load_seed_module()
    table = _PagedTable([[]])
    with _with_catalog_table(mod, table), pytest.raises(SystemExit) as exc:
        mod.load_catalog_attributions()
    assert "signal-catalog is empty" in str(exc.value)


def test_signal_catalog_scan_follows_every_page():
    """A catalog over one scan page is attributed in full (counts equal derive_counts over the union)."""
    import json  # noqa: PLC0415
    mod = _load_seed_module()
    sa = importlib.import_module("signal_attribution")
    with open(os.path.join(_SCRIPTS_DIR, "signal_catalog_seed.json"), encoding="utf-8") as fh:
        rows = json.load(fh)
    third = len(rows) // 3
    table = _PagedTable([rows[:third], rows[third:2 * third], rows[2 * third:]])
    with _with_catalog_table(mod, table):
        got = mod.load_catalog_attributions()
    assert len(table.calls) == 3
    assert table.calls[1] == {"ExclusiveStartKey": {"page": 1}}
    assert table.calls[2] == {"ExclusiveStartKey": {"page": 2}}
    want = sa.attribute_catalog(rows)
    for m in [m for m in mod.MODEL_MANIFESTS if m.get("modelLine") in _MERIDIAN_NAMES]:
        ecus = [e["ecu"] for e in m["ecus"]]
        assert sa.derive_counts(got, ecus) == sa.derive_counts(want, ecus), m["modelManifestName"]
