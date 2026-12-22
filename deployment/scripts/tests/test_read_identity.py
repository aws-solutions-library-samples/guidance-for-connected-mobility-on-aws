# SPDX-License-Identifier: Apache-2.0
"""
DX21 — read_identity returns actual/expected/delta per ECU; fail-closed on
missing baseline (T6.4, D11, F6). Expected versions come from the car's own
model (spec 2026-12-07-retire-cms-fleet-model D7, T8.1).

Spec: .kiro/specs/2026-09-02-cms-diagnostics-platform (D11, F6, T6.4)
      .kiro/specs/2026-12-07-retire-cms-fleet-model (D7, T8.1; mutants M12, M12b, M12c)

F6: ``baselineVersion`` in model manifests is the canonical comparison target
for the identity check. A missing expected is not a match — it is unknown;
claiming ``delta=null`` (match) without an expected is the silent lie F6 names.

DX21-A (OK path): ``actual``, ``expected`` and ``delta`` for every requested ECU;
    actual == expected → ``delta.sw`` and ``delta.hw`` both ``None``.
DX21-B (drift path): actual != expected → non-None ``delta`` carrying both values.
DX21-C (fail-closed): no model, a model with no ACTIVE version, an ECU not on
    the model, an ECU without ``baselineVersion``, or a read error →
    ``expected=null`` and ``delta.sw='unknown'``, never ``delta=None``.
DX21-D (structural invariant): never ``actual`` without ``delta``, never
    ``expected`` without ``actual``.
D7: expected ``sw_version`` is the model's highest ACTIVE version's
    ``ecus[<ecu>].baselineVersion`` (M12: never a hard-coded table); a higher
    DRAFT and version ``#1`` lose (M12b for ``read_data``); a full scan lists
    the model's own ECUs (ICE reports ECM, EV doesn't).

Pure-Python unit tests: DynamoDB is a small in-memory fake patched into the
sidecar's ``boto3``; no live infrastructure, MQTT or CAN bus.
"""

from __future__ import annotations

import importlib
import json
import os
import sys
from types import ModuleType
from typing import Optional
from unittest.mock import MagicMock, patch

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", "..", ".."))
_SIM_DIR = os.path.join(_REPO_ROOT, "services", "simulation")
_SCRIPTS_DIR = os.path.abspath(os.path.join(_HERE, ".."))

for _p in [_REPO_ROOT, _SIM_DIR, _SCRIPTS_DIR]:
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from powertrain_profiles import DID_PROFILE_ICE_DIESEL, DID_PROFILE_ICE_GASOLINE  # type: ignore
except ImportError:  # pragma: no cover
    DID_PROFILE_ICE_DIESEL = "meridian-ice-diesel-v1"
    DID_PROFILE_ICE_GASOLINE = "meridian-ice-gasoline-v1"


def _import_sidecar() -> ModuleType:
    try:
        return importlib.import_module("realtime_telemetry_simulator")
    except (ModuleNotFoundError, ImportError) as exc:
        pytest.skip(f"realtime_telemetry_simulator not importable: {exc}")


# ---------------------------------------------------------------------------
# In-memory DynamoDB fake
# ---------------------------------------------------------------------------

# The retired CMS-FLEET-MODEL table's values (old _IDENTITY_ECU_BASELINE). The test models below
# deliberately use other versions, so reading a hard-coded table cannot pass (M12).
_OLD_TABLE_SW = {"TCU": "4.0.0", "BMS": "3.0.0", "VCU": "7.0.0", "BCM": "2.5.0",
                 "ADAS": "2.0.0", "IVI": "14.0.0", "GW": "1.5.0", "CCU": "2.0.0"}


def _ecus(**versions):
    """Manifest ``ecus[]`` list; a value of None leaves ``baselineVersion`` off the entry."""
    out = []
    for name, v in versions.items():
        entry = {"ecu": name, "displayName": name}
        if v is not None:
            entry["baselineVersion"] = v
        out.append(entry)
    return out


def _model_row(name, version, status, ecus=None, did_profile=None):
    row = {"pk": f"MODEL#{name}#{version}", "sk": f"MODEL#{name}",
           "modelManifestName": name, "modelManifestVersion": str(version), "status": status}
    if ecus is not None:
        row["ecus"] = ecus
    if did_profile is not None:
        row["didProfileRef"] = did_profile
    return row


EV_ACTIVE_ECUS = dict(TCU="9.4.2", BMS="8.3.1", VCU="7.9.0", BCM="2.9.4", ADAS=None,
                      IVI="15.2.0", GW="1.8.8", CCU="3.3.3")
ICE_ACTIVE_ECUS = dict(TCU="4.6.1", BMS="2.2.2", VCU="6.6.6", BCM="2.7.0", ADAS="1.9.9",
                       IVI="13.9.0", GW="1.7.7", ECM="5.4.3")

MODEL_ROWS = [
    # EV: #1 ACTIVE (old), #2 ACTIVE (current), #3 DRAFT (higher, must lose).
    _model_row("TEST-EV", 1, "ACTIVE", _ecus(TCU="1.1.1", BMS="1.1.1", VCU="1.1.1", GW="1.1.1")),
    _model_row("TEST-EV", 2, "ACTIVE", _ecus(**EV_ACTIVE_ECUS)),
    _model_row("TEST-EV", 3, "DRAFT", _ecus(TCU="99.0.0", BMS="99.0.0", VCU="99.0.0", GW="99.0.0")),
    # ICE: '10' beats '9' by integer compare (lexically '9' > '10').
    _model_row("TEST-ICE", 9, "ACTIVE", _ecus(TCU="0.9.0", ECM="0.9.0")),
    _model_row("TEST-ICE", 10, "ACTIVE", _ecus(**ICE_ACTIVE_ECUS)),
    # A model with no ACTIVE version.
    _model_row("TEST-DRAFT-ONLY", 1, "DRAFT", _ecus(TCU="5.0.0")),
    # read_data: #1 RETIRED diesel, #2 ACTIVE gasoline, #3 DRAFT diesel.
    _model_row("TEST-RD", 1, "RETIRED", did_profile=DID_PROFILE_ICE_DIESEL),
    _model_row("TEST-RD", 2, "ACTIVE", did_profile=DID_PROFILE_ICE_GASOLINE),
    _model_row("TEST-RD", 3, "DRAFT", did_profile=DID_PROFILE_ICE_DIESEL),
]

VEHICLES = {
    "VEH-EV": {"vehicleId": "VEH-EV", "modelManifestName": "TEST-EV"},
    "VEH-ICE": {"vehicleId": "VEH-ICE", "modelManifestName": "TEST-ICE"},
    "VEH-DRAFT": {"vehicleId": "VEH-DRAFT", "modelManifestName": "TEST-DRAFT-ONLY"},
    "VEH-NOMODEL": {"vehicleId": "VEH-NOMODEL"},
    "VEH-RD": {"vehicleId": "VEH-RD", "modelManifestName": "TEST-RD"},
}


class _FakeTable:
    def __init__(self, name, state):
        self.name, self.state = name, state

    def get_item(self, Key=None, **_kw):  # noqa: N803
        if self.state.get("fail"):
            raise RuntimeError("simulated DynamoDB failure")
        if "storage-vehicles" in self.name:
            item = self.state["vehicles"].get(Key["vehicleId"])
        else:
            item = next((r for r in self.state["models"]
                         if r["pk"] == Key.get("pk") and r["sk"] == Key.get("sk")), None)
        return {"Item": item} if item else {}

    def scan(self, FilterExpression=None, ExpressionAttributeValues=None,  # noqa: N803
             ExclusiveStartKey=None, **_kw):  # noqa: N803
        if self.state.get("fail"):
            raise RuntimeError("simulated DynamoDB failure")
        self.state["scans"] += 1
        rows = self.state["models"]
        if FilterExpression == "sk = :sk":
            rows = [r for r in rows if r["sk"] == ExpressionAttributeValues[":sk"]]
        # Two rows per page, so every model's rows span pages.
        start = int(ExclusiveStartKey["i"]) if ExclusiveStartKey else 0
        page = rows[start:start + 2]
        resp = {"Items": page}
        if start + 2 < len(rows):
            resp["LastEvaluatedKey"] = {"i": str(start + 2)}
        return resp


def _fake_boto3(state):
    fake = MagicMock()
    fake.resource.return_value.Table.side_effect = lambda name: _FakeTable(name, state)
    fake.client.return_value = MagicMock()
    return fake


def _new_state(fail=False):
    return {"vehicles": VEHICLES, "models": MODEL_ROWS, "fail": fail, "scans": 0}


def _run(vehicle_id, components, command_type="read_identity", parameters=None,
         fail=False, state=None):
    """Call _handle_sovd with the fake DDB; return every published payload."""
    rts = _import_sidecar()
    state = state or _new_state(fail)
    published: list = []
    client = MagicMock()
    client.publish.side_effect = lambda topic, payload, **kw: published.append(json.loads(payload))
    cmd = {"command_type": command_type, "correlation_id": "test-corr", "components": components}
    if parameters is not None:
        cmd["parameters"] = parameters
    bucket = rts.TokenBucket(rate=9999.0, capacity=9999.0, per=1.0)
    with patch.object(rts, "boto3", _fake_boto3(state)):
        rts._handle_sovd(cmd, "cms/commands/things/VIN123/executions/exec-1/sovd/request",
                         client, vehicle_id, "VIN123", bucket)
    assert published, "Expected at least one MQTT publish but got none"
    return published


def _components(vehicle_id, components, **kw) -> dict:
    return _run(vehicle_id, components, **kw)[-1]["components"]


def _synth(vid, ecu, baseline):
    return _import_sidecar()._synthesise_identity(vid, ecu, baseline)


def _find_vid(ecu, baseline, drifting: bool) -> Optional[str]:
    for i in range(200):
        vid = f"VID-{i:04d}"
        if (_synth(vid, ecu, baseline)["sw_version"] != baseline) == drifting:
            return vid
    return None


# The fake's vehicle IDs are fixed; the drift depends on (vehicle_id, ecu), so tests that need a
# given drift state register an extra vehicle on the EV model.
def _ev_vehicle(vid):
    state = _new_state()
    state["vehicles"] = dict(VEHICLES, **{vid: {"vehicleId": vid, "modelManifestName": "TEST-EV"}})
    return state


# ---------------------------------------------------------------------------
# DX21-A: OK path
# ---------------------------------------------------------------------------

class TestOKPath:

    def test_response_has_actual_expected_delta_fields(self):
        result = _run("VEH-EV", ["TCU"])[-1]
        assert result["status"] in ("SUCCEEDED", "PARTIAL"), result
        ecu = result["components"].get("TCU")
        assert ecu is not None
        for field in ("actual", "expected", "delta"):
            assert field in ecu, f"{field} missing"

    def test_actual_fields_populated(self):
        ecu = _components("VEH-EV", ["BMS"])["BMS"]
        assert "sw_version" in ecu["actual"] and "hw_version" in ecu["actual"]

    def test_delta_is_none_when_versions_match(self):
        vid = _find_vid("TCU", EV_ACTIVE_ECUS["TCU"], drifting=False)
        assert vid, "no non-drifting vehicle in 200 attempts"
        ecu = _components(vid, ["TCU"], state=_ev_vehicle(vid))["TCU"]
        assert ecu["delta"]["sw"] is None
        assert ecu["delta"]["hw"] is None

    def test_multiple_ecus_all_present(self):
        comps = _components("VEH-EV", ["TCU", "BMS", "GW"])
        for name in ("TCU", "BMS", "GW"):
            assert name in comps


# ---------------------------------------------------------------------------
# D7: expected versions come from the car's own model (M12, M12b)
# ---------------------------------------------------------------------------

class TestExpectedFromModel:

    @pytest.mark.parametrize("ecu", ["TCU", "BMS", "VCU", "GW"])
    def test_expected_sw_is_the_models_baseline_not_the_old_table(self, ecu):
        """M12: the EV model's baselineVersion (not the retired table's) is what expected shows."""
        assert EV_ACTIVE_ECUS[ecu] != _OLD_TABLE_SW[ecu]  # precondition
        ecu_data = _components("VEH-EV", [ecu])[ecu]
        assert ecu_data["expected"]["sw_version"] == EV_ACTIVE_ECUS[ecu]

    def test_highest_active_beats_higher_draft_and_version_1(self):
        """#2 ACTIVE wins over #3 DRAFT (99.0.0) and #1 ACTIVE (1.1.1)."""
        comps = _components("VEH-EV", ["TCU", "VCU"])
        assert comps["TCU"]["expected"]["sw_version"] == "9.4.2"
        assert comps["VCU"]["expected"]["sw_version"] == "7.9.0"

    def test_integer_version_compare(self):
        """'10' beats '9' (a lexical compare would pick #9)."""
        comps = _components("VEH-ICE", ["TCU", "ECM"])
        assert comps["TCU"]["expected"]["sw_version"] == ICE_ACTIVE_ECUS["TCU"]
        assert comps["ECM"]["expected"]["sw_version"] == ICE_ACTIVE_ECUS["ECM"]

    def test_expected_hw_from_simulator_table(self):
        rts = _import_sidecar()
        comps = _components("VEH-ICE", ["ECM", "VCU"])
        assert comps["ECM"]["expected"]["hw_version"] == rts._IDENTITY_ECU_HW["ECM"]
        assert comps["VCU"]["expected"]["hw_version"] == rts._IDENTITY_ECU_HW["VCU"]

    def test_old_table_removed(self):
        assert not hasattr(_import_sidecar(), "_IDENTITY_ECU_BASELINE")

    def test_model_read_once_per_check(self):
        """One model read serves every ECU of a full scan (two pages → two scan calls)."""
        state = _new_state()
        _run("VEH-EV", ["*"], state=state)
        rows = [r for r in MODEL_ROWS if r["sk"] == "MODEL#TEST-EV"]
        assert state["scans"] == (len(rows) + 1) // 2

    def test_actual_drifts_from_the_models_baseline(self):
        vid = _find_vid("BMS", EV_ACTIVE_ECUS["BMS"], drifting=True)
        assert vid, "no drifting vehicle in 200 attempts"
        ecu = _components(vid, ["BMS"], state=_ev_vehicle(vid))["BMS"]
        assert ecu["actual"]["sw_version"] == _synth(vid, "BMS", EV_ACTIVE_ECUS["BMS"])["sw_version"]
        assert ecu["actual"]["sw_version"] != EV_ACTIVE_ECUS["BMS"]


class TestFullScanListsModelEcus:

    def test_ice_full_scan_reports_ecm_with_expected(self):
        comps = _components("VEH-ICE", ["*"])
        assert set(comps) == set(ICE_ACTIVE_ECUS)
        assert comps["ECM"]["expected"]["sw_version"] == ICE_ACTIVE_ECUS["ECM"]

    def test_ev_full_scan_reports_no_ecm(self):
        comps = _components("VEH-EV", ["*"])
        assert set(comps) == set(EV_ACTIVE_ECUS)
        assert "ECM" not in comps


# ---------------------------------------------------------------------------
# DX21-B: drift path
# ---------------------------------------------------------------------------

class TestDriftPath:

    def test_drift_delta_contains_actual_and_expected_verbatim(self):
        vid = _find_vid("BMS", EV_ACTIVE_ECUS["BMS"], drifting=True)
        assert vid, "no drifting vehicle in 200 attempts"
        ecu = _components(vid, ["BMS"], state=_ev_vehicle(vid))["BMS"]
        actual_sw = _synth(vid, "BMS", EV_ACTIVE_ECUS["BMS"])["sw_version"]
        assert ecu["delta"]["sw"] is not None
        assert actual_sw in ecu["delta"]["sw"]
        assert EV_ACTIVE_ECUS["BMS"] in ecu["delta"]["sw"]
        assert ecu["expected"]["sw_version"] == EV_ACTIVE_ECUS["BMS"]


# ---------------------------------------------------------------------------
# DX21-C: fail-closed
# ---------------------------------------------------------------------------

def _assert_unknown(ecu: dict, label: str):
    assert ecu, f"{label}: ECU missing from components"
    assert ecu["expected"] is None, f"{label}: expected={ecu['expected']!r}, want null"
    assert ecu["delta"] is not None, f"{label}: delta itself is null — F6"
    assert ecu["delta"]["sw"] == "unknown", f"{label}: delta.sw={ecu['delta']['sw']!r} — F6"
    assert ecu["delta"]["hw"] == "unknown", f"{label}: delta.hw={ecu['delta']['hw']!r}"


class TestFailClosed:

    def test_ecu_not_on_model_is_unknown(self):
        """M12c: an EV car asked for ECM (not on its model) gets no expected version."""
        _assert_unknown(_components("VEH-EV", ["ECM"]).get("ECM"), "ECM on EV")

    def test_ecu_without_baseline_version_is_unknown(self):
        """ADAS is on the EV model without a baselineVersion."""
        _assert_unknown(_components("VEH-EV", ["ADAS"]).get("ADAS"), "ADAS no baseline")

    def test_no_model_is_unknown(self):
        comps = _components("VEH-NOMODEL", ["*"])
        assert comps
        for name, ecu in comps.items():
            _assert_unknown(ecu, f"{name} no model")

    def test_model_without_active_version_is_unknown(self):
        _assert_unknown(_components("VEH-DRAFT", ["TCU"]).get("TCU"), "DRAFT-only model")

    def test_read_error_is_unknown(self):
        comps = _components("VEH-EV", ["TCU", "BMS"], fail=True)
        for name in ("TCU", "BMS"):
            _assert_unknown(comps.get(name), f"{name} read error")

    def test_unknown_component_name_still_rejected(self):
        result = _run("VEH-EV", ["NOT_AN_ECU"])[-1]
        assert result["status"] == "FAILED"
        assert result["components"] == {}


# ---------------------------------------------------------------------------
# DX21-D: structural invariant
# ---------------------------------------------------------------------------

class TestNegativeControlStructuralInvariant:

    @pytest.mark.parametrize("vid", ["VEH-EV", "VEH-ICE", "VEH-NOMODEL"])
    def test_every_component_has_all_three_fields(self, vid):
        comps = _components(vid, ["*"])
        assert comps, "Full scan produced empty components"
        for name, ecu in comps.items():
            for field in ("actual", "expected", "delta"):
                assert field in ecu, f"{name}: {field} missing — F6 pattern"
            assert ecu["delta"] is not None, f"{name}: delta is null — F6"

    def test_no_component_has_expected_without_actual(self):
        for name, ecu in _components("VEH-ICE", ["TCU", "BMS", "VCU"]).items():
            if ecu.get("expected") is not None:
                assert "actual" in ecu, name


# ---------------------------------------------------------------------------
# D7 for read_data: highest ACTIVE version, not #1 (M12b)
# ---------------------------------------------------------------------------

class TestReadDataUsesHighestActive:

    def test_read_data_uses_highest_active_profile(self):
        """#1 RETIRED (diesel) and #3 DRAFT (diesel) lose to #2 ACTIVE (gasoline): the
        gasoline-only DID 2101 succeeds."""
        result = _run("VEH-RD", ["ECM"], command_type="read_data", parameters={"did": "2101"})[-1]
        assert result["status"] == "SUCCEEDED", result
        assert result["components"]["ECM"]["name"] == "Short-Term Fuel Trim Bank 1"

    def test_read_data_model_without_active_version_fails(self):
        result = _run("VEH-DRAFT", ["ECM"], command_type="read_data", parameters={"did": "2101"})[-1]
        assert result["status"] == "FAILED"
        assert "MISSING_DID_PROFILE" in result["error"]
